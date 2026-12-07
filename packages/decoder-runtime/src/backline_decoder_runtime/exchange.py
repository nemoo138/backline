"""Compiled FIFO exchanges for an already primed PennyLane Backline pipeline."""
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from weakref import finalize

from .build import _build_fragment_stage


def build_exchange(device, *, request_size, exchange_size=16):
    """Build a two-wire QNode: (uint8 rows, uint64 oldest, uint64 next) -> bits + status.

    The caller fills the queue first and drains it afterwards. Each iteration frees
    a slot before submitting the replacement. Both ID ranges must be consecutive.
    On a local CPU memcpy controller, each call reuses a single reply buffer
    while sending the input rows as individually acknowledged eight-byte fragments.
    """
    if not 8 <= request_size <= 4096 or not 1 <= exchange_size <= 256:
        raise ValueError("expected request_size in [8, 4096] and exchange_size in [1, 256]")
    import jax.numpy as jnp
    import pennylane as qp

    header = jnp.asarray(list(struct.pack("<II", request_size, 1)), dtype=jnp.uint8)
    shifts = 8 * jnp.arange(8, dtype=jnp.uint64)

    def id_bytes(value):
        return ((value >> shifts) & 255).astype(jnp.uint8)

    controller = device.controller
    local_memcpy = (device.transport.name == "memcpy" and controller.hardware == "cpu"
                    and not controller.remote and len(device.coprocessors) == 1)
    wire_width = (request_size + 7) // 8 * 8
    fragment_library = None
    if local_memcpy:
        artifacts = TemporaryDirectory(prefix="backline-exchange-")
        try:
            fragment_library = str(_build_fragment_stage(Path(artifacts.name) / "libfragment_stage.so"))
        except BaseException:
            artifacts.cleanup()
            raise

    @qp.qjit(capture=True, collect_decomp_rules=False)
    @qp.set_shots(1)
    @qp.qnode(device, mcm_method="one-shot")
    def exchange(rows, oldest, next_id):
        if rows.shape != (exchange_size, request_size) or rows.dtype != jnp.uint8:
            raise ValueError("expected uint8 rows of shape (exchange_size, request_size)")
        if oldest.dtype != jnp.uint64 or next_id.dtype != jnp.uint64:
            raise ValueError("request IDs must be uint64 (enable JAX x64)")
        if request_size % 8:
            rows = jnp.pad(rows, ((0, 0), (0, 8 - request_size % 8)))
        if local_memcpy:
            flat = rows.reshape(-1)
            session = qp.runtime_call("__catalyst__transport__get_session__call", 0,
                                      device.coprocessors[0].name or "coprocessor.0",
                                      signature="(i32, str) -> ptr")
            _, scratch = qp.runtime_call("backline_fragment_workspace", signature="(out) -> void",
                                         out_bytes=8, library=fragment_library)
        measured = []
        error = jnp.uint8(0)
        for i in range(exchange_size):
            offset = jnp.uint64(i)
            reply = qp.backline.decode(id_bytes(oldest + offset), bitpack=False, decoder_id=4)
            error |= reply[1]
            error |= qp.backline.decode(header, bitpack=False, decoder_id=1)[1]
            if local_memcpy:
                status = qp.runtime_call("backline_send_row_fragments", session, flat,
                                         i * wire_width, wire_width, scratch,
                                         signature="(ptr, buf, u64, u64, buf) -> i32",
                                         library=fragment_library)
                error |= status.astype(jnp.uint8)
            else:
                for column in range(0, request_size, 8):
                    chunk = rows[i, column:column + 8]
                    error |= qp.backline.decode(chunk, bitpack=False, decoder_id=2)[1]
            error |= qp.backline.decode(id_bytes(next_id + offset), bitpack=False, decoder_id=3)[1]
            qp.cond(reply[0] == 1, qp.X)(0)
            measured.append(qp.measure(0, reset=True))
        qp.cond(error != 0, qp.X)(1)
        measured.append(qp.measure(1))
        return qp.sample(measured)

    if local_memcpy:
        # QJIT may compile lazily or recompile. Keep its library until the callable is released.
        finalize(exchange, artifacts.cleanup)
    return exchange
