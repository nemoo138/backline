"""Check single-row and batched echo through the local verbs device."""
import argparse

from .rdma import RdmaSession


def check_echo(device, port, gid_index):
    width = 102
    payload = bytes(i % 251 for i in range(16 * width))
    tail = bytes(reversed(payload[:3 * width]))
    with RdmaSession(lambda view, count: view, device=device, port=port, gid_index=gid_index,
                     request_size=width, reply_size=width, queue_depth=32) as session:
        if session.call(payload[:width]) != payload[:width]:
            raise RuntimeError("single-row RDMA echo mismatch")
        session.submit(payload)
        session.submit(tail)
        if session.collect() != payload or session.collect() != tail:
            raise RuntimeError("batched RDMA echo mismatch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", required=True)
    parser.add_argument("--port", type=int, default=1)
    parser.add_argument("--gid-index", type=int, default=0)
    args = parser.parse_args()
    check_echo(args.device, args.port, args.gid_index)
    print("RDMA echo passed: 1 synchronous row, then FIFO batches of 16 and 3 rows (102 bytes per row)")


if __name__ == "__main__":
    main()
