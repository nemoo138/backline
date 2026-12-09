"""Run a Tier 1 direct-buffer callback on a local CPU."""
import argparse
import ctypes
from importlib.resources import as_file, files
from pathlib import Path
import subprocess
import tempfile

from . import DirectSession


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--echo", action="store_true", help="use the compiled eight-byte bit echo")
    args = parser.parse_args()
    if args.echo:
        with tempfile.TemporaryDirectory() as directory:
            library = Path(directory) / "echo.so"
            with as_file(files(__package__).joinpath("direct_echo.cpp")) as source:
                subprocess.run(["c++", "-std=c++20", "-shared", "-fPIC", str(source),
                                "-o", str(library)], check=True)
            bridge = ctypes.CDLL(str(library))
            with DirectSession.from_native(bridge, "backline_direct_echo8", request_size=8) as session:
                if list(session.call(bytes(8) + bytes([1]) + bytes(7))) != [0, 1]:
                    raise RuntimeError("compiled echo returned incorrect predictions")
        print("PASS: C++ direct-pointer echo")
        return

    with DirectSession(lambda view, count: sum(view) % 2, request_size=25, queue_depth=2) as session:
        session.submit(bytes(range(25)))
        session.submit(bytes([1]) + bytes(range(1, 25)))
        if [session.collect(), session.collect()] != [0, 1]:
            raise RuntimeError("callback returned incorrect predictions")
    print("PASS: two complete 25-byte requests")


if __name__ == "__main__":
    main()
