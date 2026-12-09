// Tier 2 local CPU transport. Two RC QPs on one port; no external peer.
#include <infiniband/verbs.h>
#include <arpa/inet.h>
#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstring>
#include <memory>
#include <stdexcept>
#include <string>

namespace {
void check(int code, const char *operation) {
    if (code) throw std::runtime_error(std::string(operation) + ": " + std::strerror(code));
}
template<typename T> T *required(T *pointer, const char *operation) {
    if (!pointer) throw std::runtime_error(std::string(operation) + ": " + std::strerror(errno));
    return pointer;
}
struct Endpoint {
    ibv_cq *cq{};
    ibv_mr *mr{};
    ibv_qp *qp{};
};
struct Session {
    ibv_context *context{};
    ibv_pd *pd{};
    Endpoint ep[2]{};
    bool failed{};
    ~Session() {
        for (auto &e : ep) if (e.qp) ibv_destroy_qp(e.qp);
        for (auto &e : ep) {
            if (e.mr) ibv_dereg_mr(e.mr);
            if (e.cq) ibv_destroy_cq(e.cq);
        }
        if (pd) ibv_dealloc_pd(pd);
        if (context) ibv_close_device(context);
    }
};

void setup(Session &s, const char *device, unsigned char port, unsigned char gid_index,
           void *controller, void *coprocessor, size_t capacity) {
    int count = 0;
    std::unique_ptr<ibv_device*, decltype(&ibv_free_device_list)> devices(
        required(ibv_get_device_list(&count), "ibv_get_device_list"), ibv_free_device_list);
    for (int i = 0; i < count; ++i) {
        if (std::strcmp(device, ibv_get_device_name(devices.get()[i])) == 0) {
            s.context = required(ibv_open_device(devices.get()[i]), "ibv_open_device");
            break;
        }
    }
    if (!s.context) throw std::runtime_error(std::string("RDMA device not visible: ") + device);
    ibv_port_attr attrs{};
    check(ibv_query_port(s.context, port, &attrs), "ibv_query_port");
    if (attrs.state != IBV_PORT_ACTIVE) throw std::runtime_error("RDMA port is not active");
    const bool global = attrs.link_layer == IBV_LINK_LAYER_ETHERNET ||
                        (attrs.flags & IBV_QPF_GRH_REQUIRED);
    ibv_gid gid{};
    if (global) {
        check(ibv_query_gid(s.context, port, gid_index, &gid), "ibv_query_gid");
        ibv_gid zero{};
        if (!std::memcmp(&gid, &zero, sizeof(gid))) throw std::runtime_error("empty RDMA GID");
    }
    s.pd = required(ibv_alloc_pd(s.context), "ibv_alloc_pd");
    for (int i = 0; i < 2; ++i) {
        auto &e = s.ep[i];
        e.mr = required(ibv_reg_mr(s.pd, i ? coprocessor : controller, capacity,
                                   IBV_ACCESS_LOCAL_WRITE | IBV_ACCESS_REMOTE_WRITE), "ibv_reg_mr");
        e.cq = required(ibv_create_cq(s.context, 4, nullptr, nullptr, 0), "ibv_create_cq");
        ibv_qp_init_attr init{};
        init.qp_type = IBV_QPT_RC;
        init.send_cq = init.recv_cq = e.cq;
        init.cap.max_send_wr = init.cap.max_recv_wr = 1;
        init.cap.max_send_sge = init.cap.max_recv_sge = 1;
        e.qp = required(ibv_create_qp(s.pd, &init), "ibv_create_qp");
        ibv_qp_attr a{};
        a.qp_state = IBV_QPS_INIT;
        a.port_num = port;
        a.qp_access_flags = IBV_ACCESS_REMOTE_WRITE;
        check(ibv_modify_qp(e.qp, &a, IBV_QP_STATE | IBV_QP_PKEY_INDEX | IBV_QP_PORT |
                            IBV_QP_ACCESS_FLAGS), "QP INIT");
    }
    for (int i = 0; i < 2; ++i) {
        ibv_qp_attr a{};
        a.qp_state = IBV_QPS_RTR;
        a.path_mtu = attrs.active_mtu;
        a.dest_qp_num = s.ep[1-i].qp->qp_num;
        a.rq_psn = 1;
        a.min_rnr_timer = 12;
        a.ah_attr.port_num = port;
        a.ah_attr.dlid = attrs.lid;
        if (global) {
            a.ah_attr.is_global = 1;
            a.ah_attr.grh.dgid = gid;
            a.ah_attr.grh.sgid_index = gid_index;
            a.ah_attr.grh.hop_limit = 1;
        }
        check(ibv_modify_qp(s.ep[i].qp, &a, IBV_QP_STATE | IBV_QP_AV | IBV_QP_PATH_MTU |
                            IBV_QP_DEST_QPN | IBV_QP_RQ_PSN | IBV_QP_MAX_DEST_RD_ATOMIC |
                            IBV_QP_MIN_RNR_TIMER), "QP RTR");
        a.qp_state = IBV_QPS_RTS;
        a.timeout = 14;
        a.retry_cnt = a.rnr_retry = 7;
        a.sq_psn = 1;
        check(ibv_modify_qp(s.ep[i].qp, &a, IBV_QP_STATE | IBV_QP_TIMEOUT | IBV_QP_RETRY_CNT |
                            IBV_QP_RNR_RETRY | IBV_QP_SQ_PSN | IBV_QP_MAX_QP_RD_ATOMIC), "QP RTS");
    }
}

ibv_wc wait_completion(ibv_cq *cq, ibv_wc_opcode expected, std::chrono::steady_clock::time_point deadline) {
    ibv_wc wc{};
    for (;;) {
        const int found = ibv_poll_cq(cq, 1, &wc);
        if (found < 0) throw std::runtime_error("ibv_poll_cq failed");
        if (found == 1) break;
        if (std::chrono::steady_clock::now() >= deadline) throw std::runtime_error("RDMA completion timeout");
    }
    if (wc.status != IBV_WC_SUCCESS) throw std::runtime_error(ibv_wc_status_str(wc.status));
    if (wc.opcode != expected) throw std::runtime_error("unexpected RDMA completion opcode");
    return wc;
}
}
extern "C" void *backline_rdma_open(const char *dev, unsigned char port, unsigned char gid,
                                    void *a, void *b, size_t capacity, char *error, size_t errlen) {
    try {
        auto s = std::make_unique<Session>();
        setup(*s, dev, port, gid, a, b, capacity);
        return s.release();
    } catch (const std::exception &ex) {
        std::snprintf(error, errlen, "%s", ex.what());
        return nullptr;
    }
}
extern "C" int backline_rdma_write(void *handle, int from, uint32_t length, char *error, size_t errlen) {
    auto *s = static_cast<Session*>(handle);
    try {
        if (s->failed) throw std::runtime_error("RDMA session failed; reopen it");
        if (from != 0 && from != 1) throw std::runtime_error("invalid RDMA direction");
        auto &src = s->ep[from];
        auto &dst = s->ep[1-from];
        if (!length || length > src.mr->length) throw std::runtime_error("invalid RDMA write length");
        ibv_recv_wr receive{}, *bad_recv{};
        check(ibv_post_recv(dst.qp, &receive, &bad_recv), "ibv_post_recv");
        ibv_sge sg{};
        sg.addr = reinterpret_cast<uintptr_t>(src.mr->addr);
        sg.length = length;
        sg.lkey = src.mr->lkey;
        ibv_send_wr send{}, *bad_send{};
        send.sg_list = &sg;
        send.num_sge = 1;
        send.opcode = IBV_WR_RDMA_WRITE_WITH_IMM;
        send.send_flags = IBV_SEND_SIGNALED;
        send.imm_data = htonl(length);
        send.wr.rdma.remote_addr = reinterpret_cast<uintptr_t>(dst.mr->addr);
        send.wr.rdma.rkey = dst.mr->rkey;
        check(ibv_post_send(src.qp, &send, &bad_send), "ibv_post_send");
        auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(5);
        wait_completion(src.cq, IBV_WC_RDMA_WRITE, deadline);
        auto wc = wait_completion(dst.cq, IBV_WC_RECV_RDMA_WITH_IMM, deadline);
        if (!(wc.wc_flags & IBV_WC_WITH_IMM) || ntohl(wc.imm_data) != length)
            throw std::runtime_error("invalid RDMA receive notification");
        return 0;
    } catch (const std::exception &ex) {
        s->failed = true;
        std::snprintf(error, errlen, "%s", ex.what());
        return -1;
    }
}
extern "C" void backline_rdma_close(void *handle) { delete static_cast<Session*>(handle); }
