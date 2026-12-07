"""Keep a Python decode callable alive while the Backline native thread uses it."""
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


class NativeBatchCallback:
    """Decode up to batch_size fixed-width requests on the pipeline's single worker."""

    def __init__(self, bridge, predict_batch, *, request_size, queue_depth, batch_size):
        if not 1 <= batch_size <= queue_depth <= 256:
            raise ValueError("expected 1 <= batch_size <= queue_depth <= 256")
        if not 8 <= request_size <= 4096:
            raise ValueError("request_size must be between 8 and 4096 bytes")
        self.bridge = bridge
        self.predict_batch = predict_batch
        self.request_size = request_size
        self.queue_depth = queue_depth
        self.batch_size = batch_size
        self.calls = []
        self.error = None
        self.callback = BATCH_CALLBACK(self._invoke)
        bridge.evodecode_start_batch_pipeline.argtypes = [ctypes.c_size_t, ctypes.c_size_t,
                                                          ctypes.c_size_t, BATCH_CALLBACK]
        bridge.evodecode_start_batch_pipeline.restype = ctypes.c_int
        bridge.evodecode_stop_pipeline.argtypes = []
        bridge.evodecode_stop_pipeline.restype = None

    def _invoke(self, pointer, count, output):
        started = time.perf_counter_ns()
        try:
            width = self.request_size
            data = ctypes.string_at(pointer, count * width)
            values = bytes(map(operator.index, self.predict_batch(data, count)))
            if len(values) != count or max(values) > 1:
                raise ValueError("expected one binary prediction per request")
            ended = time.perf_counter_ns()
            thread = threading.get_native_id()
            pid = os.getpid()
            self.calls.extend({"request_hex": data[i*width:(i+1)*width].hex(),
                               "prediction": value, "pid": pid, "thread_id": thread,
                               "decode_start_ns": started, "decode_end_ns": ended}
                              for i, value in enumerate(values))
            ctypes.memmove(output, values, count)
            return 0
        except BaseException:
            self.error = traceback.format_exc()
            return -1

    def __enter__(self):
        if self.bridge.evodecode_start_batch_pipeline(
            self.queue_depth, self.batch_size, self.request_size, self.callback
        ):
            raise RuntimeError("could not start the bounded batch decode pipeline")
        return self

    def __exit__(self, *_):
        self.bridge.evodecode_stop_pipeline()
