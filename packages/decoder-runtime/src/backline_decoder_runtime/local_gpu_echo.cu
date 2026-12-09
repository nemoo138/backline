// Example shared library for DirectSession.from_native(). One active binding.
#include "local_gpu_transport.hpp"
#include <cstdio>

namespace {
constexpr std::size_t width = 102;
std::unique_ptr<backline::LocalGpuTransport> session;
unsigned char* host_output;
char last_error[512];

__global__ void xor_bytes(const unsigned char* input, unsigned char* output, unsigned n) {
    unsigned i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i < n) output[i] = input[i] ^ 0xa5;
}
}
extern "C" const char* echo_error() { return last_error; }
extern "C" void echo_close() { session.reset(); }

extern "C" int echo_open(void* host_in, void* gpu_in, void* host_out, void* gpu_out,
                         std::size_t capacity, backline::gpu::Stream stream,
                         const char* nic, int port, int gid_index) {
    try {
        if (session) throw std::logic_error("echo already open");
        backline::BufferPair in{host_in, gpu_in, capacity}, out{host_out, gpu_out, capacity};
        if (nic) {
#ifdef BACKLINE_GPU_VERBS
            session = std::make_unique<backline::LocalGpuTransport>(
                in, out, stream, backline::VerbsPort{nic, port, gid_index});
#else
            throw std::invalid_argument("build with BACKLINE_GPU_VERBS for RDMA");
#endif
        } else {
            session = std::make_unique<backline::LocalGpuTransport>(in, out, stream);
        }
        host_output = static_cast<unsigned char*>(host_out);
        return 0;
    } catch (const std::exception& e) {
        std::snprintf(last_error, sizeof(last_error), "%s", e.what());
        return -1;
    }
}

extern "C" int echo_batch(const void* rows, std::size_t count, unsigned char* predictions) {
    try {
        if (!session || !predictions || !count || count > 32)
            throw std::invalid_argument("expected 1 to 32 rows in an open echo session");
        const unsigned n = static_cast<unsigned>(count * width);
        session->round_trip(rows, n, n, [n](void* input, void* output, backline::gpu::Stream stream) {
            xor_bytes<<<(n + 255) / 256, 256, 0, stream>>>(
                static_cast<const unsigned char*>(input), static_cast<unsigned char*>(output), n);
#if defined(__HIPCC__) || defined(__HIP_PLATFORM_AMD__)
            backline::gpu::check(hipGetLastError());
#else
            backline::gpu::check(cudaGetLastError());
#endif
        });
        // The transport returns all bytes in host_output. The decoder ABI returns a bit per row.
        for (std::size_t i = 0; i < count; ++i) predictions[i] = host_output[i * width] & 1;
        return 0;
    } catch (const std::exception& e) {
        std::snprintf(last_error, sizeof(last_error), "%s", e.what());
        return -1;
    }
}
