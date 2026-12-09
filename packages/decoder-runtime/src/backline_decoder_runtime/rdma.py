"""Local CPU-to-CPU reliable-connected verbs transport (one producer per session)."""
import ctypes as ct
from functools import lru_cache
from importlib.resources import as_file, files
import operator
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from weakref import finalize

from .direct import DirectSession


def _build_rdma_bridge(output: Path, *, capture_output: bool = False) -> None:
    source = files(__package__).joinpath("rdma.cpp")
    with as_file(source) as src:
        subprocess.run(["c++", "-std=c++20", "-shared", "-O2", "-fPIC", str(src),
                        "-Wl,-z,defs", "-l:libibverbs.so.1", "-o", str(output)],
                       check=True, capture_output=capture_output, text=True)


@lru_cache(maxsize=1)
def _verbs():
    with TemporaryDirectory(prefix="backline-verbs-") as tmp:
        so = Path(tmp) / "rdma.so"
        try:
            _build_rdma_bridge(so, capture_output=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(f"RDMA bridge requires c++, verbs headers and libibverbs.so.1: "
                               f"{getattr(exc, 'stderr', '') or exc}") from exc
        lib = ct.CDLL(str(so))
    lib.backline_rdma_open.argtypes = [ct.c_char_p, ct.c_ubyte, ct.c_ubyte,
                                       ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_char_p, ct.c_size_t]
    lib.backline_rdma_open.restype = ct.c_void_p
    lib.backline_rdma_write.argtypes = [ct.c_void_p, ct.c_int, ct.c_uint32, ct.c_char_p, ct.c_size_t]
    lib.backline_rdma_write.restype = ct.c_int
    lib.backline_rdma_close.argtypes = [ct.c_void_p]
    lib.backline_rdma_close.restype = None
    return lib


class _LocalVerbs:
    def __init__(self, device, port, gid_index, capacity):
        self._lib = _verbs()
        self._slots = [bytearray(capacity), bytearray(capacity)]
        # The exported buffers keep their addresses fixed until both MRs are deregistered.
        buffers = [(ct.c_ubyte * capacity).from_buffer(slot) for slot in self._slots]
        self._error = ct.create_string_buffer(512)
        self._handle = self._lib.backline_rdma_open(device.encode(), port, gid_index, *buffers,
                                                    capacity, self._error, len(self._error))
        if not self._handle:
            raise RuntimeError(self._error.value.decode())
        self.close = finalize(self, self._release, self._lib, self._handle, buffers)

    @staticmethod
    def _release(lib, handle, buffers):
        lib.backline_rdma_close(handle)

    def transfer(self, sender, payload):
        if not self.close.alive:
            raise RuntimeError("RDMA link is closed; open a new session")
        length = len(payload)
        self._slots[sender][:length] = payload
        if self._lib.backline_rdma_write(self._handle, sender, length, self._error, len(self._error)):
            # Stop both QPs before another queued job can reuse a slot after a timeout.
            self.close()
            raise RuntimeError(self._error.value.decode())
        # The slot is reused for the reply and subsequent batches. The callback/caller
        # can keep this snapshot, including for a deferred audit.
        return bytes(memoryview(self._slots[1 - sender])[:length])


class RdmaSession:
    """Send whole batches to a local CPU callback and return reply_size bytes per row.

    callback(readonly_byte_view, count) returns a contiguous byte buffer.
    call() blocks; submit()/collect() use one FIFO worker. Keep queued input stable
    until collect(). Both endpoints use the selected port of the same verbs device.
    """

    def __init__(self, callback, *, request_size, device, port=1, gid_index=0,
                 reply_size=1, queue_depth=1):
        width, reply, depth, port, gid_index = map(operator.index,
            (request_size, reply_size, queue_depth, port, gid_index))
        capacity = max(width, reply) * depth
        if min(width, reply, depth) < 1 or capacity > 0xffffffff:
            raise ValueError("invalid RDMA request, reply or queue capacity")
        if not isinstance(device, str) or not device.strip() or "\x00" in device:
            raise ValueError("expected a verbs device name")
        if not 1 <= port <= 255 or not 0 <= gid_index <= 255:
            raise ValueError("invalid RDMA port or GID index")
        link = _LocalVerbs(device, port, gid_index, capacity)
        self._link = link

        def exchange(view, count):
            if count > depth:
                raise ValueError("batch exceeds registered RDMA capacity")
            received = link.transfer(0, view)
            result = memoryview(callback(memoryview(received), count)).cast("B")
            if len(result) != count * reply:
                raise ValueError("RDMA callback returned the wrong reply length")
            return link.transfer(1, result)

        self._queue = DirectSession(exchange, request_size=width, queue_depth=depth)

    def call(self, data):
        return self._queue.call(data)

    def submit(self, data):
        self._queue.submit(data)

    def collect(self):
        return self._queue.collect()

    def close(self):
        self._queue.close()
        self._link.close()

    def __enter__(self):
        self._queue.__enter__()
        return self

    def __exit__(self, *_):
        self.close()
