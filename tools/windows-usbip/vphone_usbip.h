#ifndef VPHONE_WINDOWS_USBIP_H
#define VPHONE_WINDOWS_USBIP_H

#include <stdint.h>
#include <winsock2.h>

/* Synchronous, single-owner connection to the vphone USB/IP exporter. */
typedef struct {
    SOCKET socket;
    uint32_t device_id;
    uint32_t next_sequence;
    uint32_t timeout_ms;
    uint16_t vendor;
    uint16_t product;
} VPhoneUsbip;

typedef enum {
    VPHONE_USBIP_OK = 0,
    VPHONE_USBIP_INVALID,
    VPHONE_USBIP_UNAVAILABLE,
    VPHONE_USBIP_DISCONNECTED,
    VPHONE_USBIP_TIMEOUT,
    VPHONE_USBIP_STALL,
    VPHONE_USBIP_IO,
    VPHONE_USBIP_PROTOCOL,
} VPhoneUsbipResult;

/* Poll the exported device without claiming it or interrupting an active import. */
VPhoneUsbipResult vphone_usbip_query(uint16_t port, uint32_t timeout_ms, uint16_t *vendor,
                                    uint16_t *product, uint32_t *device_id);

/* On success, close before reusing the same context. No resources survive a failed open. */
VPhoneUsbipResult vphone_usbip_open(VPhoneUsbip *conn, uint16_t port, uint32_t timeout_ms);
void vphone_usbip_close(VPhoneUsbip *conn);

/* data may be NULL only for a zero-length transfer. On socket or framing errors the
 * transport closes: reconnect after the guest re-enumerates or the peer comes back. */
VPhoneUsbipResult vphone_usbip_control(VPhoneUsbip *conn, uint8_t request_type, uint8_t request,
                                      uint16_t value, uint16_t index, void *data, uint16_t size,
                                      uint32_t timeout_ms, uint32_t *actual);
VPhoneUsbipResult vphone_usbip_bulk(VPhoneUsbip *conn, uint8_t endpoint, void *data, uint32_t size,
                                   uint32_t timeout_ms, uint32_t *actual);

#endif
