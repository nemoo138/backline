#pragma once
// Synchronous local host/device round trips. Build with nvcc or hipcc (C++17).
#include <cstddef>
#include <cstdint>
#include <stdexcept>
#include <memory>
#include <initializer_list>

#if defined(__HIPCC__) || defined(__HIP_PLATFORM_AMD__)
#include <hip/hip_runtime.h>
#else
#include <cuda_runtime.h>
#endif

#ifdef BACKLINE_GPU_VERBS
extern "C" void* backline_rdma_open(const char*, unsigned char, unsigned char,
                                    void*, void*, std::size_t, char*, std::size_t);
extern "C" int backline_rdma_write(void*, int, std::uint32_t, char*, std::size_t);
extern "C" void backline_rdma_close(void*);
#endif

namespace backline {
namespace gpu {
#if defined(__HIPCC__) || defined(__HIP_PLATFORM_AMD__)
using Stream = hipStream_t;
inline void check(hipError_t status) {
    if (status != hipSuccess) throw std::runtime_error(hipGetErrorString(status));
}
inline void upload(void* dst, const void* src, std::size_t n, Stream stream) {
    check(hipMemcpyAsync(dst, src, n, hipMemcpyHostToDevice, stream));
}
inline void download(void* dst, const void* src, std::size_t n, Stream stream) {
    check(hipMemcpyAsync(dst, src, n, hipMemcpyDeviceToHost, stream));
}
inline void sync(Stream stream) { check(hipStreamSynchronize(stream)); }
#else
using Stream = cudaStream_t;
inline void check(cudaError_t status) {
    if (status != cudaSuccess) throw std::runtime_error(cudaGetErrorString(status));
}
inline void upload(void* dst, const void* src, std::size_t n, Stream stream) {
    check(cudaMemcpyAsync(dst, src, n, cudaMemcpyHostToDevice, stream));
}
inline void download(void* dst, const void* src, std::size_t n, Stream stream) {
    check(cudaMemcpyAsync(dst, src, n, cudaMemcpyDeviceToHost, stream));
}
inline void sync(Stream stream) { check(cudaStreamSynchronize(stream)); }
#endif
} // namespace gpu

struct BufferPair {
    void* host;
    void* device;
    std::size_t capacity;  // Bytes available at both addresses.
};

struct VerbsPort {
    const char* device;
    int port = 1;
    int gid_index = 0;
};

class LocalGpuTransport {
public:
    // Borrow four caller-owned contiguous buffers and a stream on the current device.
    // All five must outlive the transport. One producer; exclusive use between calls.
    LocalGpuTransport(BufferPair input, BufferPair output, gpu::Stream stream)
        : input_(input), output_(output), stream_(stream) {
        for (auto pair : {input, output}) {
            if (!pair.host || !pair.device || !pair.capacity)
                throw std::invalid_argument("expected nonempty host and device buffers");
        }
    }

#ifdef BACKLINE_GPU_VERBS
    // Register the caller's original buffers once. Missing peer-memory support is an error.
    LocalGpuTransport(BufferPair input, BufferPair output, gpu::Stream stream, VerbsPort nic)
        : LocalGpuTransport(input, output, stream) {
        if (!nic.device || !*nic.device || nic.port < 1 || nic.port > 255 ||
            nic.gid_index < 0 || nic.gid_index > 255)
            throw std::invalid_argument("invalid verbs device, port or GID index");
        if (input.capacity > UINT32_MAX || output.capacity > UINT32_MAX)
            throw std::invalid_argument("RDMA slot exceeds the verbs transfer length");
        gpu::sync(stream_);
        request_.reset(open(input_, nic));
        reply_.reset(open(output_, nic));
    }
#endif
    LocalGpuTransport(const LocalGpuTransport&) = delete;
    LocalGpuTransport& operator=(const LocalGpuTransport&) = delete;

    // Invoke launch(device_input, device_output, stream) after uploading input_bytes.
    // launch must enqueue all work on stream and check its kernel launch status.
    template<class Launch>
    void round_trip(const void* rows, std::size_t input_bytes, std::size_t output_bytes, Launch launch) {
        if (failed_) throw std::runtime_error("local GPU session failed; reopen it");
        if (rows != input_.host || !input_bytes || input_bytes > input_.capacity ||
            !output_bytes || output_bytes > output_.capacity)
            throw std::invalid_argument("unexpected input address or transfer length");
        try {
#ifdef BACKLINE_GPU_VERBS
            if (request_) {
                write(request_.get(), 0, input_bytes);
                launch(input_.device, output_.device, stream_);
                gpu::sync(stream_);  // Publish GPU output before the NIC reads it.
                write(reply_.get(), 1, output_bytes);
                return;
            }
#endif
            gpu::upload(input_.device, rows, input_bytes, stream_);
            launch(input_.device, output_.device, stream_);
            gpu::download(output_.host, output_.device, output_bytes, stream_);
            gpu::sync(stream_);
        } catch (...) {
            failed_ = true;
#ifdef BACKLINE_GPU_VERBS
            request_.reset();
            reply_.reset();
#endif
            // A callback can throw after enqueueing work. Drain before returning ownership.
            try { gpu::sync(stream_); } catch (...) {}
            throw;
        }
    }

private:
    BufferPair input_, output_;
    gpu::Stream stream_;
    bool failed_ = false;
#ifdef BACKLINE_GPU_VERBS
    struct CloseLink { void operator()(void* p) const { backline_rdma_close(p); } };
    std::unique_ptr<void, CloseLink> request_, reply_;
    static void* open(BufferPair pair, VerbsPort nic) {
        char error[512]{};
        void* p = backline_rdma_open(nic.device, nic.port, nic.gid_index, pair.host,
                                    pair.device, pair.capacity, error, sizeof(error));
        if (!p) throw std::runtime_error(error);
        return p;
    }
    static void write(void* link, int direction, std::size_t n) {
        char error[512]{};
        if (backline_rdma_write(link, direction, static_cast<std::uint32_t>(n), error, sizeof(error)))
            throw std::runtime_error(error);
    }
#endif
};
} // namespace backline
