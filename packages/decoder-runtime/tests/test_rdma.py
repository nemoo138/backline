"""SDK contracts covered without a device; optional verbs loopback on an active port."""
import os
import shutil
import unittest
from ctypes.util import find_library
from pathlib import Path
from unittest.mock import patch

from backline_decoder_runtime import RdmaSession
from backline_decoder_runtime.rdma_echo import check_echo


class RdmaTests(unittest.TestCase):
    def test_queue_order_and_request_reply_boundaries(self):
        with patch("backline_decoder_runtime.rdma._LocalVerbs") as verbs:
            transfers = []

            def transfer(sender, data):
                transfers.append((sender, bytes(data)))
                return bytes(data)

            verbs.return_value.transfer.side_effect = transfer
            with RdmaSession(lambda rows, count: rows[::2].tobytes(), request_size=2,
                             queue_depth=3, device="test") as session:
                session.submit(b"abcd")
                session.submit(b"ef")
                with self.assertRaises(BufferError):
                    session.submit(b"gh")
                self.assertEqual(session.collect(), b"ac")
                self.assertEqual(session.collect(), b"e")
            self.assertEqual(transfers, [(0, b"abcd"), (1, b"ac"), (0, b"ef"), (1, b"e")])
            verbs.assert_called_once_with("test", 1, 0, 6)
            verbs.return_value.close.assert_called_once()

    def test_failed_write_closes_before_processing_next_queued_batch(self):
        with patch("backline_decoder_runtime.rdma._verbs") as verbs:
            lib = verbs.return_value
            lib.backline_rdma_open.return_value = 1

            def timeout(handle, sender, length, error, error_size):
                error.value = b"completion timeout"
                return -1

            lib.backline_rdma_write.side_effect = timeout
            with RdmaSession(lambda view, count: view, request_size=2, queue_depth=2,
                             device="test") as session:
                session.submit(b"ab")
                session.submit(b"cd")
                with self.assertRaisesRegex(RuntimeError, "completion timeout"):
                    session.collect()
                with self.assertRaisesRegex(RuntimeError, "closed"):
                    session.collect()
                lib.backline_rdma_write.assert_called_once()
            lib.backline_rdma_close.assert_called_once_with(1)

    def test_invalid_batch_and_malformed_reply(self):
        with patch("backline_decoder_runtime.rdma._LocalVerbs") as verbs:
            verbs.return_value.transfer.side_effect = lambda sender, view: bytes(view)
            with RdmaSession(lambda *_: b"", request_size=2, device="test") as session:
                with self.assertRaisesRegex(ValueError, "capacity"):
                    session.call(b"abcd")
                session.submit(b"ab")
                with self.assertRaisesRegex(ValueError, "reply length"):
                    session.collect()
            verbs.return_value.close.assert_called_once()

    @unittest.skipUnless(shutil.which("c++") and find_library("ibverbs")
                         and Path("/usr/include/infiniband/verbs.h").is_file(), "needs libibverbs headers/compiler")
    def test_unknown_device_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "RDMA device not visible"):
            RdmaSession(lambda view, count: view, device="backline-missing-hca", request_size=1)

    @unittest.skipUnless(os.environ.get("BACKLINE_TEST_RDMA_DEVICE"), "needs an active verbs device")
    def test_device_echo(self):
        check_echo(os.environ["BACKLINE_TEST_RDMA_DEVICE"], int(os.getenv("BACKLINE_TEST_RDMA_PORT", 1)),
                   int(os.getenv("BACKLINE_TEST_RDMA_GID_INDEX", 0)))
