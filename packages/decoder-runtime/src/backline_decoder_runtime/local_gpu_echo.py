"""Exercise both directions of one same-host GPU transport with a native callback."""
import argparse
import ctypes as ct
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from .direct import DirectSession
from .rdma import _build_rdma_bridge


TRANSPORTS = ("direct_pointer", "rdma")


def _build(tmp, hip, arch, rdma):
    source = Path(__file__).resolve().parent
    flags = []
    if rdma:
        _build_rdma_bridge(tmp / "libecho_verbs.so")
        flags += ["-DBACKLINE_GPU_VERBS", "-L" + str(tmp), "-lecho_verbs"]
        if hip:
            flags.append("-Wl,-rpath," + str(tmp))
        else:
            flags += ["-Xlinker", "-rpath", "-Xlinker", str(tmp)]
    compiler = ["hipcc", "-fPIC", "--offload-arch=" + arch] if hip else [
        "nvcc", "-Xcompiler=-fPIC", "-arch=" + arch]
    binary = tmp / "echo.so"
    subprocess.run([*compiler, "-std=c++17", "-O2", "-shared", str(source / "local_gpu_echo.cu"),
                    *flags, "-o", str(binary)], check=True)
    return ct.CDLL(str(binary))


def check_echo(transport, device=0, nic=None, port=1, gid_index=0):
    if not isinstance(transport, str) or transport not in TRANSPORTS:
        raise ValueError(f"invalid transport name {transport!r}; choose from {', '.join(TRANSPORTS)}")
    if transport == "rdma" and not nic:
        raise ValueError("rdma requires a verbs device (nic)")
    if transport == "direct_pointer" and nic is not None:
        raise ValueError("direct_pointer does not accept a verbs device (nic)")
    if not 1 <= port <= 255 or not 0 <= gid_index <= 255:
        raise ValueError("invalid verbs port or GID index")
    import numpy as np
    import torch

    hip = bool(torch.version.hip)
    with torch.cuda.device(device), TemporaryDirectory(prefix="backline-local-gpu-") as directory:
        props = torch.cuda.get_device_properties(device)
        arch = props.gcnArchName.split(":")[0] if hip else f"sm_{props.major}{props.minor}"
        lib = _build(Path(directory), hip, arch, transport == "rdma")
        lib.echo_error.restype = ct.c_char_p
        lib.echo_open.argtypes = [ct.c_void_p] * 4 + [
            ct.c_size_t, ct.c_void_p, ct.c_char_p, ct.c_int, ct.c_int]
        lib.echo_close.restype = None
        cap = 32 * 102
        host_in, host_out = [torch.empty(cap, dtype=torch.uint8, pin_memory=True) for _ in range(2)]
        gpu_in, gpu_out = [torch.empty(cap, dtype=torch.uint8, device=f"cuda:{device}") for _ in range(2)]
        source, result = host_in.numpy(), host_out.numpy()
        stream = torch.cuda.current_stream(device)
        stream.synchronize()
        if lib.echo_open(host_in.data_ptr(), gpu_in.data_ptr(), host_out.data_ptr(), gpu_out.data_ptr(),
                         cap, stream.cuda_stream, nic.encode() if nic else None, port, gid_index):
            raise RuntimeError(lib.echo_error().decode())
        try:
            rng = np.random.default_rng(937)
            with DirectSession.from_native(lib, "echo_batch", request_size=102, queue_depth=32) as binding:
                for count in (1, 16, 32, 3):
                    n = count * 102
                    source[:n] = rng.integers(0, 256, size=n, dtype=np.uint8)
                    result.fill(0x5a)
                    expected = source[:n] ^ 0xa5
                    try:
                        bits = binding.call(source[:n])
                    except RuntimeError as exc:
                        raise RuntimeError(lib.echo_error().decode() or str(exc)) from exc
                    np.testing.assert_array_equal(result[:n], expected)
                    np.testing.assert_array_equal(bits, expected[::102] & 1)
                    if np.any(result[n:] != 0x5a):
                        raise RuntimeError("modified bytes beyond the reply")
        finally:
            lib.echo_close()
        print(f"PASS {transport}, {props.name}: 1, 16, 32 and 3 rows of 102 bytes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", required=True, choices=TRANSPORTS)
    parser.add_argument("--device", type=int, default=0, help="visible GPU ordinal")
    parser.add_argument("--nic", help="verbs device, for rdma")
    parser.add_argument("--port", type=int, default=1)
    parser.add_argument("--gid-index", type=int, default=0)
    args = parser.parse_args()
    check_echo(**vars(args))


if __name__ == "__main__":
    main()
