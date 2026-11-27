/* Included by libirecovery.c after its device-info parser. Windows USB/IP
 * builds use the selected loopback VM exclusively, not the physical USB bus. */
#if defined(_WIN32) && defined(IRECV_VPHONE_USBIP)
static uint16_t usbip_port(void)
{
    const char *p = getenv("VPHONE_USBIP_PORT");
    unsigned int port = 0;
    for (; p && *p; ++p) {
        if (*p < '0' || *p > '9')
            return 0;
        port = port * 10 + (*p - '0');
        if (port > UINT16_MAX)
            return 0;
    }
    return (uint16_t)port;
}

static int usbip_recovery_product(uint16_t product)
{
    return product == IRECV_K_DFU_MODE ||
        (product >= IRECV_K_RECOVERY_MODE_1 && product <= IRECV_K_RECOVERY_MODE_4);
}

static irecv_error_t usbip_error(VPhoneUsbipResult result)
{
    switch (result) {
    case VPHONE_USBIP_OK: return IRECV_E_SUCCESS;
    case VPHONE_USBIP_UNAVAILABLE:
    case VPHONE_USBIP_DISCONNECTED: return IRECV_E_NO_DEVICE;
    case VPHONE_USBIP_TIMEOUT: return IRECV_E_TIMEOUT;
    case VPHONE_USBIP_STALL: return IRECV_E_PIPE;
    case VPHONE_USBIP_INVALID: return IRECV_E_INVALID_INPUT;
    default: return IRECV_E_USB_STATUS;
    }
}

static int usbip_control(irecv_client_t client, uint8_t type, uint8_t request, uint16_t value,
                         uint16_t index, unsigned char *data, uint16_t size, unsigned int timeout)
{
    if (!client || client->usbip.socket == INVALID_SOCKET)
        return IRECV_E_NO_DEVICE;
    uint32_t count;
    irecv_error_t error = usbip_error(vphone_usbip_control(&client->usbip, type, request,
        value, index, data, size, timeout ? timeout : USB_TIMEOUT, &count));
    return error == IRECV_E_SUCCESS ? (int)count : error;
}

static int usbip_bulk(irecv_client_t client, unsigned char endpoint, unsigned char *data,
                      int length, int *transferred, unsigned int timeout)
{
    if (!client || client->usbip.socket == INVALID_SOCKET)
        return IRECV_E_NO_DEVICE;
    if (length < 0 || !transferred)
        return IRECV_E_INVALID_INPUT;
    uint32_t count;
    irecv_error_t error = usbip_error(vphone_usbip_bulk(&client->usbip, endpoint, data,
        (uint32_t)length, timeout ? timeout : USB_TIMEOUT, &count));
    *transferred = error == IRECV_E_SUCCESS ? (int)count : 0;
    return error;
}

static irecv_error_t usbip_set_configuration(irecv_client_t client, int configuration)
{
    if (configuration < 0 || configuration > UINT8_MAX)
        return IRECV_E_INVALID_INPUT;
    if (usbip_control(client, 0, 9, (uint16_t)configuration, 0, NULL, 0, USB_TIMEOUT) < 0)
        return IRECV_E_USB_CONFIGURATION;
    client->usb_config = configuration;
    return IRECV_E_SUCCESS;
}

static irecv_error_t usbip_reset(irecv_client_t client)
{
    // The vphone exporter treats the first 64-byte enumeration read as a port reset.
    unsigned char descriptor[64];
    int rc = usbip_control(client, 0x80, 6, 0x100, 0, descriptor, sizeof(descriptor), USB_TIMEOUT);
    return rc >= 0 || rc == IRECV_E_NO_DEVICE ? IRECV_E_SUCCESS : rc;
}

static irecv_error_t usbip_open_with_ecid(irecv_client_t *out, uint64_t ecid, uint16_t port)
{
    if (!port)
        return IRECV_E_INVALID_INPUT;
    irecv_client_t client = calloc(1, sizeof(*client));
    if (!client)
        return IRECV_E_OUT_OF_MEMORY;
    irecv_error_t error = usbip_error(vphone_usbip_open(&client->usbip, port, USB_TIMEOUT));
    if (error != IRECV_E_SUCCESS)
        goto fail;
    error = IRECV_E_NO_DEVICE;
    if (client->usbip.vendor != APPLE_VENDOR_ID || !usbip_recovery_product(client->usbip.product))
        goto fail;

    uint8_t device[18], lang[4];
    if (usbip_control(client, 0x80, 6, 0x100, 0, device, sizeof(device), USB_TIMEOUT) != sizeof(device) ||
        device[0] != sizeof(device) || device[1] != 1 || !device[16] ||
        ((unsigned)device[8] | (unsigned)device[9] << 8) != client->usbip.vendor ||
        ((unsigned)device[10] | (unsigned)device[11] << 8) != client->usbip.product)
        goto fail;
    if (usbip_control(client, 0x80, 6, 0x300, 0, lang, sizeof(lang), USB_TIMEOUT) != sizeof(lang) ||
        lang[0] < sizeof(lang) || lang[1] != 3)
        goto fail;

    client->usbip_language = (uint16_t)(lang[2] | (lang[3] << 8));
    client->mode = client->usbip.product;
    unsigned char serial[256];
    if (irecv_get_string_descriptor_ascii(client, device[16], serial, sizeof(serial)) <= 0)
        goto fail;
    irecv_load_device_info_from_iboot_string(client, (const char *)serial);
    if (!client->device_info.ecid || (ecid && ecid != client->device_info.ecid))
        goto fail;
    *out = client;
    return IRECV_E_SUCCESS;

fail:
    irecv_close(client);
    return error;
}
#endif
