"""Control protocol and registered buffer lifetime checks without an RDMA NIC."""
import ctypes
import io
import json
import unittest
from unittest.mock import Mock, patch

from backline_decoder_runtime import RemoteGpuClient


class RemoteGpuTests(unittest.TestCase):
    def setUp(self):
        self.lib = Mock()
        self.lib.remote_open.return_value = 1
        self.lib.remote_connect.return_value = self.lib.remote_send.return_value = 0
        self.lib.remote_error.return_value = b"test completion timed out"
        patcher = patch("backline_decoder_runtime.remote_gpu._library", return_value=self.lib)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.options = dict(nic="test", request_size=4, reply_size=1, max_batch=3)
        self.src, self.dst = bytearray(12), bytearray(3)

    def client(self):
        session = RemoteGpuClient(self.src, self.dst, **self.options)
        self.addCleanup(session.close)
        return session

    def connect(self, session, ready="ready\n", **changes):
        peer = dict(address=1, key=1, qpn=1, psn=0, mtu=3, gid="01" * 16)
        offer = dict(protocol="evobackline/remote-gpu/1", role="worker", geometry=[4, 1, 3], peer=peer)
        offer.update(changes)
        writer = io.StringIO()
        session.connect(io.StringIO(json.dumps(offer) + "\n" + ready), writer)
        self.assertEqual(writer.getvalue().splitlines()[1], "ready")

    def replies(self, *lengths):
        values = iter(lengths)

        def receive(handle, pointer):
            ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32))[0] = next(values)
            return 0

        self.lib.remote_receive.side_effect = receive

    def test_borrows_original_buffer_and_releases_after_ack(self):
        session = self.client()
        args = self.lib.remote_open.call_args.args
        self.assertEqual(args[4:8], (ctypes.addressof(ctypes.c_char.from_buffer(self.src)), 12,
                                     ctypes.addressof(ctypes.c_char.from_buffer(self.dst)), 3))
        with self.assertRaises(BufferError):
            self.src.extend(b"x")
        self.connect(session)
        self.replies(3, 1, 0)
        session.call(3)
        session.call(1)
        session.finish()
        session.close()
        self.lib.remote_close.assert_called_once()
        self.assertEqual([c.args[1] for c in self.lib.remote_send.call_args_list], [12, 4, 0])
        self.src.extend(b"x")
        self.dst.extend(b"x")

    def test_incompatible_handshakes_release_before_sending(self):
        for changes in [dict(role="client"), dict(geometry=[4, True, 3]),
                        dict(geometry=[4, 1, 5]), dict(protocol="other"), dict(ready="")]:
            with self.subTest(changes=changes):
                session = self.client()
                with self.assertRaises(ValueError):
                    self.connect(session, **changes)
                with self.assertRaises(RuntimeError):
                    session.call(1)
        self.lib.remote_send.assert_not_called()
        self.assertEqual(self.lib.remote_close.call_count, 5)

    def test_invalid_buffer_registration(self):
        for output in (bytes(3), memoryview(self.src)[:3], memoryview(self.src)[::2], bytearray(2)):
            with self.subTest(output=type(output)), self.assertRaises(ValueError):
                RemoteGpuClient(self.src, output, **self.options)
        self.lib.remote_open.assert_not_called()

    def test_invalid_count_keeps_session_usable(self):
        session = self.client()
        self.connect(session)
        for count in [0, 4, True]:
            with self.assertRaises(ValueError):
                session.call(count)
        with self.assertRaises(AttributeError):
            session.max_batch = 5
        self.replies(2)
        session.call(2)
        self.lib.remote_send.assert_called_once_with(1, 8)

    def test_short_reply_aborts(self):
        session = self.client()
        self.connect(session)
        self.replies(1)
        with self.assertRaisesRegex(RuntimeError, "reply length"):
            session.call(2)
        self.lib.remote_close.assert_called_once()
        with self.assertRaises(RuntimeError):
            session.finish()

    def test_completion_error_aborts(self):
        session = self.client()
        self.connect(session)
        self.lib.remote_receive.return_value = -1
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            session.call(1)
        self.lib.remote_close.assert_called_once()
