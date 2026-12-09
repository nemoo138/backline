"""Single-producer, single-flight RoCE CPU ↔ remote GPU sessions."""
import ctypes as ct
from contextlib import contextmanager
from functools import lru_cache
from importlib.resources import as_file, files
import json
import operator
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock
from weakref import finalize


class _Peer(ct.Structure):
    _fields_ = [("address", ct.c_uint64), ("key", ct.c_uint32), ("qpn", ct.c_uint32),
                ("psn", ct.c_uint32), ("mtu", ct.c_uint32), ("gid", ct.c_ubyte * 16)]

    def encode(self):
        return {name: (bytes(self.gid).hex() if name == "gid" else getattr(self, name))
                for name, _ in self._fields_}

    @classmethod
    def decode(cls, data):
        p = cls()
        for name, lo, hi in (("address", 1, 2**64-1), ("key", 0, 2**32-1),
                             ("qpn", 1, 2**24-1), ("psn", 0, 2**24-1), ("mtu", 1, 5)):
            value = data[name]
            if type(value) is not int or not lo <= value <= hi:
                raise ValueError("invalid peer " + name)
            setattr(p, name, value)
        gid = bytes.fromhex(data["gid"])
        if len(gid) != 16 or not any(gid):
            raise ValueError("invalid peer GID")
        p.gid[:] = gid
        return p


@lru_cache(maxsize=1)
def _library():
    with TemporaryDirectory(prefix="backline-remote-") as directory, as_file(
            files(__package__).joinpath("remote_verbs.c")) as src:
        so = Path(directory) / "remote.so"
        try:
            subprocess.run(["cc", "-std=c11", "-O2", "-shared", "-fPIC", str(src),
                            "-Wl,-z,defs", "-l:libibverbs.so.1", "-o", str(so)],
                           check=True, capture_output=True, text=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(f"cannot build remote verbs endpoint: {getattr(exc, 'stderr', '') or exc}") from exc
        lib = ct.CDLL(str(so))
    ptr, u8, u32 = ct.c_void_p, ct.c_uint8, ct.c_uint32
    lib.remote_open.argtypes = [ct.c_char_p, u8, u8, u32, ptr, u32, ptr, u32, u32,
                                ct.POINTER(_Peer), ct.c_char_p, ct.c_size_t]
    lib.remote_open.restype = ptr
    lib.remote_close.argtypes = [ptr]
    lib.remote_close.restype = None
    lib.remote_connect.argtypes = [ptr, ct.POINTER(_Peer)]
    lib.remote_send.argtypes = [ptr, u32]
    lib.remote_receive.argtypes = [ptr, ct.POINTER(u32)]
    lib.remote_error.argtypes = [ptr]
    lib.remote_error.restype = ct.c_char_p
    return lib


def _integer(value, name, minimum=1, maximum=0xffffffff):
    if isinstance(value, bool):
        raise ValueError(f"invalid {name}")
    value = operator.index(value)
    if not minimum <= value <= maximum:
        raise ValueError(f"invalid {name}")
    return value


def _host_buffer(data):
    view = memoryview(data)
    if not view.c_contiguous or view.readonly:
        raise ValueError("CPU buffers must be writable and C-contiguous")
    view = view.cast("B")
    owner = (ct.c_uint8 * len(view)).from_buffer(view)
    return owner, ct.addressof(owner), len(view)


def _release(lib, handle, owners):
    # Keep both exported addresses alive until the QP and MRs are destroyed.
    lib.remote_close(handle)


class _Session:
    @property
    def request_size(self):
        return self._request_size

    @property
    def reply_size(self):
        return self._reply_size

    @property
    def max_batch(self):
        return self._max_batch

    def _open(self, input_slot, output_slot, *, request_size, reply_size, max_batch,
              nic, port=1, gid_index=0, timeout_ms=5000):
        self._request_size = _integer(request_size, "request_size")
        self._reply_size = _integer(reply_size, "reply_size")
        self._max_batch = _integer(max_batch, "max_batch")
        in_bytes = _integer(self.request_size * self.max_batch, "request capacity")
        out_bytes = _integer(self.reply_size * self.max_batch, "reply capacity")
        in_owner, src, in_cap = input_slot
        out_owner, dst, out_cap = output_slot
        if in_cap < in_bytes or out_cap < out_bytes or max(src, dst) < min(src + in_bytes, dst + out_bytes):
            raise ValueError("input and output must be large enough and their registered ranges disjoint")
        if not isinstance(nic, str) or not nic.strip() or "\0" in nic:
            raise ValueError("invalid verbs device")
        port = _integer(port, "port", 1, 255)
        gid_index = _integer(gid_index, "gid_index", 0, 255)
        timeout_ms = _integer(timeout_ms, "timeout_ms")
        tx, rx = ((src, in_bytes), (dst, out_bytes))
        if self._role == "worker":
            tx, rx = rx, tx
        self._peer = _Peer()
        self._lib = _library()
        error = ct.create_string_buffer(512)
        self._handle = self._lib.remote_open(nic.encode(), port, gid_index, secrets.randbits(24),
                                             *tx, *rx, timeout_ms, ct.byref(self._peer), error, len(error))
        if not self._handle:
            raise RuntimeError(error.value.decode())
        self._cleanup = finalize(self, _release, self._lib, self._handle, (in_owner, out_owner))
        self._lock = Lock()
        self._state = "new"

    @contextmanager
    def _exclusive(self):
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("session already in use")
        try:
            yield
        finally:
            self._lock.release()

    def _require(self, state):
        if self._state != state:
            raise RuntimeError(f"expected {state} session, got {self._state}")

    def _abort(self):
        self._state = "closed"
        self._cleanup()

    def _check(self, rc):
        if rc:
            raise RuntimeError(self._lib.remote_error(self._handle).decode())

    def connect(self, reader, writer):
        """Exchange one versioned JSON line each way over trusted text streams (e.g. SSH)."""
        with self._exclusive():
            self._require("new")
            geometry = [self.request_size, self.reply_size, self.max_batch]
            try:
                writer.write(json.dumps({"protocol": "evobackline/remote-gpu/1", "role": self._role,
                                         "geometry": geometry, "peer": self._peer.encode()}) + "\n")
                writer.flush()
                line = reader.readline(4097)
                if len(line) > 4096 or not line.endswith("\n"):
                    raise ValueError("incomplete or oversized RDMA handshake")
                data = json.loads(line)
                peer_role = "worker" if self._role == "client" else "client"
                if (not isinstance(data, dict) or data.get("protocol") != "evobackline/remote-gpu/1" or data.get("role") != peer_role
                        or data.get("geometry") != geometry or any(type(n) is not int for n in data["geometry"])):
                    raise ValueError("incompatible remote GPU handshake")
                peer = _Peer.decode(data["peer"])
                self._check(self._lib.remote_connect(self._handle, ct.byref(peer)))
                writer.write("ready\n")
                writer.flush()
                if reader.readline(7) != "ready\n":
                    raise ValueError("peer did not complete QP setup")
                self._state = "connected"
            except BaseException:
                self._abort()
                raise

    def _send(self, length):
        self._check(self._lib.remote_send(self._handle, length))

    def _receive(self):
        length = ct.c_uint32()
        self._check(self._lib.remote_receive(self._handle, ct.byref(length)))
        return length.value

    def close(self):
        """Release the local QP and memory registrations; safe after failure."""
        with self._exclusive():
            self._abort()

    def __enter__(self):
        if self._state == "closed":
            raise RuntimeError("session is closed")
        return self

    def __exit__(self, *_):
        self.close()


class RemoteGpuClient(_Session):
    """Borrow two host buffers. Each call returns after the reply is visible in host_output."""
    _role = "client"

    def __init__(self, host_input, host_output, **options):
        self._open(_host_buffer(host_input), _host_buffer(host_output), **options)

    def call(self, count):
        with self._exclusive():
            self._require("connected")
            count = _integer(count, "count", 1, self.max_batch)
            try:
                self._send(count * self.request_size)
                if self._receive() != count * self.reply_size:
                    raise RuntimeError("incorrect remote reply length")
            except BaseException:
                self._abort()
                raise

    def finish(self):
        """Ask serve() to return and wait for its acknowledgement."""
        with self._exclusive():
            self._require("connected")
            try:
                self._send(0)
                if self._receive() != 0:
                    raise RuntimeError("expected end-of-stream acknowledgement")
            finally:
                self._abort()


class RemoteGpuWorker(_Session):
    """Bind contiguous PyTorch uint8 allocations on one CUDA/HIP device directly to the NIC."""
    _role = "worker"

    def __init__(self, device_input, device_output, **options):
        import torch

        def slot(tensor):
            if (not isinstance(tensor, torch.Tensor) or not tensor.is_cuda or tensor.dtype != torch.uint8
                    or not tensor.is_contiguous() or tensor.numel() == 0):
                raise ValueError("expected nonempty contiguous GPU uint8 tensor")
            view = tensor.detach().view(-1)
            return view, view.data_ptr(), view.numel()

        src, dst = slot(device_input), slot(device_output)
        if src[0].device != dst[0].device:
            raise ValueError("GPU buffers must share a device")
        self._input, self._output = src[0], dst[0]
        self._sync = torch.cuda.synchronize
        self._sync(self._input.device)
        self._open(src, dst, **options)

    def _abort(self):
        super()._abort()
        self._input = self._output = None

    def serve(self, compute):
        """Call compute(input_bytes, output_bytes, count) per batch, until client.finish()."""
        if not callable(compute):
            raise TypeError("expected a GPU compute callback")
        with self._exclusive():
            self._require("connected")
            try:
                while True:
                    n = self._receive()
                    if n == 0:
                        self._send(0)
                        return
                    count, tail = divmod(n, self.request_size)
                    if tail or not 1 <= count <= self.max_batch:
                        raise RuntimeError("invalid remote batch length")
                    size = count * self.reply_size
                    try:
                        compute(self._input[:n], self._output[:size], count)
                    finally:
                        self._sync(self._input.device)
                    self._send(size)
            finally:
                self._abort()
