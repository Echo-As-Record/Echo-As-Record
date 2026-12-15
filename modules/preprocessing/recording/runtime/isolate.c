/* Linux x86-64 or little-endian AArch64. Static entry point; never load a provider or parse untrusted
 * media before confinement. No host listeners, inherited environment or ambient FDs.
 * Each child handles at most one recording and cannot create other processes. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/landlock.h>
#include <linux/seccomp.h>
#include <sched.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

/* Only admit the native 64-bit syscall ABI. Unsupported, compat and big-endian
 * ABIs must not inherit another architecture's syscall numbers or loader. */
#if defined(__aarch64__) && defined(__AARCH64EL__) && defined(__LP64__)
#define NATIVE_ARCH AUDIT_ARCH_AARCH64
#define LOADER "/lib/ld-linux-aarch64.so.1"
#define MULTIARCH_LIB "/lib/aarch64-linux-gnu"
#elif defined(__x86_64__) && defined(__LP64__)
#define NATIVE_ARCH AUDIT_ARCH_X86_64
#define LOADER "/lib64/ld-linux-x86-64.so.2"
#define MULTIARCH_LIB "/lib/x86_64-linux-gnu"
#else
#error "Unsupported recording sandbox target"
#endif

#define REQUIRE(x) do { if (!(x)) { fprintf(stderr, "isolation:%d:%d\n", __LINE__, errno); _exit(125); } } while (0)
#define READ (LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_READ_DIR)
#define EXEC LANDLOCK_ACCESS_FS_EXECUTE
#define WRITE LANDLOCK_ACCESS_FS_WRITE_FILE
#define TRUNC (1ULL << 14)
static void allow(int rules, const char *path, uint64_t mask, int optional) {
    int fd = open(path, O_PATH | O_CLOEXEC);
    if (optional && fd < 0 && (errno == ENOENT || errno == ENOTDIR)) return;
    struct stat st;
    REQUIRE(fd >= 0 && !fstat(fd, &st));
    if (!S_ISDIR(st.st_mode)) mask &= ~LANDLOCK_ACCESS_FS_READ_DIR;
    struct landlock_path_beneath_attr attr = {.allowed_access = mask, .parent_fd = fd};
    REQUIRE(!syscall(SYS_landlock_add_rule, rules, LANDLOCK_RULE_PATH_BENEATH, &attr, 0));
    close(fd);
}


static void limit(int key, rlim_t value) {
    struct rlimit r;
    REQUIRE(!getrlimit(key, &r));
    r.rlim_cur = r.rlim_max = value < r.rlim_max ? value : r.rlim_max;
    REQUIRE(!setrlimit(key, &r));
}

#define OK(name) BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_##name, 0, 1), \
                 BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ALLOW)
#define LOAD(field) BPF_STMT(BPF_LD|BPF_W|BPF_ABS, offsetof(struct seccomp_data, field))
#ifndef EAR_CHROOT_CPU
static void write_map(const char *path, const char *value) {
    int fd = open(path, O_WRONLY|O_CLOEXEC);
    REQUIRE(fd >= 0 && write(fd, value, strlen(value)) == (ssize_t)strlen(value));
    REQUIRE(!close(fd));
}

/* NVIDIA's UVM helper must bind an abstract Unix address during cuInit.
 * Never bind in the caller's namespace. No interfaces, peers or inherited sockets. */
static void private_net(void) {
    char uid[64], gid[64];
    snprintf(uid, sizeof(uid), "%u %u 1", geteuid(), geteuid());
    snprintf(gid, sizeof(gid), "%u %u 1", getegid(), getegid());
    REQUIRE(!unshare(CLONE_NEWUSER|CLONE_NEWNET));
    write_map("/proc/self/uid_map", uid);
    write_map("/proc/self/setgroups", "deny");
    write_map("/proc/self/gid_map", gid);
}

#endif

static void restrict_calls(int cuda, int decoder) {
#ifdef EAR_CHROOT_CPU
    /* glibc NPTL and the pinned static musl decoder differ only by the
     * obsolete CLONE_DETACHED bit. Never extend the model's thread ABI. */
    const unsigned nptl = CLONE_VM | CLONE_FS | CLONE_FILES | CLONE_SIGHAND | CLONE_THREAD |
                          CLONE_SYSVSEM | CLONE_SETTLS | CLONE_PARENT_SETTID | CLONE_CHILD_CLEARTID;
#else
    (void)decoder;
#endif
    struct sock_filter code[] = {
        LOAD(arch), BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, NATIVE_ARCH, 1, 0),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_KILL_PROCESS), LOAD(nr),
        /* libc falls back to clone for pthreads. No processes or new namespaces. */
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_clone3, 0, 1),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO|ENOSYS),
#ifdef EAR_CHROOT_CPU
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_clone, 0, 7), LOAD(args[0]),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, nptl, 1, 0),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, decoder ? nptl | CLONE_DETACHED : nptl, 0, 2),
        /* Both supported ABIs are little-endian; reject nonzero upper flags. */
        BPF_STMT(BPF_LD|BPF_W|BPF_ABS, offsetof(struct seccomp_data, args[0]) + 4),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, 0, 1, 0),
#else
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_clone, 0, 4), LOAD(args[0]),
        BPF_JUMP(BPF_JMP|BPF_JSET|BPF_K, CLONE_THREAD, 1, 0),
#endif
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO|EPERM),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ALLOW),
        OK(read), OK(write), OK(readv), OK(writev), OK(pread64), OK(pwrite64),
        OK(close), OK(close_range), OK(lseek), OK(openat), OK(fstat), OK(newfstatat),
        OK(statx), OK(faccessat), OK(faccessat2), OK(getdents64), OK(readlinkat), OK(fcntl),
        OK(dup), OK(dup3), OK(ioctl), OK(flock), OK(unlinkat), OK(mkdirat), OK(renameat), OK(renameat2),
#if defined(__x86_64__)
        /* AArch64 uses the *at, dup3, pipe2 and p* variants above/below. */
        OK(open), OK(stat), OK(lstat), OK(access), OK(readlink), OK(dup2), OK(unlink),
        OK(mkdir), OK(rmdir), OK(rename), OK(arch_prctl), OK(time), OK(poll),
        OK(select), OK(epoll_wait), OK(pipe),
#elif defined(__aarch64__)
        OK(epoll_pwait),
#endif
        OK(ftruncate), OK(fsync), OK(fdatasync), OK(getcwd), OK(chdir), OK(umask),
        OK(mmap), OK(mprotect), OK(munmap), OK(mremap), OK(madvise), OK(brk),
        OK(mlock), OK(munlock), OK(mincore), OK(memfd_create), OK(msync),
        OK(exit), OK(exit_group), OK(execve), OK(rseq),
        OK(set_tid_address), OK(set_robust_list), OK(futex), OK(sched_yield),
        OK(sched_getaffinity), OK(sched_getparam), OK(sched_getscheduler), OK(getcpu),
        OK(rt_sigaction), OK(rt_sigprocmask), OK(rt_sigreturn), OK(sigaltstack),
        OK(getpid), OK(getppid), OK(gettid), OK(getgid), OK(getuid), OK(geteuid),
        OK(getegid), OK(getgroups), OK(uname), OK(sysinfo), OK(getrandom),
        OK(clock_gettime), OK(clock_getres), OK(gettimeofday), OK(times),
        OK(clock_nanosleep), OK(nanosleep), OK(getrlimit), OK(getrusage),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_prlimit64, 0, 4), LOAD(args[0]),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, 0, 1, 0),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO|EPERM),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ALLOW),
        OK(statfs), OK(fstatfs), OK(ppoll), OK(pselect6),
        OK(epoll_create1), OK(epoll_ctl), OK(eventfd2), OK(pipe2),
        /* Only in the new empty netns. No connect, accept, sendto, sendmsg or socketpair. */
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_bind, 6, 0),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_listen, 5, 0),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_socket, 0, 5),
        LOAD(args[0]), BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, AF_UNIX, 0, 3),
        LOAD(args[1]), BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SOCK_SEQPACKET|SOCK_CLOEXEC, 0, 1),
        BPF_STMT(BPF_RET|BPF_K, cuda ? SECCOMP_RET_ALLOW : (SECCOMP_RET_ERRNO|EPERM)),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO|EPERM)
    };
    struct sock_fprog p = {.len = sizeof(code) / sizeof(*code), .filter = code};
    REQUIRE(!prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &p));
}

#ifdef EAR_CHROOT_CPU
#ifndef EAR_MEDIA_FIRST
#define EAR_MEDIA_FIRST 400000
#endif
/* Invoked only after the broker has installed the jail and irreversibly dropped IDs.
 * Not a setuid binary. No access to proc, devices, host paths or broker sockets. */
int main(int argc, char **argv) {
    REQUIRE(argc > 2 && argc < 128 && getuid() >= EAR_MEDIA_FIRST && getuid() < EAR_MEDIA_FIRST + 100000);
    REQUIRE(getuid() == geteuid() && getuid() == getgid() && getgid() == getegid());
    REQUIRE(!getgroups(0, NULL) && prctl(PR_GET_NO_NEW_PRIVS,0,0,0,0) == 1);
    REQUIRE(!close_range(3, ~0U, 0));
#ifdef EAR_ASCEND
    /* Private broker-only CPU lane; no proxy command reaches this entry. */
    int features = argc == 3 && !strcmp(argv[1], "features") && !strcmp(argv[2], "--cpu");
#else
    int features = 0;
#endif
    int model = features || !strcmp(argv[1], "recognize");
    int session = model && !strcmp(argv[2], "--session");
    char *args[135], **next = args;
    if (model) {
        REQUIRE(features || (argc > 3 && !strcmp(argv[3], "cpu-cpu-cpu")));
        *next++ = "/python/bin/python3.12";
        *next++ = "-IBS";
        *next++ = features ? "/ascend_worker.py" : "/recognize.py";
    } else if (!strcmp(argv[1], "ffmpeg")) *next++ = "/bin/ffmpeg";
    else if (!strcmp(argv[1], "ffprobe")) *next++ = "/bin/ffprobe";
    else return 125;
    for (int i = 2; i < argc; ++i) *next++ = argv[i];
    *next = NULL;
    limit(RLIMIT_CORE, 0); limit(RLIMIT_FSIZE, 256UL << 20); limit(RLIMIT_NOFILE, 512);
    limit(RLIMIT_NPROC, 64);
    if (!features) limit(RLIMIT_CPU, session ? 28800 : model ? 1200 : 120);
    limit(RLIMIT_AS, model ? 16UL << 30 : 1UL << 30);
    if (!features) alarm(session ? 7200 : model ? 300 : 65);
    /* ABI 1 suffices for executable provenance. DAC + chroot protect immutable
     * objects against truncation (which Landlock alone cannot do until ABI 3). */
    struct landlock_ruleset_attr policy = {.handled_access_fs = EXEC};
    int rules = syscall(SYS_landlock_create_ruleset, &policy, sizeof(policy), 0);
    REQUIRE(rules >= 0);
    allow(rules, args[0], EXEC, 0);
    if (model) allow(rules, LOADER, EXEC, 1); /* Static test interpreters have no loader. */
    REQUIRE(!syscall(SYS_landlock_restrict_self, rules, 0));
    close(rules);
    char *env[] = {"HOME=.", "TMPDIR=.", "LANG=C.UTF-8", "EAR_CHROOT_CPU=1", NULL};
    restrict_calls(0, !model);
    execve(args[0], args, env);
    return 125;
}
#else
static char *join(const char *root, const char *name) {
    char *s;
    REQUIRE(asprintf(&s, "%s/%s", root, name) > 0);
    return s;
}

int main(int argc, char **argv) {
    pid_t parent = getppid();
    /* In Compose the supervisor itself is PID 1 in the container. */
    REQUIRE(parent > 0 && !prctl(PR_SET_PDEATHSIG, SIGKILL) && getppid() == parent);
    REQUIRE(!prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0));
    REQUIRE(!close_range(3, ~0U, 0));
    umask(077);
    char root[PATH_MAX];
    ssize_t n = readlink("/proc/self/exe", root, sizeof(root));
    REQUIRE(n > 0 && n < PATH_MAX);
    root[n] = 0;
    char *leaf = strrchr(root, '/');
    REQUIRE(leaf); *leaf++ = 0;
    char *dir = strrchr(root, '/');
    REQUIRE(dir && !strcmp(dir, "/isolated")); *dir = 0;
    int model = !strcmp(leaf, "recognize");
    int session = model &&
        (argc == 3 || argc == 4 ||
         ((argc == 5 || argc == 6) && !strcmp(argv[3], "--ear-stage") &&
          !strcmp(argv[4], "speech"))) && !strcmp(argv[1], "--session");
    int cuda = model && argc >= 3 && !strcmp(argv[2], "cuda-cpu-cpu");
#if defined(__aarch64__)
    REQUIRE(!cuda); /* No NVIDIA exceptions in an ARM64 CPU release. */
#endif
    REQUIRE(model || !strcmp(leaf, "ffprobe") || !strcmp(leaf, "ffmpeg"));
    REQUIRE(argc > 1 && argc < 128);
    limit(RLIMIT_CORE, 0); limit(RLIMIT_FSIZE, 256UL << 20); limit(RLIMIT_NOFILE, 512);
    /* CPU time counts every thread. Keep the same 4:1 budget for a whole recording. */
    limit(RLIMIT_CPU, session ? 4 * 7200 : model ? 1200 : 120);
    limit(RLIMIT_AS, cuda ? 256UL << 30 : model ? 16UL << 30 : 1UL << 30);
    alarm(session ? 7200 : model ? 300 : 65);
    if (cuda) {
        private_net();
        REQUIRE(!prctl(PR_SET_PDEATHSIG, SIGKILL) && getppid() == parent);
    }
    REQUIRE(syscall(SYS_landlock_create_ruleset, NULL, 0, LANDLOCK_CREATE_RULESET_VERSION) >= 3);
    struct landlock_ruleset_attr a = {.handled_access_fs = (TRUNC << 1) - 1};
    int rules = syscall(SYS_landlock_create_ruleset, &a, sizeof(a), 0);
    REQUIRE(rules >= 0);
    char *args[140], **next = args;
    if (model) {
        struct stat st;
        REQUIRE(argc >= 3 && (session || !strcmp(argv[1], "--check") ||
                              !strcmp(argv[1], "--ear-placement")));
        REQUIRE(cuda || !strcmp(argv[2], "cpu-cpu-cpu"));
        REQUIRE(!stat(".", &st) && st.st_uid == geteuid() && (st.st_mode & 0777) == 0700);
        allow(rules, ".", READ|WRITE|TRUNC|LANDLOCK_ACCESS_FS_MAKE_REG|LANDLOCK_ACCESS_FS_MAKE_DIR|
              LANDLOCK_ACCESS_FS_REMOVE_FILE|LANDLOCK_ACCESS_FS_REMOVE_DIR|LANDLOCK_ACCESS_FS_REFER, 0);
        allow(rules, root, READ, 0);
        *next++ = join(root, "python/bin/python3.12");
        allow(rules, args[0], EXEC, 0);
        allow(rules, LOADER, READ|EXEC, 0);
        *next++ = "-IBS"; *next++ = join(root, "recognize.py");
        const char *libs[] = {MULTIARCH_LIB,
#if defined(__x86_64__)
            "/usr/lib64/ld-linux-x86-64.so.2",
#endif
            "/etc/ld.so.cache", "/proc/cpuinfo",
            "/proc/meminfo", "/proc/self/maps", "/proc/self/status", "/sys/devices/system/cpu",
            "/sys/devices/system/node", "/dev/urandom", "/dev/random", NULL};
        for (int i = 0; libs[i]; i++) allow(rules, libs[i], READ, 1);
        const char *sonames[] = {"libc.so.6", "libm.so.6", "libmvec.so.1", "libdl.so.2", "libpthread.so.0",
            "librt.so.1", "libutil.so.1", "libresolv.so.2", "libz.so.1", "libgcc_s.so.1",
            "libstdc++.so.6", "libgomp.so.1", NULL};
        for (int i = 0; sonames[i]; i++) allow(rules, join("/usr/lib", sonames[i]), READ, 1);
        allow(rules, "/dev/null", READ|WRITE, 0);
        if (cuda) {
            /* libcuda names new helper threads via /proc/self/task/<tid>/comm.
             * Grant only writes under this process's task subtree, never /proc at large. */
            allow(rules, "/proc/self/task", WRITE|TRUNC, 0);
            allow(rules, "/dev/nvidiactl", READ|WRITE, 0);
            allow(rules, "/dev/nvidia0", READ|WRITE, 0);
            allow(rules, "/dev/nvidia-uvm", READ|WRITE, 0);
            /* Discover the dynamically assigned UVM major without nvidia-modprobe. */
            allow(rules, "/proc/devices", READ, 0);
            allow(rules, "/proc/driver/nvidia", READ, 1);
            allow(rules, "/usr/lib/libcuda.so.1", READ, 1);
        }
    } else {
        *next++ = join(join(root, "bin"), leaf);
        allow(rules, args[0], READ|EXEC, 0);
    }
    for (int i = 1; i < argc; i++) *next++ = argv[i];
    *next = NULL;
    REQUIRE(!syscall(SYS_landlock_restrict_self, rules, 0)); close(rules);
    char *env[] = {"HOME=.", "TMPDIR=.", "HF_HUB_OFFLINE=1", "TRANSFORMERS_OFFLINE=1",
        "OMP_NUM_THREADS=2", "OPENBLAS_NUM_THREADS=2", "MKL_NUM_THREADS=2", "LANG=C.UTF-8", NULL};
    restrict_calls(cuda, !model);
    execve(args[0], args, env);
    return 125;
}
#endif
