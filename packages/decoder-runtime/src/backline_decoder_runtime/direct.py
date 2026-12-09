"""Same-process CPU transport. One producer owns each session."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import operator


class DirectSession:
    """Invoke callback(readonly_byte_view, row_count) on contiguous caller storage.

    call() is synchronous. submit()/collect() are FIFO and retain the buffer until
    completion. Do not mutate or recycle queued storage before collecting it.
    queue_depth counts rows, including completed rows awaiting collection.
    """

    def __init__(self, callback, *, request_size, queue_depth=1):
        self.request_size = operator.index(request_size)
        self.queue_depth = operator.index(queue_depth)
        if self.request_size < 1 or self.queue_depth < 1:
            raise ValueError("request_size and queue_depth must be positive")
        self._callback = callback
        self._pending = deque()
        self._outstanding = 0
        self._worker = None

    @classmethod
    def from_native(cls, library, symbol, *, request_size, queue_depth=1):
        """Bind int fn(const void *rows, size_t count, uint8_t *predictions)."""
        import ctypes
        import numpy as np

        prototype = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p)
        fn = prototype((symbol, library))

        def invoke(data, count):
            rows = np.frombuffer(data, dtype=np.uint8)
            predictions = np.full(count, 255, dtype=np.uint8)
            if fn(rows.ctypes.data, count, predictions.ctypes.data) or np.any(predictions > 1):
                raise RuntimeError("native callback failed or returned invalid predictions")
            return predictions

        return cls(invoke, request_size=request_size, queue_depth=queue_depth)

    def _view(self, data):
        if self._callback is None:
            raise RuntimeError("direct session is closed")
        view = memoryview(data)
        if not view.c_contiguous or view.itemsize != 1:
            raise ValueError("expected contiguous byte storage")
        view = view.cast("B").toreadonly()
        count, tail = divmod(len(view), self.request_size)
        if not count or tail:
            raise ValueError("input must contain whole requests")
        return view, count

    def call(self, data):
        view, count = self._view(data)
        if self._pending:
            raise RuntimeError("collect queued work before a synchronous call")
        return self._callback(view, count)

    def submit(self, data):
        view, count = self._view(data)
        if self._outstanding + count > self.queue_depth:
            raise BufferError("direct queue is full")
        if self._worker is None:
            self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="backline-cpu")
        future = self._worker.submit(self._callback, view, count)
        self._pending.append((count, future))
        self._outstanding += count

    def collect(self):
        if not self._pending:
            raise RuntimeError("no outstanding direct requests")
        count, future = self._pending.popleft()
        try:
            return future.result()
        finally:
            self._outstanding -= count

    def close(self):
        if self._worker is not None:
            self._worker.shutdown(wait=True)
            self._worker = None
        self._pending.clear()
        self._outstanding = 0
        self._callback = None

    def __enter__(self):
        if self._callback is None:
            raise RuntimeError("direct session is closed")
        return self

    def __exit__(self, *_):
        self.close()
