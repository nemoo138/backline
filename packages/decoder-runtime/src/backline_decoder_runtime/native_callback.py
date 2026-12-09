"""Keep a Python decode callable alive while the Backline native thread uses it."""
from collections import deque
import ctypes
import operator
import os
import threading
import traceback
import time

CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)


class NativeCallback:
    def __init__(self, bridge, predict, request_size=8, queue_depth=0):
        self.bridge = bridge
        self.predict = predict
        self.request_size = request_size
        self.queue_depth = queue_depth
        self.error = None
        self.calls = []
        self.callback = CALLBACK(self._invoke)
        bridge.evodecode_set_callback.argtypes = [CALLBACK]
        bridge.evodecode_set_callback.restype = None

    def _invoke(self, pointer, size):
        # ctypes acquires the GIL when entering from Backline's native thread.
        # Catalyst releases the GIL while executing/waiting in the compiled QNode.
        started = time.perf_counter_ns()
        try:
            if size != self.request_size:
                raise ValueError(f"expected a {self.request_size}-byte request")
            payload = ctypes.string_at(pointer, size)
            prediction = int(self.predict(payload))
            if prediction not in (0, 1):
                raise ValueError("decoder returned a nonbinary prediction")
            self.calls.append({"request_hex": payload.hex(), "prediction": prediction,
                               "pid": os.getpid(), "thread_id": threading.get_native_id(),
                               "decode_start_ns": started, "decode_end_ns": time.perf_counter_ns()})
            return prediction
        except BaseException:
            # An uncaught ctypes callback exception would leave an undefined C result.
            self.error = traceback.format_exc()
            return -1

    def __enter__(self):
        self.bridge.evodecode_set_callback(self.callback)
        if self.queue_depth:
            self.bridge.evodecode_start_pipeline.argtypes = [ctypes.c_size_t]
            self.bridge.evodecode_start_pipeline.restype = ctypes.c_int
            if self.bridge.evodecode_start_pipeline(self.queue_depth):
                self.bridge.evodecode_set_callback(CALLBACK())
                raise RuntimeError("could not start the bounded decode pipeline")
        return self

    def __exit__(self, *_):
        self.bridge.evodecode_set_callback(CALLBACK())

BATCH_CALLBACK = ctypes.CFUNCTYPE(
    ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_ubyte)
)


class _BatchPipeline:
    def __init__(self, bridge, *, request_size, queue_depth, batch_size):
        if not 1 <= batch_size <= queue_depth <= 256:
            raise ValueError("expected 1 <= batch_size <= queue_depth <= 256")
        if not 8 <= request_size <= 4096:
            raise ValueError("request_size must be between 8 and 4096 bytes")
        self.bridge = bridge
        self.request_size = request_size
        self.queue_depth = queue_depth
        self.batch_size = batch_size
        bridge.evodecode_start_batch_pipeline.argtypes = [ctypes.c_size_t, ctypes.c_size_t,
                                                          ctypes.c_size_t, BATCH_CALLBACK]
        bridge.evodecode_start_batch_pipeline.restype = ctypes.c_int
        bridge.evodecode_stop_pipeline.argtypes = []
        bridge.evodecode_stop_pipeline.restype = None

    def __enter__(self):
        if self.bridge.evodecode_start_batch_pipeline(
            self.queue_depth, self.batch_size, self.request_size, self.callback
        ):
            raise RuntimeError("could not start the bounded batch decode pipeline")
        return self

    def __exit__(self, *_):
        self.bridge.evodecode_stop_pipeline()


class CompiledBatchCallback(_BatchPipeline):
    """Run a shared library's batch function directly on the native worker."""

    def __init__(self, bridge, library, symbol, *, request_size, queue_depth, batch_size):
        super().__init__(bridge, request_size=request_size, queue_depth=queue_depth, batch_size=batch_size)
        self.library = library  # Keep the loaded CDLL alive until the worker has stopped.
        self.callback = BATCH_CALLBACK((symbol, library))

    @classmethod
    def echo8(cls, bridge, *, queue_depth, batch_size):
        """Return the low bit of each eight-byte row for transport benchmarks."""
        return cls(bridge, bridge, "evodecode_echo8_batch", request_size=8,
                   queue_depth=queue_depth, batch_size=batch_size)


class NativeBatchCallback(_BatchPipeline):
    """Run a Python batch function, retaining per-request audit information."""

    def __init__(self, bridge, predict_batch, *, request_size, queue_depth, batch_size,
                 defer_audit=False):
        super().__init__(bridge, request_size=request_size, queue_depth=queue_depth, batch_size=batch_size)
        self.predict_batch = predict_batch
        self.error = None
        self._calls = []
        self._pending = deque() if defer_audit else None
        self.callback = BATCH_CALLBACK(self._invoke)

    def _record(self, data, values, started, ended, thread, pid):
        width = self.request_size
        self._calls.extend({"request_hex": data[i*width:(i+1)*width].hex(),
                            "prediction": value, "pid": pid, "thread_id": thread,
                            "decode_start_ns": started, "decode_end_ns": ended}
                           for i, value in enumerate(values))

    @property
    def calls(self):
        if self._pending is not None:
            while self._pending:
                self._record(*self._pending.popleft())
        return self._calls

    def _invoke(self, pointer, count, output):
        started = time.perf_counter_ns()
        try:
            data = ctypes.string_at(pointer, count * self.request_size)
            values = bytes(map(operator.index, self.predict_batch(data, count)))
            if len(values) != count or max(values) > 1:
                raise ValueError("expected one binary prediction per request")
            record = (data, values, started, time.perf_counter_ns(), threading.get_native_id(), os.getpid())
            if self._pending is None:
                self._record(*record)
            else:
                self._pending.append(record)
            ctypes.memmove(output, values, count)
            return 0
        except BaseException:
            self.error = traceback.format_exc()
            return -1
