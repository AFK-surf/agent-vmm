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

/* A read EOF can be a write half-close. XNU needs an interest mask to report HUP. */
int vmm_socket_disconnected(int fd) {
    struct pollfd socket = {.fd = fd, .events = POLLOUT};
    return poll(&socket, 1, 0) > 0 &&
           (socket.revents & (POLLERR | POLLHUP | POLLNVAL)) != 0;
}
