/* Included after _irecv_event_handler_info and the recovery-device types. */
#if defined(_WIN32) && defined(IRECV_VPHONE_USBIP)
static void usbip_publish(struct irecv_usb_device_info *device, int added)
{
    irecv_device_event_t event = {
        .type = added ? IRECV_DEVICE_ADD : IRECV_DEVICE_REMOVE,
        .mode = device->mode,
        .device_info = &device->device_info,
    };
    mutex_lock(&listener_mutex);
    if (added)
        collection_add(&devices, device);
    else
        collection_remove(&devices, device);
    FOREACH(struct irecv_device_event_context *listener, &listeners) {
        listener->callback(&event, listener->user_data);
    } ENDFOREACH
    mutex_unlock(&listener_mutex);

    if (!added) {
        free(device->device_info.srnm);
        free(device->device_info.imei);
        free(device->device_info.srtg);
        free(device->device_info.serial_string);
        free(device);
    }
}

static void usbip_watch_devices(struct _irecv_event_handler_info *info, uint16_t port)
{
    struct irecv_usb_device_info *current = NULL;
    mutex_lock(&info->startup_mutex);
    cond_signal(&info->startup_cond);
    mutex_unlock(&info->startup_mutex);

    for (;;) {
        uint16_t vendor, product;
        uint32_t device_id;
        int present = vphone_usbip_query(port, 1000, &vendor, &product, &device_id) == VPHONE_USBIP_OK &&
            vendor == APPLE_VENDOR_ID && usbip_recovery_product(product);
        if (current && (!present || current->location != device_id || current->mode != product)) {
            usbip_publish(current, 0);
            current = NULL;
        }
        if (present && !current) {
            irecv_client_t client = NULL;
            if (usbip_open_with_ecid(&client, 0, port) == IRECV_E_SUCCESS) {
                if (client->mode == product && client->usbip.device_id == device_id)
                    current = calloc(1, sizeof(*current));
                if (current) {
                    current->location = device_id;
                    current->mode = client->mode;
                    current->alive = 1;
                    current->device_info = client->device_info;
                    memset(&client->device_info, 0, sizeof(client->device_info));
                }
                // Release the sole import before waking a restore client's callback.
                irecv_close(client);
                if (current)
                    usbip_publish(current, 1);
            }
        }
        mutex_lock(&listener_mutex);
        int running = collection_count(&listeners) > 0;
        mutex_unlock(&listener_mutex);
        if (!running)
            return;
        Sleep(250);
    }
}
#endif
