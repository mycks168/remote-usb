/* USB/IP がカーネルへ渡す接続に、端末消失を検出する設定を付ける。 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <unistd.h>

/* 設定に失敗した接続は渡さず、監視による再接続に任せる。 */
static int configure(int fd)
{
    if (fd < 0)
        return fd;
    const int enabled = 1, idle = 15, interval = 5, probes = 3, timeout = 30000;
    if (setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &enabled, sizeof(enabled)) ||
        setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle)) ||
        setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &interval, sizeof(interval)) ||
        setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &probes, sizeof(probes)) ||
        setsockopt(fd, IPPROTO_TCP, TCP_USER_TIMEOUT, &timeout, sizeof(timeout))) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    return fd;
}

/* usbipd の通常の accept にだけ設定を追加する。 */
int accept(int fd, struct sockaddr *address, socklen_t *length)
{
    int (*original)(int, struct sockaddr *, socklen_t *) = dlsym(RTLD_NEXT, "accept");
    return configure(original(fd, address, length));
}

/* accept4 を使用するビルドでも同じ設定を保証する。 */
int accept4(int fd, struct sockaddr *address, socklen_t *length, int flags)
{
    int (*original)(int, struct sockaddr *, socklen_t *, int) = dlsym(RTLD_NEXT, "accept4");
    return configure(original(fd, address, length, flags));
}
