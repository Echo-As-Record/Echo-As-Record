// Match c10/core/GeneratorImpl.h in the pinned Linux CPU wheels. Only the
// restricted interpreter loads this symbol, before importing torch._C. Do not
// interpose libc file operations or provide a reusable seed in the jail.
#include <cerrno>
#include <cstdint>
#include <sys/random.h>
#include <unistd.h>

namespace c10::detail {
std::uint64_t getNonDeterministicRandom(bool cuda) {
    if (cuda) _exit(125);
    std::uint64_t seed;
    ssize_t n;
    do {
        n = getrandom(&seed, sizeof seed, 0);
    } while (n < 0 && errno == EINTR);
    if (n != sizeof seed) _exit(125);
    return seed;
}
}  // namespace c10::detail
