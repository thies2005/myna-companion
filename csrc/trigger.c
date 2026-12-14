/* Fast (<2 ms) hotkey trigger client for myna-companiond with fallback to stock myna.toggle. */

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

static void fallback_toggle(void) {
    char *const argv_direct[] = {"/snap/bin/myna.toggle", NULL};
    execv("/snap/bin/myna.toggle", argv_direct);
    char *const argv_snap[] = {"/usr/bin/snap", "run", "myna.toggle", NULL};
    execv("/usr/bin/snap", argv_snap);
}

static int send_all(int fd, const char *buf, size_t len) {
    size_t sent_total = 0;
    while (sent_total < len) {
        ssize_t n = send(fd, buf + sent_total, len - sent_total, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (n == 0) {
            return -1;
        }
        sent_total += (size_t)n;
    }
    return 0;
}

static int reply_is_ok(const char *buf) {
    return strstr(buf, "\"ok\":true") != NULL || strstr(buf, "\"ok\": true") != NULL;
}

int main(int argc, char **argv) {
    const char *action = "trigger";
    int print_reply = 0;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--rewrite-selection") == 0) {
            action = "rewrite_selection";
            print_reply = 0;
        } else if (strcmp(argv[i], "--speak-selection") == 0) {
            action = "speak_selection";
            print_reply = 0;
        } else if (strcmp(argv[i], "--status") == 0) {
            action = "status";
            print_reply = 1;
        }
    }

    const char *runtime = getenv("XDG_RUNTIME_DIR");
    char fallback_runtime[64];
    if (!runtime || runtime[0] != '/') {
        snprintf(fallback_runtime, sizeof(fallback_runtime), "/run/user/%u", (unsigned)getuid());
        runtime = fallback_runtime;
    }

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    int n = snprintf(addr.sun_path, sizeof(addr.sun_path), "%s/myna-companion/control.sock", runtime);
    if (n <= 0 || (size_t)n >= sizeof(addr.sun_path)) {
        if (strcmp(action, "trigger") == 0) {
            fallback_toggle();
        }
        return 1;
    }

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        if (strcmp(action, "trigger") == 0) {
            fallback_toggle();
        }
        return 1;
    }

    struct timeval tv;
    tv.tv_sec = print_reply ? 3 : 1;
    tv.tv_usec = print_reply ? 0 : 500000;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        int saved_errno = errno;
        close(fd);
        if (strcmp(action, "trigger") == 0) {
            fallback_toggle();
        }
        fprintf(stderr, "myna-companiond not reachable (%s)\n", strerror(saved_errno));
        return 1;
    }

    char payload[128];
    int plen = snprintf(payload, sizeof(payload), "{\"action\":\"%s\"}\n", action);
    if (plen <= 0 || (size_t)plen >= sizeof(payload) || send_all(fd, payload, (size_t)plen) != 0) {
        close(fd);
        if (strcmp(action, "trigger") == 0) {
            fallback_toggle();
        }
        return 1;
    }

    char buf[4096];
    ssize_t total = 0;
    while (total < (ssize_t)sizeof(buf) - 1) {
        ssize_t r = recv(fd, buf + total, sizeof(buf) - 1 - (size_t)total, 0);
        if (r < 0) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        if (r == 0) {
            break;
        }
        total += r;
        if (memchr(buf, '\n', (size_t)total) != NULL) {
            break;
        }
    }
    buf[total] = '\0';
    close(fd);

    if (total <= 0) {
        if (strcmp(action, "trigger") == 0) {
            fallback_toggle();
        }
        return 1;
    }

    if (print_reply) {
        fputs(buf, stdout);
    }
    return reply_is_ok(buf) ? 0 : 1;
}
