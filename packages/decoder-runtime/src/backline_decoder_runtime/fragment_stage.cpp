// Controller-side Catalyst local runtime_call ABI. The data pointer already addresses
// the flattened operand. Dimensions and strides are not part of this descriptor.
#include <cstdint>

extern "C" int __catalyst__transport__stage_payload(void *, const void *, std::uint64_t,
                                                     std::uint32_t);

template<class T> struct Operand {
    std::int64_t rank;
    T *data;
    std::uint8_t type;
};

extern "C" int __catalyst__transport__post(void *, std::uint32_t);
extern "C" int __catalyst__transport__collect(void *, void *, std::uint64_t);

// Catalyst owns this output for the lifetime of its uses in one exchange.
extern "C" void backline_fragment_workspace(void *, Operand<std::uint8_t> **out) {
    for (int i = 0; i < 8; ++i) (*out)->data[i] = 0;
}

struct RowInputs {
    Operand<void *> *session;
    Operand<std::uint8_t> *rows;
    Operand<std::uint64_t> *start;
    Operand<std::uint64_t> *width;
    Operand<std::uint8_t> *workspace;
};

extern "C" void backline_send_row_fragments(const RowInputs *args, Operand<std::int32_t> **result) {
    void *session = *args->session->data;
    const auto *row = args->rows->data + *args->start->data;
    auto *reply = args->workspace->data;
    const auto width = *args->width->data;
    int status = 0;
    for (std::uint64_t column = 0; column < width; column += 8) {
        const int staged = __catalyst__transport__stage_payload(session, row + column, 8, 2);
        __catalyst__transport__post(session, 0);
        const int collected = __catalyst__transport__collect(session, reply, 8);
        status |= (staged != 0 || collected != 0) ? 1 : reply[1];
    }
    // The scratch operand is private to this invocation; restore its declared value.
    for (int i = 0; i < 8; ++i) reply[i] = 0;
    *(*result)->data = status;
}
