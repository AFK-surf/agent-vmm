#include <poll.h>
#include <sys/socket.h>

int vmm_socket_shutdown(int fd) {
    return shutdown(fd, SHUT_RDWR);
}

int vmm_socket_end_input(int fd) {
    return shutdown(fd, SHUT_RD);
}

int vmm_socket_end_output(int fd) {
    return shutdown(fd, SHUT_WR);
}

/* A read EOF can be a write half-close. HUP and ERR report loss of the connection. */
int vmm_socket_disconnected(int fd, int timeout_ms) {
    struct pollfd socket = {.fd = fd, .events = 0};
    return poll(&socket, 1, timeout_ms) > 0 &&
           (socket.revents & (POLLERR | POLLHUP | POLLNVAL)) != 0;
}
