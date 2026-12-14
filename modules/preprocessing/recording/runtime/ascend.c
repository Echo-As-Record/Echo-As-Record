/* Static entry for the trusted Ascend lane only. No model, driver or dynamic
 * loader is run as root. stdin = private control, stdout = CPU channel. */
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/landlock.h>
#include <linux/seccomp.h>
#include <sched.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#if !defined(__AARCH64EL__) || !defined(__LP64__)
#error "Ascend requires little-endian ARM64"
#endif
#define REQUIRE(x) do { if (!(x)) _exit(125); } while (0)
#define PREFIX "/usr/local/python3.12.13"
#define SITE PREFIX "/lib/python3.12/site-packages"
#define PYTHON PREFIX "/bin/python3.12"
#define EXEC LANDLOCK_ACCESS_FS_EXECUTE
#define READ (LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_READ_DIR)
#define WRITE LANDLOCK_ACCESS_FS_WRITE_FILE
#define TEMP (READ | WRITE | LANDLOCK_ACCESS_FS_MAKE_DIR | LANDLOCK_ACCESS_FS_MAKE_REG | \
              LANDLOCK_ACCESS_FS_MAKE_SYM | LANDLOCK_ACCESS_FS_REMOVE_DIR | LANDLOCK_ACCESS_FS_REMOVE_FILE)
static void allow(int rules, const char *path, uint64_t access, int optional) {
    int fd = open(path, O_PATH | O_CLOEXEC);
    if (fd < 0 && optional && errno == ENOENT) return;
    struct stat st;
    REQUIRE(fd >= 0 && !fstat(fd, &st));
    if (!S_ISDIR(st.st_mode)) access &= ~LANDLOCK_ACCESS_FS_READ_DIR;
    struct landlock_path_beneath_attr rule = {.parent_fd = fd, .allowed_access = access};
    REQUIRE(!syscall(SYS_landlock_add_rule, rules, LANDLOCK_RULE_PATH_BENEATH, &rule, 0));
    close(fd);
}

/* Guard the entry points before exec. The administrator must additionally
 * vouch for the entire host image, including transitive DSOs and Python code. */
static void trusted_host(void) {
    const char *roots[] = {"/usr", "/usr/local", PREFIX, PREFIX "/bin", PREFIX "/lib",
        PREFIX "/lib/python3.12", SITE, SITE "/torch", SITE "/torch_npu", "/usr/local/Ascend",
        "/usr/local/Ascend/cann-9.0.0", "/usr/local/Ascend/driver", "/usr/local/dcmi", NULL};
    struct stat st;
    for (int i = 0; roots[i]; i++) {
        REQUIRE(!lstat(roots[i], &st) && S_ISDIR(st.st_mode) && !st.st_uid && !(st.st_mode & 0022));
    }
    REQUIRE(!lstat(PYTHON, &st) && S_ISREG(st.st_mode) && !st.st_uid && !(st.st_mode & 06022));
}

static void files(const char *jail) {
    struct landlock_ruleset_attr policy = {.handled_access_fs = (1ULL << 13) - 1};
    int rules = syscall(SYS_landlock_create_ruleset, &policy, sizeof(policy), 0);
    REQUIRE(rules >= 0);
    allow(rules, PYTHON, EXEC | READ, 0);
    allow(rules, "/lib/ld-linux-aarch64.so.1", EXEC | READ, 0);
    allow(rules, "/usr", READ, 0);
    allow(rules, "/lib", READ, 0);
    allow(rules, jail, READ, 0);
    allow(rules, ".", TEMP, 0);
    allow(rules, "/sys", READ, 0);
    /* Driver discovery requires procfs (not just cpuinfo and /proc/self).
     * This is a trusted, dedicated UID, never an account or decoder process. */
    allow(rules, "/proc", READ, 0);
    const char *readable[] = {"/etc/ld.so.cache", "/etc/localtime", "/etc/os-release",
        "/etc/ascend_install.info", "/etc/Ascend", "/dev/random", "/dev/urandom", NULL};
    for (int i = 0; readable[i]; i++) allow(rules, readable[i], READ, 1);

    allow(rules, "/dev", LANDLOCK_ACCESS_FS_READ_DIR, 0);
    allow(rules, "/dev/null", READ | WRITE, 0);
    allow(rules, "/dev/zero", READ | WRITE, 0);

    /* Device names come from the container, never the request. Leave CPU
     * ambient usable without a card; a missing or ambiguous card fails ASR. */
    DIR *devices = opendir("/dev");
    REQUIRE(devices);
    char card[64] = {0};
    int count = 0;
    struct dirent *entry;
    while ((entry = readdir(devices))) {
        const char *name = entry->d_name;
        if (strncmp(name, "davinci", 7) || !name[7] || strspn(name + 7, "0123456789") != strlen(name + 7)) continue;
        REQUIRE(strlen(name) < 32);
        snprintf(card, sizeof(card), "/dev/%.31s", name);
        count++;
    }
    closedir(devices);
    if (count == 1) {
        const char *nodes[] = {card, "/dev/davinci_manager", "/dev/devmm_svm", "/dev/hisi_hdc", NULL};
        for (int i = 0; nodes[i]; i++) {
            struct stat st;
            if (!lstat(nodes[i], &st) && S_ISCHR(st.st_mode)) allow(rules, nodes[i], READ | WRITE, 0);
        }
    }
    REQUIRE(!syscall(SYS_landlock_restrict_self, rules, 0));
    close(rules);
}

#define LOAD(field) BPF_STMT(BPF_LD|BPF_W|BPF_ABS, offsetof(struct seccomp_data, field))
#define DENY BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO|EPERM)
#define BLOCK(call) BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_##call, 0, 1), DENY
static void calls(void) {
    struct sock_filter code[] = {
        LOAD(arch), BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, AUDIT_ARCH_AARCH64, 1, 0),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_KILL_PROCESS), LOAD(nr),
        BLOCK(io_uring_setup), BLOCK(ptrace), BLOCK(process_vm_readv), BLOCK(process_vm_writev),
        BLOCK(pidfd_getfd), BLOCK(unshare), BLOCK(setns), BLOCK(truncate), BLOCK(bpf),
        BLOCK(connect), BLOCK(bind), BLOCK(listen), BLOCK(accept), BLOCK(accept4),
        BLOCK(socket), BLOCK(socketpair), BLOCK(execveat), BLOCK(openat2),
        /* ABI 1 has no TRUNCATE right; reject O_RDONLY | O_TRUNC explicitly. */
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_openat, 0, 4), LOAD(args[2]),
        BPF_STMT(BPF_ALU|BPF_AND|BPF_K, O_ACCMODE | O_TRUNC),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, O_TRUNC, 0, 1), DENY, LOAD(nr),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_clone3, 0, 1),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO|ENOSYS),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_clone, 0, 3), LOAD(args[0]),
        BPF_JUMP(BPF_JMP|BPF_JSET|BPF_K, CLONE_THREAD, 1, 0), DENY,
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ALLOW)
    };
    struct sock_fprog prog = {.len = sizeof(code) / sizeof(*code), .filter = code};
    REQUIRE(!prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog));
}

int main(void) {
    REQUIRE(getuid() && getuid() == geteuid() && getuid() == getgid() && getgid() == getegid());
    REQUIRE(!getgroups(0, NULL) && prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0) == 1);
    REQUIRE(!close_range(3, ~0U, 0));
    char jail[PATH_MAX], script[PATH_MAX];
    ssize_t n = readlink("/proc/self/exe", jail, sizeof(jail));
    REQUIRE(n > 0 && (size_t)n < sizeof(jail));
    jail[n] = 0;
    char *leaf = strrchr(jail, '/');
    REQUIRE(leaf);
    *leaf = 0;
    int length = snprintf(script, sizeof(script), "%s/ascend_worker.py", jail);
    REQUIRE(length > 0 && (size_t)length < sizeof(script));
    trusted_host();
    files(jail);
    calls();
    execl(PYTHON, PYTHON, "-IBS", script, "--npu", NULL);
    return 125;
}
