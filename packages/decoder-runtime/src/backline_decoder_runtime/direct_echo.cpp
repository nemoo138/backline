#include <cstddef>

// One result bit per eight-byte request, using the same batch ABI as an external decoder.
extern "C" int backline_direct_echo8(const void *input, std::size_t count, unsigned char *output) {
    if (!input || !output) return -1;
    const auto *rows = static_cast<const unsigned char *>(input);
    for (std::size_t i = 0; i < count; ++i) output[i] = rows[8 * i] & 1;
    return 0;
}
