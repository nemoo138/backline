/* Single-slot CPU/GPU peer for same-fabric RoCE. One QP per session, two
 * independent CQs: an incoming reply can beat polling our send completion. */
#define _POSIX_C_SOURCE 200809L
#include <arpa/inet.h>
#include <errno.h>
#include <infiniband/verbs.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

struct peer {
    uint64_t address;
    uint32_t key, qpn, psn, mtu;
    uint8_t gid[16];
};
struct endpoint {
    struct ibv_context *ctx;
    struct ibv_pd *pd;
    struct ibv_mr *tx, *rx;
    struct ibv_cq *send_cq, *recv_cq;
    struct ibv_qp *qp;
    struct peer local, remote;
    uint32_t timeout_ms;
    uint8_t port, gid_index;
    char error[256];
};

static int fail(struct endpoint *e, const char *op, const char *detail) {
    snprintf(e->error, sizeof(e->error), "%s: %s", op, detail);
    return -1;
}
#define CHECK(call) do { int rc_ = (call); if (rc_) return fail(e, #call, strerror(rc_ > 0 ? rc_ : errno)); } while (0)
#define REQUIRE(pointer) do { if (!(pointer)) return fail(e, #pointer, strerror(errno)); } while (0)

void remote_close(struct endpoint *e) {
    if (!e) return;
    if (e->qp) ibv_destroy_qp(e->qp);
    if (e->rx) ibv_dereg_mr(e->rx);
    if (e->tx) ibv_dereg_mr(e->tx);
    if (e->recv_cq) ibv_destroy_cq(e->recv_cq);
    if (e->send_cq) ibv_destroy_cq(e->send_cq);
    if (e->pd) ibv_dealloc_pd(e->pd);
    if (e->ctx) ibv_close_device(e->ctx);
    free(e);
}
const char *remote_error(struct endpoint *e) { return e->error; }

static int setup(struct endpoint *e, const char *dev, void *tx, uint32_t tx_size,
                 void *rx, uint32_t rx_size) {
    int count;
    struct ibv_device **devices = ibv_get_device_list(&count);
    REQUIRE(devices);
    for (int i = 0; i < count; ++i) {
        if (strcmp(dev, ibv_get_device_name(devices[i])) == 0) {
            e->ctx = ibv_open_device(devices[i]);
            break;
        }
    }
    ibv_free_device_list(devices);
    if (!e->ctx) return fail(e, "cannot open RDMA device", dev);
    struct ibv_port_attr port = {0};
    CHECK(ibv_query_port(e->ctx, e->port, &port));
    if (port.state != IBV_PORT_ACTIVE || port.link_layer != IBV_LINK_LAYER_ETHERNET)
        return fail(e, "port", "expected an active RoCE port");
    union ibv_gid gid;
    CHECK(ibv_query_gid(e->ctx, e->port, e->gid_index, &gid));
    if (!memcmp(gid.raw, (uint8_t[16]){0}, 16)) return fail(e, "port", "empty GID");
    memcpy(e->local.gid, gid.raw, 16);
    e->local.mtu = port.active_mtu;
    e->pd = ibv_alloc_pd(e->ctx); REQUIRE(e->pd);
    e->tx = ibv_reg_mr(e->pd, tx, tx_size, 0); REQUIRE(e->tx);
    e->rx = ibv_reg_mr(e->pd, rx, rx_size, IBV_ACCESS_LOCAL_WRITE | IBV_ACCESS_REMOTE_WRITE); REQUIRE(e->rx);
    e->local.address = (uintptr_t)rx;
    e->local.key = e->rx->rkey;
    e->send_cq = ibv_create_cq(e->ctx, 4, NULL, NULL, 0); REQUIRE(e->send_cq);
    e->recv_cq = ibv_create_cq(e->ctx, 4, NULL, NULL, 0); REQUIRE(e->recv_cq);
    struct ibv_qp_init_attr init = {0};
    init.qp_type = IBV_QPT_RC;
    init.send_cq = e->send_cq;
    init.recv_cq = e->recv_cq;
    init.cap.max_send_wr = init.cap.max_recv_wr = 1;
    init.cap.max_send_sge = init.cap.max_recv_sge = 1;
    e->qp = ibv_create_qp(e->pd, &init); REQUIRE(e->qp);
    e->local.qpn = e->qp->qp_num;
    struct ibv_qp_attr a = {0};
    a.qp_state = IBV_QPS_INIT;
    a.port_num = e->port;
    a.qp_access_flags = IBV_ACCESS_REMOTE_WRITE;
    CHECK(ibv_modify_qp(e->qp, &a, IBV_QP_STATE | IBV_QP_PKEY_INDEX | IBV_QP_PORT | IBV_QP_ACCESS_FLAGS));
    return 0;
}

void *remote_open(const char *device, uint8_t port, uint8_t gid_index, uint32_t psn,
                  void *tx, uint32_t tx_size, void *rx, uint32_t rx_size, uint32_t timeout_ms,
                  struct peer *offer, char *error, size_t error_size) {
    struct endpoint *e = calloc(1, sizeof(*e));
    if (!e) { snprintf(error, error_size, "out of memory"); return NULL; }
    e->port = port;
    e->gid_index = gid_index;
    e->local.psn = psn;
    e->timeout_ms = timeout_ms;
    if (setup(e, device, tx, tx_size, rx, rx_size)) {
        snprintf(error, error_size, "%s", e->error);
        remote_close(e);
        return NULL;
    }
    *offer = e->local;
    return e;
}

static int post_receive(struct endpoint *e) {
    struct ibv_recv_wr wr = {0}, *bad;
    CHECK(ibv_post_recv(e->qp, &wr, &bad));
    return 0;
}

int remote_connect(struct endpoint *e, const struct peer *peer) {
    e->remote = *peer;
    struct ibv_qp_attr a = {0};
    a.qp_state = IBV_QPS_RTR;
    a.path_mtu = peer->mtu < e->local.mtu ? peer->mtu : e->local.mtu;
    a.dest_qp_num = peer->qpn;
    a.rq_psn = peer->psn;
    a.min_rnr_timer = 12;
    a.ah_attr.port_num = e->port;
    a.ah_attr.is_global = 1;
    memcpy(a.ah_attr.grh.dgid.raw, peer->gid, 16);
    a.ah_attr.grh.sgid_index = e->gid_index;
    a.ah_attr.grh.hop_limit = 32;
    CHECK(ibv_modify_qp(e->qp, &a, IBV_QP_STATE | IBV_QP_AV | IBV_QP_PATH_MTU | IBV_QP_DEST_QPN |
                        IBV_QP_RQ_PSN | IBV_QP_MAX_DEST_RD_ATOMIC | IBV_QP_MIN_RNR_TIMER));
    a.qp_state = IBV_QPS_RTS;
    a.timeout = 14;
    a.retry_cnt = a.rnr_retry = 7;
    a.sq_psn = e->local.psn;
    CHECK(ibv_modify_qp(e->qp, &a, IBV_QP_STATE | IBV_QP_TIMEOUT | IBV_QP_RETRY_CNT |
                        IBV_QP_RNR_RETRY | IBV_QP_SQ_PSN | IBV_QP_MAX_QP_RD_ATOMIC));
    return post_receive(e);
}

static uint64_t millis(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}
static int completion(struct endpoint *e, struct ibv_cq *cq, struct ibv_wc *wc) {
    uint64_t deadline = millis() + e->timeout_ms;
    do {
        int n = ibv_poll_cq(cq, 1, wc);
        if (n < 0) return fail(e, "ibv_poll_cq", "failed");
        if (n) {
            if (wc->status == IBV_WC_SUCCESS) return 0;
            return fail(e, "RDMA completion", ibv_wc_status_str(wc->status));
        }
    } while (millis() < deadline);
    return fail(e, "RDMA completion", "timed out");
}

int remote_send(struct endpoint *e, uint32_t n) {
    if (n > e->tx->length) return fail(e, "send", "length exceeds registered buffer");
    struct ibv_send_wr wr = {0}, *bad;
    struct ibv_sge sg = {0};
    wr.send_flags = IBV_SEND_SIGNALED;
    wr.imm_data = htonl(n);
    if (n) {
        sg.addr = (uintptr_t)e->tx->addr;
        sg.length = n;
        sg.lkey = e->tx->lkey;
        wr.sg_list = &sg;
        wr.num_sge = 1;
        wr.opcode = IBV_WR_RDMA_WRITE_WITH_IMM;
        wr.wr.rdma.remote_addr = e->remote.address;
        wr.wr.rdma.rkey = e->remote.key;
    } else {
        wr.opcode = IBV_WR_SEND_WITH_IMM;  /* Explicit end of stream or ACK. */
    }
    CHECK(ibv_post_send(e->qp, &wr, &bad));
    struct ibv_wc wc;
    if (completion(e, e->send_cq, &wc)) return -1;
    if (wc.opcode != (n ? IBV_WC_RDMA_WRITE : IBV_WC_SEND)) return fail(e, "send", "unexpected completion");
    return 0;
}

int remote_receive(struct endpoint *e, uint32_t *length) {
    struct ibv_wc wc;
    if (completion(e, e->recv_cq, &wc)) return -1;
    if (!(wc.wc_flags & IBV_WC_WITH_IMM)) return fail(e, "receive", "missing immediate length");
    *length = ntohl(wc.imm_data);
    if (wc.byte_len != *length || *length > e->rx->length ||
        wc.opcode != (*length ? IBV_WC_RECV_RDMA_WITH_IMM : IBV_WC_RECV))
        return fail(e, "receive", "invalid completion or length");
    return *length ? post_receive(e) : 0;
}
