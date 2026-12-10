"""Opt in to hardware checks for the packaged C++ host/device transports."""
import os
import subprocess
import sys
import unittest
from importlib.resources import files

from backline_decoder_runtime.local_gpu_echo import check_echo


class LocalGpuTests(unittest.TestCase):
    def test_invalid_transport_names(self):
        for name in ("rdma_vram", "RDMA", "direct", "directpointer", "rdma ", "", None):
            with self.subTest(name=name), self.assertRaisesRegex(
                    ValueError, "invalid transport name.*direct_pointer, rdma"):
                check_echo(name)

    def test_cli_rejects_old_transport_name(self):
        result = subprocess.run(
            [sys.executable, "-m", "backline_decoder_runtime.local_gpu_echo", "--transport", "rdma_vram"],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        reason = result.stderr.splitlines()[-1]
        for term in ("--transport", "rdma_vram", "direct_pointer"):
            self.assertIn(term, reason)
        self.assertRegex(reason, r"\brdma\b")

    def test_native_sources_shipped_together(self):
        pkg = files("backline_decoder_runtime")
        for filename in ("local_gpu_transport.hpp", "local_gpu_echo.cu", "rdma.cpp"):
            with self.subTest(filename=filename):
                self.assertTrue(pkg.joinpath(filename).is_file())

    @unittest.skipUnless(os.getenv("BACKLINE_TEST_LOCAL_GPU") == "1", "requires a CUDA/HIP GPU and compiler")
    def test_direct_pointer_on_gpu(self):
        check_echo("direct_pointer", device=int(os.getenv("BACKLINE_TEST_GPU_ORDINAL", 0)))

    @unittest.skipUnless(os.getenv("BACKLINE_TEST_LOCAL_GPU") == "1" and os.getenv("BACKLINE_TEST_RDMA_DEVICE"),
                         "requires NIC access to CUDA/HIP device memory")
    def test_rdma_on_gpu(self):
        check_echo("rdma", device=int(os.getenv("BACKLINE_TEST_GPU_ORDINAL", 0)),
                   nic=os.environ["BACKLINE_TEST_RDMA_DEVICE"], port=int(os.getenv("BACKLINE_TEST_RDMA_PORT", 1)),
                   gid_index=int(os.getenv("BACKLINE_TEST_RDMA_GID_INDEX", 0)))
