import ctypes
import gc
import threading
import unittest
import weakref

import numpy as np

from backline_decoder_runtime import DirectSession


class DirectTests(unittest.TestCase):
    def test_native_receives_exact_slice_address_once(self):
        prototype = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p)
        seen = []
        @prototype
        def native(ptr, count, out):
            seen.append((ptr, count, threading.get_ident()))
            ctypes.memset(out, 1, count)
            return 0

        # Expose a real C-ABI callback via a shared library in the ABI test below.
        import tempfile
        import subprocess
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"callback.cpp").write_text(
                '#include <cstddef>\nusing Fn = int(*)(const void*,size_t,void*);\n'
                'static Fn fn; extern "C" void set_fn(Fn f){fn=f;}\n'
                'extern "C" int predict(const void*p,size_t n,void*out){return fn(p,n,out);}\n')
            subprocess.run(["c++","-shared","-fPIC",str(root/"callback.cpp"),"-o",str(root/"callback.so")],check=True)
            lib = ctypes.CDLL(str(root/"callback.so"))
            lib.set_fn.argtypes = [prototype]
            lib.set_fn(native)
            rows = np.arange(408,dtype=np.uint8).reshape(4,102)[1:3]
            with DirectSession.from_native(lib,"predict",request_size=102) as session:
                self.assertEqual(session.call(rows).tolist(), [1,1])
            self.assertEqual(seen, [(rows.ctypes.data, 2, threading.get_ident())])

    def test_queue_owns_input_and_enforces_capacity(self):
        ready = threading.Event()
        def read(view, n):
            self.assertTrue(ready.wait(5))
            return bytes(view)
        with DirectSession(read,request_size=4,queue_depth=2) as session:
            rows = np.arange(8,dtype=np.uint8)
            owner = weakref.ref(rows)
            session.submit(rows)
            del rows
            gc.collect()
            self.assertIsNotNone(owner())
            try:
                with self.assertRaises(BufferError):
                    session.submit(bytes(4))
            finally:
                ready.set()
            self.assertEqual(session.collect(), bytes(range(8)))

    def test_validation_errors_and_cleanup(self):
        def fail(view, count):
            raise ValueError("model failure")
        with DirectSession(fail,request_size=4) as session:
            for invalid in (bytes(3),memoryview(bytes(8))[::2]):
                with self.assertRaises(ValueError):
                    session.submit(invalid)
            session.submit(bytes(4))
            with self.assertRaisesRegex(ValueError,"model failure"):
                session.collect()
        with self.assertRaisesRegex(RuntimeError,"closed"):
            session.call(bytes(4))
