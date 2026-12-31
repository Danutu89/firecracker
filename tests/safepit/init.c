// SPDX-License-Identifier: Apache-2.0
//
// The guest of smoke.py: the only program of its initramfs. It answers commands, one per line, on
// vsock port 5000. Every connection has a counter of its own, so that the host can tell a
// connection that went on from a new one.

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>
#include <linux/fs.h>
#include <linux/vm_sockets.h>

#define MAX_CONNECTIONS 4096
#define PORT 5000
// The kernel refuses a connection when this many wait to be accepted, and the host may well be
// faster than the loop below.
#ifndef BACKLOG
#define BACKLOG MAX_CONNECTIONS
#endif

static struct pollfd fds[MAX_CONNECTIONS + 1];
static unsigned int pings[MAX_CONNECTIONS + 1];
static int num_fds = 1;

static void print_file(char *reply, size_t size, const char *path) {
    int fd = open(path, O_RDONLY);
    ssize_t len = fd < 0 ? -1 : read(fd, reply, size - 1);
    if (len < 0)
        snprintf(reply, size, "error %d", errno);
    else
        reply[strcspn((reply[len] = 0, reply), "\n")] = 0;
    if (fd >= 0)
        close(fd);
}

// Past the page cache of the guest, so that every command is a request to the drive.
static void block(char *reply, size_t size, const char *command, const char *drive,
                  unsigned long long offset, unsigned long long len, int byte) {
    char path[64];
    unsigned char *data = NULL;
    unsigned long long range[2] = {offset, len};
    long done = -1;

    snprintf(path, sizeof(path), "/dev/%s", drive);
    int is_read = !strcmp(command, "read");
    int fd = open(path, (is_read ? O_RDONLY : O_RDWR) | O_DIRECT);
    if (fd < 0 || posix_memalign((void **)&data, 4096, len)) {
        snprintf(reply, size, "error %d", errno);
        goto out;
    }
    if (is_read) {
        done = pread(fd, data, len, offset);
        if (done > 0) {
            for (long i = 1; i < done; i++) {
                if (data[i] != data[0]) {
                    snprintf(reply, size, "mixed");
                    goto out;
                }
            }
            snprintf(reply, size, "%ld bytes of %d", done, data[0]);
            goto out;
        }
    } else if (!strcmp(command, "fill")) {
        memset(data, byte, len);
        done = pwrite(fd, data, len, offset);
        if (done > 0 && fsync(fd))
            done = -1;
    } else if (!strcmp(command, "discard")) {
        done = ioctl(fd, BLKDISCARD, range);
    } else if (!strcmp(command, "zero")) {
        done = ioctl(fd, BLKZEROOUT, range);
    }
    if (done < 0)
        snprintf(reply, size, "error %d", errno);
    else
        snprintf(reply, size, "%ld", done);
out:
    free(data);
    if (fd >= 0)
        close(fd);
}

static void answer(int connection, char *line) {
    char reply[256] = "unknown", command[16] = "", name[96] = "", path[128];
    unsigned long long offset = 0, len = 0;
    int byte = 0;

    sscanf(line, "%15s %95s %llu %llu %d", command, name, &offset, &len, &byte);
    if (!strcmp(command, "ping")) {
        snprintf(reply, sizeof(reply), "%u", ++pings[connection]);
    } else if (!strcmp(command, "connections")) {
        snprintf(reply, sizeof(reply), "%d", num_fds - 1);
    } else if (!strcmp(command, "sys")) {
        snprintf(path, sizeof(path), "/sys/%s", name);
        print_file(reply, sizeof(reply), path);
    } else if (!strcmp(command, "random")) {
        unsigned char bytes[8];
        int fd = open("/dev/hwrng", O_RDONLY);
        if (fd < 0 || read(fd, bytes, sizeof(bytes)) != sizeof(bytes)) {
            snprintf(reply, sizeof(reply), "error %d", errno);
        } else {
            for (int i = 0; i < 8; i++)
                sprintf(reply + 2 * i, "%02x", bytes[i]);
        }
        if (fd >= 0)
            close(fd);
    } else if (*name) {
        block(reply, sizeof(reply), command, name, offset, len, byte);
    }
    strcat(reply, "\n");
    if (write(fds[connection].fd, reply, strlen(reply)) < 0)
        perror("write");
}

int main(void) {
    struct rlimit files = {MAX_CONNECTIONS + 64, MAX_CONNECTIONS + 64};
    struct sockaddr_vm address = {
        .svm_family = AF_VSOCK, .svm_cid = VMADDR_CID_ANY, .svm_port = PORT};

    mkdir("/dev", 0755);
    mkdir("/sys", 0755);
    if (mount("devtmpfs", "/dev", "devtmpfs", 0, NULL) || mount("sysfs", "/sys", "sysfs", 0, NULL))
        perror("mount");
    setrlimit(RLIMIT_NOFILE, &files);

    fds[0].fd = socket(AF_VSOCK, SOCK_STREAM, 0);
    fds[0].events = POLLIN;
    if (bind(fds[0].fd, (struct sockaddr *)&address, sizeof(address)) || listen(fds[0].fd, BACKLOG))
        perror("vsock");

    for (;;) {
        if (poll(fds, num_fds, -1) < 0)
            continue;
        for (int i = num_fds - 1; i > 0; i--) {
            char line[256];
            if (!fds[i].revents)
                continue;
            ssize_t len = read(fds[i].fd, line, sizeof(line) - 1);
            if (len > 0) {
                line[len] = 0;
                answer(i, line);
                continue;
            }
            close(fds[i].fd);
            num_fds--;
            fds[i] = fds[num_fds];
            pings[i] = pings[num_fds];
        }
        if (fds[0].revents & POLLIN && num_fds <= MAX_CONNECTIONS) {
            int fd = accept(fds[0].fd, NULL, NULL);
            if (fd >= 0) {
                fds[num_fds] = (struct pollfd){.fd = fd, .events = POLLIN};
                pings[num_fds++] = 0;
            }
        }
    }
}
