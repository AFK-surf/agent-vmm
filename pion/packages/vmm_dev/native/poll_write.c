#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#ifdef __APPLE__
#include <libproc.h>
#endif

static int fcntl_retry(int fd, int cmd, int arg) {
    for (;;) {
        int rc = fcntl(fd, cmd, arg);
        if (rc >= 0 || errno != EINTR) return rc;
    }
}

/* Enforce 0700 private directory permissions required by agent-vmm-carrier. */
int vmm_dev_chmod_private(const char *path) {
    if (!path || !*path) return -1;
    return chmod(path, 0700);
}

/* Send SIGTERM to a single verified positive PID (> 1) ONLY if it is an
 * `agent-vmm-carrier` process (prevents signalling an unrelated reused PID).
 */
int vmm_dev_sigterm_pid(int pid) {
    if (pid <= 1) return -1;
#ifdef __APPLE__
    char pathbuf[PROC_PIDPATHINFO_MAXSIZE];
    int n = proc_pidpath(pid, pathbuf, sizeof(pathbuf));
    if (n <= 0) return -1;
    const char *suffix = "/agent-vmm-carrier";
    size_t slen = strlen(suffix);
    if ((size_t)n < slen || strcmp(pathbuf + (size_t)n - slen, suffix) != 0) {
        return -1;
    }
#endif
    return kill((pid_t)pid, SIGTERM);
}

/* Polls fd for POLLOUT up to timeout_ms, then performs a single non-blocking
 * write of at most min(len, 4096) bytes.
 * Returns >0 (bytes written), 0 (timeout / EAGAIN / EINTR), or -1 (error / HUP).
 */
int vmm_dev_poll_write_once(int fd, const void *buf, int len, int timeout_ms) {
    if (len <= 0) return 0;
    struct pollfd pfd = {.fd = fd, .events = POLLOUT};
    int rc = poll(&pfd, 1, timeout_ms);
    if (rc < 0) return errno == EINTR ? 0 : -1;
    if (rc == 0) return 0;
    if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) return -1;
    if (!(pfd.revents & POLLOUT)) return 0;

    int flags = fcntl_retry(fd, F_GETFL, 0);
    if (flags < 0) return -1;
    int restore = 0;
    if (!(flags & O_NONBLOCK)) {
        if (fcntl_retry(fd, F_SETFL, flags | O_NONBLOCK) < 0) return -1;
        restore = 1;
    }
    int chunk = len > 4096 ? 4096 : len;
    ssize_t wrote = write(fd, buf, (size_t)chunk);
    int saved_errno = errno;
    if (restore) {
        if (fcntl_retry(fd, F_SETFL, flags) < 0) return -1;
    }
    if (wrote > 0) return (int)wrote;
    if (wrote == 0) return 0;
    if (saved_errno == EAGAIN || saved_errno == EWOULDBLOCK || saved_errno == EINTR) return 0;
    return -1;
}
