/*
 * vphone-usbsock: serve vphone-cli 3.x's USB sockets from QEMU's vresearch-vusb chardev.
 *
 * SPDX-License-Identifier: MIT
 *
 *   vphone-usbsock --vusb <run>/vusb.sock --usb <vm>/vphone-usb.sock \
 *                  --usbmuxd <vm>/vphone-usbmuxd.sock [--ecid 0x...] [-v]
 *
 * vphone-cli's vphone-hv emulates the guest's USB device controller and serves two Unix sockets
 * from it: 'VPUS' RPC (DFU / recovery, libirecovery with VPHONE_USB_SOCKET) and a user-space
 * usbmuxd (restore OS / SSH ramdisk, libusbmuxd with USBMUXD_SOCKET_ADDRESS=UNIX:<path>).
 * vphone-cli's Restore commands use them on their own when <vm>/vphone-usb.sock and
 * <vm>/vphone-usbmuxd.sock are live.
 *
 * This program links vphone-hv's host half unchanged (VPhoneHypervisor/vphone_hv_usb.c,
 * _xfer.c, _rpc.c, _mux.c, _mux_plist.c, vphone_hv_unix.c) and replaces its guest-memory
 * transport (vphone_hv_usb_transport.c) with QEMU's chardev, which carries the same messages:
 *
 *   to the guest:   { u32 len; u8 ep; u8 type; u8 payload[len] }  (len = bytes that follow)
 *   from the guest: { u32 len (LE) } { u8 code; u8 ep; u8 data[len - 2] }
 *
 * The differences from Virtualization.framework's queues, which this file absorbs:
 *  - an IN transfer request carries no payload, so its len is 0 (vphone-hv puts the requested
 *    byte count there; QEMU's framing would wait for that many bytes);
 *  - code 3 is the restore OS's NAK (an IN endpoint with no data yet, or a bus reset still in
 *    progress): the request is sent again 1 ms later, as tools/vusb-usbip.py does, rather than
 *    failing it as vphone-hv's ABORT;
 *  - code 6 is QEMU's "driver reset": a boot stage (re)initialised the controller, so the device
 *    the previous stage presented is unplugged and the next request enumerates the new one;
 *  - an IN transfer can return more than was asked; the surplus completes the next IN on that
 *    endpoint instead of being dropped.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "vphone_hv_usb_internal.h"

#include <errno.h>
#include <getopt.h>
#include <inttypes.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define VUSB_MSG_MAX      0x10000U            /* QEMU's whole message: 6-byte header + payload */
#define VUSB_PAYLOAD_MAX  (VUSB_MSG_MAX - 6U)
#define VUSB_CODE_NAK          3
#define VUSB_CODE_DRIVER_RESET 6

static int g_fd = -1;
static int g_verbose;
static pthread_mutex_t g_wr_lock = PTHREAD_MUTEX_INITIALIZER;
static volatile sig_atomic_t g_quit;

/* Guarded by usb->lock. */
static uint8_t *g_last_msg[USB_MAX_EP_SLOTS];     /* the request a NAK makes us resend */
static uint32_t g_last_len[USB_MAX_EP_SLOTS];
static uint8_t *g_surplus[USB_MAX_EP_SLOTS];      /* IN data beyond the last request's length */
static uint32_t g_surplus_len[USB_MAX_EP_SLOTS];
static uint32_t g_retry_mask;
static bool g_retry_reset;
static uint64_t g_naks, g_driver_resets;

static void logv(const char *fmt, ...) {
    if (!g_verbose) return;
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    fprintf(stderr, "[%ld.%03ld] ", (long)ts.tv_sec, ts.tv_nsec / 1000000L);
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
}

static bool vusb_send(const uint8_t *msg, uint32_t len) {
    pthread_mutex_lock(&g_wr_lock);
    bool ok = g_fd >= 0 && vphone_usb_int_fd_write_exact(g_fd, msg, len, 10000);
    pthread_mutex_unlock(&g_wr_lock);
    if (!ok) fprintf(stderr, "vphone-usbsock: write to the vusb chardev failed\n");
    return ok;
}

static void clear_tables_locked(void) {
    for (uint32_t i = 0; i < USB_MAX_EP_SLOTS; i++) {
        free(g_last_msg[i]);
        g_last_msg[i] = NULL;
        g_last_len[i] = 0;
        free(g_surplus[i]);
        g_surplus[i] = NULL;
        g_surplus_len[i] = 0;
    }
    g_retry_mask = 0;
    g_retry_reset = false;
}

static void complete_slot_locked(usb_ep_slot_t *slot, int32_t status, const uint8_t *data,
                                 uint32_t len) {
    if (data && slot->rx_buf && len > 0) {
        uint32_t n = len < slot->rx_cap ? len : slot->rx_cap;
        memcpy(slot->rx_buf, data, n);
        slot->rx_len = n;
    } else {
        slot->rx_len = (status == VPHONE_USB_STATUS_OK) ? len : 0;
    }
    slot->status = status;
    slot->completed = true;
    pthread_cond_broadcast(&slot->done_cv);
}

static bool slot_waiting_locked(const usb_ep_slot_t *slot) {
    return !slot->pause_pending && slot->in_flight && !slot->completed &&
           slot->active_gen == slot->generation;
}

/*
 * vphone-hv's VQ 0 delivery: send every queued host -> guest event down the chardev.
 * Called without usb->lock (xfer.c drops it before calling).
 */
void vphone_usb_int_drain_vq0(vphone_usb_t *usb) {
    pthread_mutex_lock(&usb->vq0_drain_lock);
    for (;;) {
        pthread_mutex_lock(&usb->lock);
        usb_pending_evt_t *ev = usb->evt_head;
        if (usb->disabled || !ev) {
            pthread_mutex_unlock(&usb->lock);
            break;
        }
        usb->evt_head = ev->next;
        if (!usb->evt_head) usb->evt_tail = NULL;

        uint8_t ep = ev->hdr.endpoint;
        uint32_t si = vphone_usb_int_ep_to_slot(ep);
        usb_ep_slot_t *slot = &usb->eps[si];
        bool xfer = ev->hdr.type == VPHONE_USB_EVT_TRANSFER;
        bool bulk_in = xfer && (ep & 0x80U) && (ep & 0x0fU);
        uint32_t plen = (ev->has_setup ? 8U : 0U) + ev->payload_len;
        uint8_t *msg = NULL;

        if (bulk_in && g_surplus_len[si] > 0 && slot_waiting_locked(slot)) {
            uint32_t n = g_surplus_len[si] < slot->rx_cap ? g_surplus_len[si] : slot->rx_cap;
            complete_slot_locked(slot, VPHONE_USB_STATUS_OK, g_surplus[si], n);
            memmove(g_surplus[si], g_surplus[si] + n, g_surplus_len[si] - n);
            g_surplus_len[si] -= n;
        } else if (plen > VUSB_PAYLOAD_MAX) {
            fprintf(stderr, "vphone-usbsock: %u-byte transfer on ep 0x%02x exceeds the chardev's "
                    "%u-byte message\n", plen, ep, VUSB_PAYLOAD_MAX);
            if (xfer && slot_waiting_locked(slot)) {
                complete_slot_locked(slot, VPHONE_USB_STATUS_IO_ERROR, NULL, 0);
            }
        } else {
            msg = malloc(6U + plen);
            if (msg) {
                msg[0] = (uint8_t)plen;
                msg[1] = (uint8_t)(plen >> 8);
                msg[2] = (uint8_t)(plen >> 16);
                msg[3] = (uint8_t)(plen >> 24);
                msg[4] = ep;
                msg[5] = ev->hdr.type;
                uint32_t off = 6;
                if (ev->has_setup) {
                    memcpy(msg + off, ev->setup, 8);
                    off += 8;
                }
                if (ev->payload_len) memcpy(msg + off, ev->payload, ev->payload_len);
                if (xfer) {
                    free(g_last_msg[si]);
                    g_last_msg[si] = malloc(6U + plen);
                    g_last_len[si] = g_last_msg[si] ? 6U + plen : 0U;
                    if (g_last_msg[si]) memcpy(g_last_msg[si], msg, 6U + plen);
                    g_retry_mask &= ~(1U << si);
                }
            } else if (xfer && slot_waiting_locked(slot)) {
                complete_slot_locked(slot, VPHONE_USB_STATUS_IO_ERROR, NULL, 0);
            }
        }
        pthread_mutex_unlock(&usb->lock);

        if (msg) {
            logv("-> ep 0x%02x type %u len %u\n", ep, ev->hdr.type, plen);
            atomic_fetch_add_explicit(&usb->stat_vq0, 1ULL, memory_order_relaxed);
            (void)vusb_send(msg, 6U + plen);
            free(msg);
        }
        free(ev->payload);
        free(ev);
    }
    pthread_mutex_unlock(&usb->vq0_drain_lock);
}

/* A guest -> host message (vphone-hv's VQ 1 command), QEMU's codes included. */
static void handle_guest_msg(vphone_usb_t *usb, const uint8_t *buf, uint32_t len) {
    uint8_t code = buf[0];
    uint8_t ep = buf[1];
    const uint8_t *data = buf + 2;
    uint32_t data_len = len - 2U;
    uint32_t si = vphone_usb_int_ep_to_slot(ep);

    atomic_fetch_add_explicit(&usb->stat_vq1, 1ULL, memory_order_relaxed);
    if (code != VUSB_CODE_NAK) logv("<- code %u ep 0x%02x len %u\n", code, ep, data_len);

    pthread_mutex_lock(&usb->lock);
    usb_ep_slot_t *slot = &usb->eps[si];
    switch (code) {
    case VPHONE_USB_CMD_RESPONSE:
        if (slot_waiting_locked(slot)) {
            bool in = (ep & 0x80U) && (ep & 0x0fU);
            if (in && slot->rx_buf && data_len > slot->rx_cap) {
                uint32_t extra = data_len - slot->rx_cap;
                uint8_t *p = realloc(g_surplus[si], g_surplus_len[si] + extra);
                if (p) {
                    memcpy(p + g_surplus_len[si], data + slot->rx_cap, extra);
                    g_surplus[si] = p;
                    g_surplus_len[si] += extra;
                }
            }
            g_retry_mask &= ~(1U << si);
            complete_slot_locked(slot, VPHONE_USB_STATUS_OK, slot->rx_buf ? data : NULL, data_len);
        }
        break;
    case VPHONE_USB_CMD_STALL:
        if (slot_waiting_locked(slot)) {
            g_retry_mask &= ~(1U << si);
            complete_slot_locked(slot, VPHONE_USB_STATUS_PIPE_STALL, NULL, 0);
        }
        break;
    case VUSB_CODE_NAK:
        g_naks++;
        if (ep == 0 && usb->reset_in_flight && !usb->reset_completed) {
            g_retry_reset = true;
        } else if (slot_waiting_locked(slot) && g_last_msg[si]) {
            g_retry_mask |= 1U << si;
        }
        break;
    case VPHONE_USB_CMD_RESET_COMPLETE:
        g_retry_reset = false;
        if (usb->reset_in_flight && !usb->reset_completed) {
            usb->reset_completed = true;
            pthread_cond_broadcast(&usb->reset_cv);
        }
        break;
    case VPHONE_USB_CMD_PAUSE_COMPLETE:
        g_retry_mask &= ~(1U << si);
        slot->paused = true;
        slot->pause_pending = false;
        if (slot->in_flight && !slot->completed && slot->active_gen == slot->generation) {
            slot->rx_len = 0;
            slot->status = VPHONE_USB_STATUS_TIMEOUT;
            slot->completed = true;
        }
        pthread_cond_broadcast(&slot->done_cv);
        break;
    case VUSB_CODE_DRIVER_RESET:
        g_driver_resets++;
        fprintf(stderr, "vphone-usbsock: guest (re)initialised its USB controller: device "
                "unplugged (%" PRIu64 ")\n", g_driver_resets);
        vphone_usb_int_disconnect_locked(usb);
        clear_tables_locked();
        usb->guest_present = true;
        pthread_cond_broadcast(&usb->mux_rx_cv);
        break;
    default:
        break;
    }
    pthread_mutex_unlock(&usb->lock);
}

/* Resend what the guest NAKed. */
static void do_retries(vphone_usb_t *usb) {
    static const uint8_t reset_msg[6] = { 0, 0, 0, 0, 0, VPHONE_USB_EVT_RESET };
    for (;;) {
        uint8_t *msg = NULL;
        uint32_t len = 0;
        bool reset = false;
        pthread_mutex_lock(&usb->lock);
        if (g_retry_reset) {
            g_retry_reset = false;
            reset = usb->reset_in_flight && !usb->reset_completed;
        } else if (g_retry_mask) {
            uint32_t si = (uint32_t)__builtin_ctz(g_retry_mask);
            g_retry_mask &= ~(1U << si);
            if (slot_waiting_locked(&usb->eps[si]) && g_last_msg[si]) {
                msg = malloc(g_last_len[si]);
                if (msg) {
                    memcpy(msg, g_last_msg[si], g_last_len[si]);
                    len = g_last_len[si];
                }
            }
        } else {
            pthread_mutex_unlock(&usb->lock);
            return;
        }
        pthread_mutex_unlock(&usb->lock);
        if (reset) (void)vusb_send(reset_msg, sizeof(reset_msg));
        if (msg) {
            (void)vusb_send(msg, len);
            free(msg);
        }
    }
}

static bool retry_pending(vphone_usb_t *usb) {
    pthread_mutex_lock(&usb->lock);
    bool r = g_retry_mask != 0 || g_retry_reset;
    pthread_mutex_unlock(&usb->lock);
    return r;
}

static int connect_vusb(const char *path, int wait_s) {
    for (int i = 0; i <= wait_s * 10; i++) {
        int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd < 0) return -1;
        struct sockaddr_un sa = { .sun_family = AF_UNIX };
        if (strlen(path) >= sizeof(sa.sun_path)) {
            fprintf(stderr, "vphone-usbsock: socket path too long: %s\n", path);
            close(fd);
            return -1;
        }
        strcpy(sa.sun_path, path);
        if (connect(fd, (struct sockaddr *)&sa, sizeof(sa)) == 0) return fd;
        close(fd);
        if (g_quit) return -1;
        usleep(100000);
    }
    return -1;
}

static void on_signal(int sig) {
    (void)sig;
    g_quit = 1;
}

static void usage(void) {
    fprintf(stderr,
            "usage: vphone-usbsock --vusb <vusb.sock> [--usb <vphone-usb.sock>]\n"
            "                      [--usbmuxd <vphone-usbmuxd.sock>] [--ecid <hex>] [-v]\n");
    exit(2);
}

int main(int argc, char **argv) {
    const char *vusb_path = NULL, *usb_path = NULL, *mux_path = NULL;
    uint64_t ecid = 0;
    static const struct option opts[] = {
        { "vusb", required_argument, NULL, 'c' },
        { "usb", required_argument, NULL, 'u' },
        { "usbmuxd", required_argument, NULL, 'm' },
        { "ecid", required_argument, NULL, 'e' },
        { "verbose", no_argument, NULL, 'v' },
        { NULL, 0, NULL, 0 },
    };
    int c;
    while ((c = getopt_long(argc, argv, "v", opts, NULL)) != -1) {
        switch (c) {
        case 'c': vusb_path = optarg; break;
        case 'u': usb_path = optarg; break;
        case 'm': mux_path = optarg; break;
        case 'e': ecid = strtoull(optarg, NULL, 16); break;
        case 'v': g_verbose = 1; break;
        default: usage();
        }
    }
    if (!vusb_path || (!usb_path && !mux_path) || optind != argc) usage();
    setvbuf(stderr, NULL, _IOLBF, 0);

    struct sigaction sa = { .sa_handler = on_signal };
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);

    g_fd = connect_vusb(vusb_path, 60);
    if (g_fd < 0) {
        fprintf(stderr, "vphone-usbsock: cannot connect to %s\n", vusb_path);
        return 1;
    }
    vphone_usb_t *usb = vphone_usb_create(usb_path, mux_path, ecid, NULL, NULL);
    if (!usb) {
        fprintf(stderr, "vphone-usbsock: cannot listen on %s / %s: %s\n",
                usb_path ? usb_path : "-", mux_path ? mux_path : "-", strerror(errno));
        return 1;
    }
    /*
     * The guest may have set its controller up before we connected (QEMU drops the driver
     * reset message while no client is attached): assume a device is there; a request with no
     * driver to answer it just times out. The transport is "PCI" so that vphone-hv's mux worker
     * enumerates a restore OS without being asked.
     */
    pthread_mutex_lock(&usb->lock);
    usb->transport = USB_TRANSPORT_PCI;
    usb->guest_present = true;
    pthread_cond_broadcast(&usb->mux_rx_cv);
    pthread_mutex_unlock(&usb->lock);
    fprintf(stderr, "vphone-usbsock: %s -> usb %s, usbmuxd %s\n", vusb_path,
            usb_path ? usb_path : "-", mux_path ? mux_path : "-");

    int rc = 0;
    uint8_t *buf = malloc(VUSB_MSG_MAX);
    while (!g_quit) {
        bool retry = retry_pending(usb);
        struct pollfd pfd = { .fd = g_fd, .events = POLLIN };
        int pr = poll(&pfd, 1, retry ? 1 : 1000);
        if (pr < 0) {
            if (errno == EINTR) continue;
            rc = 1;
            break;
        }
        if (pr == 0) {
            if (retry) do_retries(usb);
            continue;
        }
        uint8_t hdr[4];
        if (!vphone_usb_int_fd_read_exact(g_fd, hdr, 4, 10000)) {
            fprintf(stderr, "vphone-usbsock: the vusb chardev closed (QEMU exited?)\n");
            break;
        }
        uint32_t len = (uint32_t)hdr[0] | ((uint32_t)hdr[1] << 8) | ((uint32_t)hdr[2] << 16) |
                       ((uint32_t)hdr[3] << 24);
        if (len == 0) continue;   /* OpenAVB answers a malformed event with an empty send */
        if (len < 2 || len > VUSB_MSG_MAX) {
            fprintf(stderr, "vphone-usbsock: bad message length %u from the chardev\n", len);
            rc = 1;
            break;
        }
        if (!vphone_usb_int_fd_read_exact(g_fd, buf, len, 10000)) {
            fprintf(stderr, "vphone-usbsock: short message from the chardev\n");
            rc = 1;
            break;
        }
        handle_guest_msg(usb, buf, len);
    }
    free(buf);

    vphone_usb_stats_t st;
    vphone_usb_get_stats(usb, &st);
    fprintf(stderr, "vphone-usbsock: exiting: %" PRIu64 " control, %" PRIu64 " bulk, %" PRIu64
            " usbmux requests, %" PRIu64 " NAKs, %" PRIu64 " driver resets\n",
            st.ctrl_transfers, st.bulk_transfers, st.usbmux_requests, g_naks, g_driver_resets);
    pthread_mutex_lock(&g_wr_lock);
    shutdown(g_fd, SHUT_RDWR);
    pthread_mutex_unlock(&g_wr_lock);
    vphone_usb_destroy(usb);
    return rc;
}
