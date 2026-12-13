/* Compatibility for libpq and CPython, not an enforcement boundary. The worker
 * cannot invoke connect/bind even if this shim is removed. The trusted daemon
 * authenticates each one-byte request independently of this lookup table. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stddef.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static pthread_mutex_t serial = PTHREAD_MUTEX_INITIALIZER;

static char port(const struct sockaddr *addr, socklen_t n) {
    const struct sockaddr_un *un = (const struct sockaddr_un *)addr;
    size_t offset = offsetof(struct sockaddr_un, sun_path);
    if (!addr || n <= offset || n > sizeof(*un) || un->sun_family != AF_UNIX)
        return 0;
    size_t length = strnlen(un->sun_path, n - offset);
    static const struct { const char *path; char tag; } ports[] = {
        {"/grants/.s.PGSQL.5432", 'p'}, {"/grants/broker.sock", 'b'},
        {"/grants/model.sock", 'm'}, {"/state/storage.sock", 's'}
    };
    for (size_t i = 0; i < sizeof(ports) / sizeof(ports[0]); ++i)
        if (length == strlen(ports[i].path) && !memcmp(un->sun_path, ports[i].path, length))
            return ports[i].tag;
    return 0;
}

static int exchange(char tag) {
    char response = 0;
    struct iovec data = {&response, 1};
    union { struct cmsghdr align; char bytes[CMSG_SPACE(sizeof(int))]; } buf;
    struct msghdr msg = {.msg_iov = &data, .msg_iovlen = 1,
                         .msg_control = buf.bytes, .msg_controllen = sizeof(buf.bytes)};
    if (TEMP_FAILURE_RETRY(send(3, &tag, 1, MSG_NOSIGNAL)) != 1)
        return -1;
    ssize_t n = TEMP_FAILURE_RETRY(recvmsg(3, &msg, MSG_CMSG_CLOEXEC));
    struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
    if (n != 1 || response != tag || msg.msg_flags & (MSG_TRUNC | MSG_CTRUNC) ||
        !c || c->cmsg_level != SOL_SOCKET || c->cmsg_type != SCM_RIGHTS ||
        c->cmsg_len != CMSG_LEN(sizeof(int)) || CMSG_NXTHDR(&msg, c)) {
        /* No further use after any protocol error, including a partial exchange. */
        _exit(125);
    }
    int fd;
    memcpy(&fd, CMSG_DATA(c), sizeof(fd));
    return fd;
}

int connect(int fd, const struct sockaddr *address, socklen_t size) {
    char tag = port(address, size);
    int domain, type;
    socklen_t length = sizeof(int);
    if (fd <= 3 || !tag || getsockopt(fd, SOL_SOCKET, SO_DOMAIN, &domain, &length) ||
        domain != AF_UNIX || getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &length) ||
        type != SOCK_STREAM) {
        errno = EPERM;
        return -1;
    }
    int flags = fcntl(fd, F_GETFL), desc = fcntl(fd, F_GETFD);
    if (flags < 0 || desc < 0) return -1;
    /* Exactly one outstanding request, including concurrent libpq callers. */
    int previous;
    if (pthread_setcancelstate(PTHREAD_CANCEL_DISABLE, &previous) || pthread_mutex_lock(&serial))
        _exit(125);
    int stream = exchange(tag);
    int rc = -1;
    if (stream >= 0) {
        if (!fcntl(stream, F_SETFL, flags & O_NONBLOCK) &&
            dup3(stream, fd, (desc & FD_CLOEXEC) ? O_CLOEXEC : 0) >= 0)
            rc = 0;
        close(stream);
    }
    int error = errno;
    if (pthread_mutex_unlock(&serial) || pthread_setcancelstate(previous, NULL)) _exit(125);
    errno = error;
    return rc;
}
