"""Compiled FIFO exchanges for an already primed PennyLane Backline pipeline."""
import struct


def build_exchange(device, *, request_size, exchange_size=16):
    """Build a two-wire QNode: (uint8 rows, uint64 oldest, uint64 next) -> bits + status.

    The caller fills the queue first and drains it afterwards. Each iteration frees
    a slot before submitting the replacement. Both ID ranges must be consecutive.
    """
    if not 8 <= request_size <= 4096 or not 1 <= exchange_size <= 256:
        raise ValueError("expected request_size in [8, 4096] and exchange_size in [1, 256]")
    import jax.numpy as jnp
    import pennylane as qp

    header = jnp.asarray(list(struct.pack("<II", request_size, 1)), dtype=jnp.uint8)
    shifts = 8 * jnp.arange(8, dtype=jnp.uint64)

    def id_bytes(value):
        return ((value >> shifts) & 255).astype(jnp.uint8)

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
        measured = []
        error = jnp.uint8(0)
        for i in range(exchange_size):
            offset = jnp.uint64(i)
            reply = qp.backline.decode(id_bytes(oldest + offset), bitpack=False, decoder_id=4)
            error |= reply[1]
            error |= qp.backline.decode(header, bitpack=False, decoder_id=1)[1]
            for column in range(0, request_size, 8):
                chunk = rows[i, column:column + 8]
                error |= qp.backline.decode(chunk, bitpack=False, decoder_id=2)[1]
            error |= qp.backline.decode(id_bytes(next_id + offset), bitpack=False, decoder_id=3)[1]
            qp.cond(reply[0] == 1, qp.X)(0)
            measured.append(qp.measure(0, reset=True))
        qp.cond(error != 0, qp.X)(1)
        measured.append(qp.measure(1))
        return qp.sample(measured)

    return exchange
