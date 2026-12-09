"""Wire/ABI regression tests using Python and a C++ compiler."""
import ctypes
import os
from pathlib import Path
import struct
import tempfile
import threading
import unittest

from backline_decoder_runtime import CALLBACK, CompiledBatchCallback, NativeBatchCallback, NativeCallback, build_exchange


class NativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        library = Path(cls.temp.name) / "bridge.so"
        from backline_decoder_runtime import build_coprocessor
        build_coprocessor(library)
        cls.bridge = ctypes.CDLL(str(library))
        cls.bridge.evodecode_set_callback.argtypes = [CALLBACK]
        cls.bridge.evodecode_set_callback.restype = None
        cls.fn = cls.bridge.evodecode_coprocessor
        cls.fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
        cls.fn.restype = ctypes.c_size_t

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def tearDown(self):
        self.bridge.evodecode_set_callback(CALLBACK())

    def call(self, payload, decoder_id=0):
        wire = ctypes.create_string_buffer(payload + struct.pack("<II", decoder_id, 37))
        output = ctypes.create_string_buffer(8)
        self.assertEqual(self.fn(wire, 16, output, 8, None), 8)
        return output.raw

    def test_payload_calls_same_process_decoder_and_returns_prediction(self):
        import os
        observed = []
        def predict(payload):
            observed.append(payload)
            return 1
        with NativeCallback(self.bridge, predict) as binding:
            self.assertEqual(self.call(bytes(range(8))), b"\x01" + b"\x00" * 7)
        self.assertEqual(observed, [bytes(range(8))])
        self.assertEqual(binding.calls[0]["pid"], os.getpid())
        self.assertEqual(self.call(bytes(range(8)))[1], 1)

    def test_exception_returns_error_and_preserves_original_traceback(self):
        def broken(payload):
            raise RuntimeError("inference failed")
        with NativeCallback(self.bridge, broken) as binding:
            reply = self.call(bytes(range(8)))
        self.assertEqual(reply[1], 2)
        self.assertIn("inference failed", binding.error)
        self.assertEqual(binding.calls, [])

    def test_invalid_prediction_is_not_a_successful_zero(self):
        with NativeCallback(self.bridge, lambda payload: 5) as binding:
            self.assertEqual(self.call(bytes(range(8)))[1], 2)
            self.assertIn("nonbinary", binding.error)

    def test_missing_callback_and_unknown_decoder_return_error(self):
        self.bridge.evodecode_set_callback(CALLBACK())
        self.assertEqual(self.call(bytes(range(8)))[1], 1)
        with NativeCallback(self.bridge, lambda payload: 1):
            self.assertEqual(self.call(bytes(range(8)), decoder_id=3)[1], 1)

    def test_fragmented_request_calls_model_only_after_finish(self):
        payload = bytes(range(25))
        with NativeCallback(self.bridge, lambda data: int(data == payload), request_size=25) as binding:
            self.assertEqual(self.call(struct.pack("<II", 25, 1), 1)[1], 0)
            padded = payload + bytes(7)
            for offset in range(0, 32, 8):
                self.assertEqual(self.call(padded[offset:offset+8], 2)[1], 0)
                self.assertEqual(binding.calls, [])
            self.assertEqual(self.call(bytes(8), 3)[:2], b"\x01\x00")
            self.assertEqual(len(binding.calls), 1)
            self.assertEqual(binding.calls[0]["request_hex"], payload.hex())
            self.assertEqual(self.call(bytes(8), 3)[1], 1)

    def test_fragment_rejects_incomplete_overflow_and_padding(self):
        with NativeCallback(self.bridge, lambda _: 1, request_size=9) as binding:
            self.assertEqual(self.call(bytes(8), 2)[1], 1)
            for size in (0, 8, 4097):
                self.assertEqual(self.call(struct.pack("<II", size, 1), 1)[1], 1)
            self.assertEqual(self.call(struct.pack("<II", 9, 9), 1)[1], 1)
            self.call(struct.pack("<II", 9, 1), 1)
            self.call(bytes(8), 2)
            self.assertEqual(self.call(bytes(8), 3)[1], 1)
            self.call(struct.pack("<II", 9, 1), 1)
            self.call(bytes(8), 2)
            self.call(b"\x00\x01" + bytes(6), 2)
            self.assertEqual(self.call(bytes(8), 3)[1], 1)
            self.call(struct.pack("<II", 9, 1), 1)
            self.call(bytes(8), 2)
            self.call(bytes(8), 2)
            self.assertEqual(self.call(bytes(8), 2)[1], 1)
            self.assertEqual(self.call(bytes(8), 3)[1], 1)
            self.assertEqual(binding.calls, [])

    def test_callback_teardown_discards_partial_request(self):
        with NativeCallback(self.bridge, lambda _: 1, request_size=9):
            self.call(struct.pack("<II", 9, 1), 1)
            self.call(bytes(8), 2)
        with NativeCallback(self.bridge, lambda _: 1, request_size=9) as binding:
            self.assertEqual(self.call(bytes(8), 3)[1], 1)
            self.assertEqual(binding.calls, [])

    def submit(self, payload, shot):
        self.assertEqual(self.call(struct.pack("<II", len(payload), 1), 1)[1], 0)
        padded = payload + bytes((-len(payload)) % 8)
        for offset in range(0, len(padded), 8):
            self.assertEqual(self.call(padded[offset:offset+8], 2)[1], 0)
        return self.call(struct.pack("<Q", shot), 3)

    def test_pipeline_acknowledges_before_inference_and_bounds_uncollected_results(self):
        started, release = threading.Event(), threading.Event()
        payloads = [bytes([i]) * 25 for i in range(3)]
        def predict(payload):
            started.set()
            if not release.wait(3):
                raise RuntimeError("submission blocked on inference")
            return payload[0] % 2
        with NativeCallback(self.bridge, predict, 25, queue_depth=2) as binding:
            try:
                self.assertEqual(self.submit(payloads[0], 0)[1], 0)
                self.assertTrue(started.wait(1))
                self.assertEqual(binding.calls, [])
                # The transport is still responsive while the first callback is blocked.
                self.assertEqual(self.submit(payloads[1], 1)[1], 0)
                self.assertEqual(self.submit(payloads[2], 2)[1], 3)
                self.assertEqual(self.submit(payloads[1], 1)[1], 3)
                self.assertEqual(self.call(struct.pack("<Q", 99), 4)[1], 1)
            finally:
                release.set()
            # Collect out of order: shot ID, not arrival order, chooses the result.
            self.assertEqual(self.call(struct.pack("<Q", 1), 4)[:2], b"\x01\x00")
            self.assertEqual(self.submit(payloads[2], 2)[1], 0)
            self.assertEqual(self.call(struct.pack("<Q", 0), 4)[:2], b"\x00\x00")
            self.assertEqual(self.call(struct.pack("<Q", 2), 4)[:2], b"\x00\x00")
            self.assertEqual(self.call(struct.pack("<Q", 2), 4)[1], 1)
        self.assertEqual([c["request_hex"] for c in binding.calls], [p.hex() for p in payloads])
        self.assertTrue(all(c["thread_id"] != threading.get_native_id() for c in binding.calls))

    def test_pipeline_reports_exception_at_collection_and_continues(self):
        def predict(payload):
            if payload[0] == 0: raise RuntimeError("asynchronous inference failed")
            return 1
        with NativeCallback(self.bridge, predict, 8, queue_depth=2) as binding:
            self.assertEqual(self.submit(bytes(8), 0)[1], 0)
            self.assertEqual(self.submit(bytes([1]) * 8, 1)[1], 0)
            self.assertEqual(self.call(struct.pack("<Q", 0), 4)[1], 2)
            self.assertEqual(self.call(struct.pack("<Q", 1), 4)[:2], b"\x01\x00")
        self.assertIn("asynchronous inference failed", binding.error)
        self.assertEqual(len(binding.calls), 1)

    def test_pipeline_teardown_drains_jobs_and_new_session_resets_ids(self):
        for _ in range(2):
            with NativeCallback(self.bridge, lambda _: 1, 8, queue_depth=2) as binding:
                self.assertEqual(self.submit(bytes(8), 0)[1], 0)
                self.assertEqual(self.submit(bytes(8), 1)[1], 0)
            self.assertEqual(len(binding.calls), 2)
        self.assertEqual(self.call(struct.pack("<Q", 0), 4)[1], 1)

    def test_pipeline_rejects_invalid_capacity(self):
        for capacity in (-1, 257):
            with self.assertRaises(RuntimeError):
                with NativeCallback(self.bridge, lambda _: 1, queue_depth=capacity):
                    self.fail("invalid queue capacity accepted")

    def test_batch_preserves_fifo_and_flushes_on_collect_or_close(self):
        counts = []
        def predict(data, count):
            counts.append(count)
            return [data[i * 9] % 2 for i in range(count)]
        with NativeBatchCallback(self.bridge, predict, request_size=9,
                                 queue_depth=3, batch_size=3) as binding:
            self.assertEqual(self.call(struct.pack("<II", 10, 1), 1)[1], 1)
            for shot in range(3):
                self.assertEqual(self.submit(bytes([shot]) * 9, shot)[1], 0)
            self.assertEqual(self.submit(bytes(9), 3)[1], 3)
            for shot in (1, 0, 2):
                self.assertEqual(self.call(struct.pack("<Q", shot), 4)[:2], bytes([shot % 2, 0]))
            self.assertEqual(self.submit(bytes([3]) * 9, 3)[1], 0)
            self.assertEqual(self.call(struct.pack("<Q", 3), 4)[:2], bytes([1, 0]))
            self.assertEqual(self.submit(bytes([4]) * 9, 4)[1], 0)
        self.assertIsNone(binding.error)
        self.assertEqual(counts, [3, 1, 1])
        self.assertEqual([bytes.fromhex(c["request_hex"])[0] for c in binding.calls], list(range(5)))
        self.assertEqual(len({c["thread_id"] for c in binding.calls}), 1)
        with NativeCallback(self.bridge, lambda row: row[0], 8, queue_depth=1):
            self.assertEqual(self.submit(bytes(8), 0)[1], 0)
            self.assertEqual(self.call(bytes(8), 4)[:2], bytes(2))

    def test_compiled_echo_full_batch_tail_and_session_reset(self):
        for _ in range(2):
            with CompiledBatchCallback.echo8(self.bridge, queue_depth=3, batch_size=2):
                for shot, byte in enumerate((0x7E, 0x95, 0xA1)):
                    self.assertEqual(self.submit(bytes([byte]) + bytes(7), shot)[1], 0)
                for shot, bit in ((1, 1), (0, 0), (2, 1)):
                    self.assertEqual(self.call(struct.pack("<Q", shot), 4)[:2], bytes([bit, 0]))
        with CompiledBatchCallback(self.bridge, self.bridge, "evodecode_echo8_batch",
                                   request_size=9, queue_depth=1, batch_size=1):
            self.assertEqual(self.submit(bytes(9), 0)[1], 0)
            self.assertEqual(self.call(bytes(8), 4)[1], 2)

    def test_deferred_audit_keeps_order_timing_and_clear_between_runs(self):
        def predict(data, count):
            return [data[i*8] & 1 for i in range(count)]

        with NativeBatchCallback(self.bridge, predict, request_size=8, queue_depth=2,
                                 batch_size=2, defer_audit=True) as binding:
            for shot in (0, 1, 2, 3):
                packet = bytes([shot]) * 8
                self.assertEqual(self.submit(packet, shot)[1], 0)
                if shot % 2:
                    self.assertEqual(self.call(struct.pack("<Q", shot), 4)[:2], bytes([1, 0]))
                    self.assertEqual(self.call(struct.pack("<Q", shot-1), 4)[:2], bytes([0, 0]))
                    rows = binding.calls
                    self.assertEqual([r["request_hex"] for r in rows],
                                     [(bytes([i]) * 8).hex() for i in (shot-1, shot)])
                    self.assertEqual([r["prediction"] for r in rows], [0, 1])
                    self.assertTrue(all(r["decode_end_ns"] >= r["decode_start_ns"]
                                        and r["thread_id"] != threading.get_native_id() for r in rows))
                    self.assertIs(rows, binding.calls)
                    rows.clear()

    def test_failed_batch_returns_errors_and_next_batch_can_complete(self):
        def predict(data, count):
            if data[0] == 0:
                raise ValueError("decoder failed")
            return [data[0]] * count
        with NativeBatchCallback(self.bridge, predict, request_size=8,
                                 queue_depth=2, batch_size=2) as binding:
            for shot, byte in enumerate([0, 0, 5, 5, 1, 1]):
                self.assertEqual(self.submit(bytes([byte]) * 8, shot)[1], 0)
                if shot % 2:
                    for old in (shot - 1, shot):
                        reply = self.call(struct.pack("<Q", old), 4)
                        self.assertEqual(reply[1], 0 if byte == 1 else 2)
                    if shot == 1:
                        self.assertIn("decoder failed", binding.error)
            self.assertEqual(len(binding.calls), 2)

    @unittest.skipUnless(os.getenv("BACKLINE_TEST_QJIT") == "1", "requires Backline-enabled Catalyst")
    def test_compiled_exchange_collects_then_submits_and_reports_status(self):
        import numpy as np
        import pennylane as qp
        from uuid import uuid4
        from backline_decoder_runtime import build_coprocessor

        symbol = "decoder_" + uuid4().hex
        library = build_coprocessor(Path(self.temp.name) / (symbol + ".so"), entry_symbol=symbol)
        bridge = ctypes.CDLL(str(library))
        self.fn = getattr(bridge, symbol)
        self.fn.argtypes = self.__class__.fn.argtypes
        self.fn.restype = ctypes.c_size_t
        device = qp.Backline(
            controller=qp.Controller(name="cpu-controller", device=qp.device("lightning.qubit", wires=2)),
            coprocessors=[qp.Coprocessor(name="cpu", hardware="cpu",
                          coprocessor_fn=qp.CoprocessorFunction(symbol, lib_path=str(library)))],
            transport="memcpy")
        exchange = build_exchange(device, request_size=9, exchange_size=3)
        rows = np.arange(27, dtype=np.uint8).reshape(3, 9)
        with NativeBatchCallback(bridge, lambda data, n: [data[i * 9] % 2 for i in range(n)],
                                 request_size=9, queue_depth=3, batch_size=2) as binding:
            for shot in range(3):
                self.assertEqual(self.submit(bytes([shot + 1]) * 9, shot)[1], 0)
            bits = exchange(rows, np.uint64(0), np.uint64(3))
            np.testing.assert_array_equal(np.ravel(bits), [1, 0, 1, 0])
            for shot in range(3, 6):
                self.assertEqual(self.call(struct.pack("<Q", shot), 4)[:2], bytes([(shot - 3) % 2, 0]))
            self.assertEqual([call["request_hex"] for call in binding.calls[3:]],
                             [row.tobytes().hex() for row in rows])
            bits = exchange(rows, np.uint64(1 << 32), np.uint64(6))
            self.assertEqual(np.ravel(bits)[-1], 1)

    @unittest.skipUnless(os.getenv("BACKLINE_TEST_QJIT") == "1", "requires Backline-enabled Catalyst")
    def test_default_exchange_preserves_rows_and_error_status(self):
        import numpy as np
        import pennylane as qp
        from uuid import uuid4
        from backline_decoder_runtime import build_coprocessor

        root = Path(self.temp.name)
        symbol = "direct_" + uuid4().hex
        bridge_lib = build_coprocessor(root / (symbol + ".so"), entry_symbol=symbol)
        bridge = ctypes.CDLL(str(bridge_lib))
        self.fn = getattr(bridge, symbol)
        self.fn.argtypes = self.__class__.fn.argtypes
        self.fn.restype = ctypes.c_size_t
        device = qp.Backline(
            controller=qp.Controller(name="controller", device=qp.device("lightning.qubit", wires=2)),
            coprocessors=[qp.Coprocessor(name="cpu", hardware="cpu",
                          coprocessor_fn=qp.CoprocessorFunction(symbol, lib_path=str(bridge_lib)))],
            transport="memcpy")
        exchange = build_exchange(device, request_size=24, exchange_size=3)
        rows = np.arange(144, dtype=np.uint8).reshape(6, 24)
        def predict(data, count):
            return [data[i * 24] % 2 for i in range(count)]
        with NativeBatchCallback(bridge, predict, request_size=24, queue_depth=3, batch_size=2) as binding:
            for i in range(3):
                self.assertEqual(self.submit(bytes([i]) * 24, i)[1], 0)
            for i in (0, 3):
                reply = exchange(rows[i:i + 3], np.uint64(i), np.uint64(i + 3))
                expected = [0, 1, 0] if i == 0 else [0, 0, 0]
                np.testing.assert_array_equal(np.ravel(reply), expected + [0])
            for i in range(6, 9):
                self.assertEqual(self.call(struct.pack("<Q", i), 4)[:2], bytes(2))
            self.assertEqual([call["request_hex"] for call in binding.calls[3:]],
                             [row.tobytes().hex() for row in rows])
            bad = exchange(rows[:3], np.uint64(1 << 32), np.uint64(9))
            self.assertEqual(np.ravel(bad)[-1], 1)

    def test_short_request_and_output_do_not_overrun_buffers(self):
        with NativeCallback(self.bridge, lambda payload: 1):
            src = ctypes.create_string_buffer(8)
            dst = ctypes.create_string_buffer(b"sentinel")
            self.assertEqual(self.fn(src, 8, dst, 8, None), 8)
            self.assertEqual(dst.raw[1], 1)
            dst.value = b"sentinel"
            self.assertEqual(self.fn(src, 8, dst, 4, None), 0)
            self.assertEqual(dst.value, b"sentinel")


if __name__ == "__main__":
    unittest.main()
