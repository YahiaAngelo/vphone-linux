#include "vphone_usbip.h"

#include <stddef.h>
#include <string.h>

#define USBIP_VERSION 0x0111
#define USBIP_IMPORT_REQUEST 0x8003
#define USBIP_IMPORT_REPLY 0x0003
#define USBIP_LIST_REQUEST 0x8005
#define USBIP_LIST_REPLY 0x0005
#define USBIP_SUBMIT 1
#define USBIP_SUBMIT_REPLY 3
#define USBIP_MAX_TRANSFER (16u * 1024 * 1024)

static uint16_t load_be16(const uint8_t *p)
{
    return (uint16_t)((p[0] << 8) | p[1]);
}

static uint32_t load_be32(const uint8_t *p)
{
    return ((uint32_t)load_be16(p) << 16) | load_be16(p + 2);
}

static void put_be32(uint8_t *p, uint32_t n)
{
    p[0] = (uint8_t)(n >> 24);
    p[1] = (uint8_t)(n >> 16);
    p[2] = (uint8_t)(n >> 8);
    p[3] = (uint8_t)n;
}

static void put_le16(uint8_t *p, uint16_t n)
{
    p[0] = (uint8_t)n;
    p[1] = (uint8_t)(n >> 8);
}

static VPhoneUsbipResult socket_error(void)
{
    switch (WSAGetLastError()) {
    case WSAETIMEDOUT:
        return VPHONE_USBIP_TIMEOUT;
    case WSAECONNABORTED:
    case WSAECONNRESET:
    case WSAENOTCONN:
        return VPHONE_USBIP_DISCONNECTED;
    default:
        return VPHONE_USBIP_IO;
    }
}

static VPhoneUsbipResult send_all(SOCKET socket, const void *data, uint32_t size)
{
    const char *p = data;
    while (size) {
        int n = send(socket, p, (int)size, 0);
        if (n == SOCKET_ERROR)
            return socket_error();
        if (!n)
            return VPHONE_USBIP_DISCONNECTED;
        p += n;
        size -= (uint32_t)n;
    }
    return VPHONE_USBIP_OK;
}

static VPhoneUsbipResult read_all(SOCKET socket, void *data, uint32_t size)
{
    char *p = data;
    while (size) {
        int n = recv(socket, p, (int)size, 0);
        if (n == SOCKET_ERROR)
            return socket_error();
        if (!n)
            return VPHONE_USBIP_DISCONNECTED;
        p += n;
        size -= (uint32_t)n;
    }
    return VPHONE_USBIP_OK;
}

static VPhoneUsbipResult set_timeout(VPhoneUsbip *conn, uint32_t ms)
{
    if (conn->timeout_ms == ms)
        return VPHONE_USBIP_OK;
    if (setsockopt(conn->socket, SOL_SOCKET, SO_SNDTIMEO, (const char *)&ms, sizeof(ms)) ||
        setsockopt(conn->socket, SOL_SOCKET, SO_RCVTIMEO, (const char *)&ms, sizeof(ms)))
        return socket_error();
    conn->timeout_ms = ms;
    return VPHONE_USBIP_OK;
}

void vphone_usbip_close(VPhoneUsbip *conn)
{
    if (conn->socket != INVALID_SOCKET) {
        closesocket(conn->socket);
        conn->socket = INVALID_SOCKET;
        WSACleanup();
    }
}

static VPhoneUsbipResult connect_loopback(VPhoneUsbip *conn, uint16_t port, uint32_t timeout_ms)
{
    WSADATA wsa;
    const BOOL enabled = TRUE;
    struct sockaddr_in address = {0};
    VPhoneUsbipResult result;

    *conn = (VPhoneUsbip){ .socket = INVALID_SOCKET };
    if (!port || !timeout_ms)
        return VPHONE_USBIP_INVALID;
    if (WSAStartup(MAKEWORD(2, 2), &wsa))
        return VPHONE_USBIP_IO;
    conn->socket = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (conn->socket == INVALID_SOCKET) {
        WSACleanup();
        return VPHONE_USBIP_IO;
    }
    result = set_timeout(conn, timeout_ms);
    if (result != VPHONE_USBIP_OK)
        goto fail;
    if (setsockopt(conn->socket, IPPROTO_TCP, TCP_NODELAY, (const char *)&enabled, sizeof(enabled))) {
        result = socket_error();
        goto fail;
    }
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons(port);
    if (connect(conn->socket, (const struct sockaddr *)&address, sizeof(address))) {
        result = WSAGetLastError() == WSAECONNREFUSED ? VPHONE_USBIP_UNAVAILABLE : socket_error();
        goto fail;
    }
    return VPHONE_USBIP_OK;

fail:
    vphone_usbip_close(conn);
    return result;
}

static VPhoneUsbipResult read_device(VPhoneUsbip *conn, uint8_t *interfaces)
{
    uint8_t record[312];
    VPhoneUsbipResult result = read_all(conn->socket, record, sizeof(record));
    if (result != VPHONE_USBIP_OK)
        return result;
    uint32_t bus = load_be32(record + 288);
    uint32_t number = load_be32(record + 292);
    if (memcmp(record + 256, "1-1", 4) || bus > UINT16_MAX || number > UINT16_MAX)
        return VPHONE_USBIP_PROTOCOL;
    conn->device_id = (bus << 16) | number;
    conn->vendor = load_be16(record + 300);
    conn->product = load_be16(record + 302);
    if (interfaces)
        *interfaces = record[311];
    return VPHONE_USBIP_OK;
}

VPhoneUsbipResult vphone_usbip_query(uint16_t port, uint32_t timeout_ms, uint16_t *vendor,
                                    uint16_t *product, uint32_t *device_id)
{
    VPhoneUsbip conn;
    uint8_t request[8] = {0};
    uint8_t reply[12];
    VPhoneUsbipResult result = connect_loopback(&conn, port, timeout_ms);
    if (result != VPHONE_USBIP_OK)
        return result;

    put_be32(request, (USBIP_VERSION << 16) | USBIP_LIST_REQUEST);
    if ((result = send_all(conn.socket, request, sizeof(request))) != VPHONE_USBIP_OK ||
        (result = read_all(conn.socket, reply, sizeof(reply))) != VPHONE_USBIP_OK)
        goto done;
    uint32_t count = load_be32(reply + 8);
    if (load_be32(reply) != ((USBIP_VERSION << 16) | USBIP_LIST_REPLY) ||
        load_be32(reply + 4) || count > 1) {
        result = VPHONE_USBIP_PROTOCOL;
        goto done;
    }
    if (!count) {
        result = VPHONE_USBIP_UNAVAILABLE;
        goto done;
    }
    uint8_t interfaces;
    result = read_device(&conn, &interfaces);
    if (result == VPHONE_USBIP_OK && interfaces) {
        uint8_t rows[UINT8_MAX * 4];
        result = read_all(conn.socket, rows, (uint32_t)interfaces * 4);
    }
    if (result == VPHONE_USBIP_OK) {
        *vendor = conn.vendor;
        *product = conn.product;
        *device_id = conn.device_id;
    }

done:
    vphone_usbip_close(&conn);
    return result;
}

VPhoneUsbipResult vphone_usbip_open(VPhoneUsbip *conn, uint16_t port, uint32_t timeout_ms)
{
    uint8_t request[40] = {0};
    uint8_t header[8];
    VPhoneUsbipResult result = connect_loopback(conn, port, timeout_ms);
    if (result != VPHONE_USBIP_OK)
        return result;

    put_be32(request, (USBIP_VERSION << 16) | USBIP_IMPORT_REQUEST);
    memcpy(request + 8, "1-1", 3);
    if ((result = send_all(conn->socket, request, sizeof(request))) != VPHONE_USBIP_OK ||
        (result = read_all(conn->socket, header, sizeof(header))) != VPHONE_USBIP_OK)
        goto fail;
    if (load_be32(header) != ((USBIP_VERSION << 16) | USBIP_IMPORT_REPLY)) {
        result = VPHONE_USBIP_PROTOCOL;
        goto fail;
    }
    if (load_be32(header + 4)) {
        result = VPHONE_USBIP_UNAVAILABLE;
        goto fail;
    }
    result = read_device(conn, NULL);
    if (result != VPHONE_USBIP_OK)
        goto fail;
    conn->next_sequence = 1;
    return VPHONE_USBIP_OK;

fail:
    vphone_usbip_close(conn);
    return result;
}

static VPhoneUsbipResult submit(VPhoneUsbip *conn, uint8_t endpoint, const uint8_t setup[8],
                                 void *data, uint32_t size, uint32_t timeout_ms, uint32_t *actual)
{
    uint8_t header[48] = {0};
    uint32_t direction = endpoint >> 7;
    uint32_t ep = endpoint & 0x0f;
    VPhoneUsbipResult result;

    if (!actual || !timeout_ms || size > USBIP_MAX_TRANSFER || (size && !data))
        return VPHONE_USBIP_INVALID;
    *actual = 0;
    if (conn->socket == INVALID_SOCKET)
        return VPHONE_USBIP_DISCONNECTED;
    uint32_t sequence = conn->next_sequence++;
    put_be32(header, USBIP_SUBMIT);
    put_be32(header + 4, sequence);
    put_be32(header + 8, conn->device_id);
    put_be32(header + 12, direction);
    put_be32(header + 16, ep);
    put_be32(header + 24, size);
    if (setup)
        memcpy(header + 40, setup, 8);

    if ((result = set_timeout(conn, timeout_ms)) != VPHONE_USBIP_OK ||
        (result = send_all(conn->socket, header, sizeof(header))) != VPHONE_USBIP_OK ||
        (!direction && (result = send_all(conn->socket, data, size)) != VPHONE_USBIP_OK) ||
        (result = read_all(conn->socket, header, sizeof(header))) != VPHONE_USBIP_OK)
        goto fail;
    uint32_t status = load_be32(header + 20);
    uint32_t count = load_be32(header + 24);
    if (load_be32(header) != USBIP_SUBMIT_REPLY || load_be32(header + 4) != sequence ||
        load_be32(header + 8) != conn->device_id || load_be32(header + 12) != direction ||
        load_be32(header + 16) != ep || count > size || (status && count)) {
        result = VPHONE_USBIP_PROTOCOL;
        goto fail;
    }
    switch (status) {
    case 0:
        if (direction && (result = read_all(conn->socket, data, count)) != VPHONE_USBIP_OK)
            goto fail;
        *actual = count;
        return VPHONE_USBIP_OK;
    case (uint32_t)-32:  /* EPIPE */
        return VPHONE_USBIP_STALL;
    case (uint32_t)-110: /* ETIMEDOUT */
        return VPHONE_USBIP_TIMEOUT;
    case (uint32_t)-19:  /* ENODEV */
    case (uint32_t)-104: /* ECONNRESET */
        result = VPHONE_USBIP_DISCONNECTED;
        break;
    default:
        return VPHONE_USBIP_IO;
    }

fail:
    vphone_usbip_close(conn);
    return result;
}

VPhoneUsbipResult vphone_usbip_control(VPhoneUsbip *conn, uint8_t request_type, uint8_t request,
                                      uint16_t value, uint16_t index, void *data, uint16_t size,
                                      uint32_t timeout_ms, uint32_t *actual)
{
    uint8_t setup[8] = {request_type, request};
    put_le16(setup + 2, value);
    put_le16(setup + 4, index);
    put_le16(setup + 6, size);
    return submit(conn, request_type & 0x80, setup, data, size, timeout_ms, actual);
}

VPhoneUsbipResult vphone_usbip_bulk(VPhoneUsbip *conn, uint8_t endpoint, void *data, uint32_t size,
                                   uint32_t timeout_ms, uint32_t *actual)
{
    if ((endpoint & 0x70) || !(endpoint & 0x0f))
        return VPHONE_USBIP_INVALID;
    return submit(conn, endpoint, NULL, data, size, timeout_ms, actual);
}
