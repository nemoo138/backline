"""Run a registered-buffer echo across two RoCE endpoints over an existing SSH login."""
import argparse
import random
import subprocess
import sys

from .remote_gpu import RemoteGpuClient, RemoteGpuWorker


def run_worker(args, options):
    import torch
    device = torch.device("cuda", args.device)
    src = torch.empty(32 * 102, device=device, dtype=torch.uint8)
    dst = torch.empty(32 * args.reply_size, device=device, dtype=torch.uint8)

    def compute(inputs, outputs, count):
        torch.bitwise_xor(inputs.view(count, 102)[:, :args.reply_size], 0xa5,
                          out=outputs.view(count, args.reply_size))

    with RemoteGpuWorker(src, dst, **options) as session:
        session.connect(sys.stdin, sys.stdout)
        session.serve(compute)


def run_client(args, options, command):
    src, dst = bytearray(32 * 102), bytearray(32 * args.reply_size)
    rng = random.Random(937)
    with RemoteGpuClient(src, dst, **options) as session, subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            session.connect(child.stdout, child.stdin)
            for count in (1, 16, 32, 3):
                data = rng.randbytes(count * 102)
                src[:len(data)] = data
                dst[:] = bytes([0x5a]) * len(dst)
                session.call(count)
                expected = bytes(b ^ 0xa5 for i in range(count)
                                 for b in data[i*102:i*102 + args.reply_size])
                if dst[:len(expected)] != expected or any(b != 0x5a for b in dst[len(expected):]):
                    raise RuntimeError("incorrect remote GPU reply or overwritten tail")
            session.finish()
            if child.wait(timeout=30):
                raise RuntimeError("remote worker exited unsuccessfully")
        finally:
            child.stdin.close()
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
    print(f"PASS CPU -> remote GPU -> CPU: 1, 16, 32, 3 rows (102 input, {args.reply_size} reply bytes/row)")


def main():
    argv = sys.argv[1:]
    command = []
    if "--" in argv:
        index = argv.index("--")
        argv, command = argv[:index], argv[index+1:]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["client", "worker"])
    parser.add_argument("--nic", required=True)
    parser.add_argument("--port", type=int, default=1)
    parser.add_argument("--gid-index", type=int, default=0)
    parser.add_argument("--reply-size", type=int, choices=(1, 102), default=102)
    parser.add_argument("--device", type=int, default=0, help="visible worker GPU ordinal")
    parser.add_argument("--timeout-ms", type=int, default=10000)
    args = parser.parse_args(argv)
    options = dict(nic=args.nic, port=args.port, gid_index=args.gid_index, request_size=102,
                   reply_size=args.reply_size, max_batch=32, timeout_ms=args.timeout_ms)
    if args.role == "worker" and not command:
        run_worker(args, options)
    elif args.role == "client" and command:
        run_client(args, options, command)
    else:
        parser.error("only the client takes a worker command, after --")


if __name__ == "__main__":
    main()
