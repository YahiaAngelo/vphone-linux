/* Run only against an owned DFU VM exported on VPHONE_USBIP_PORT. Send QMP
 * quit once ATTACHED is printed; the probe expects matching DETACHED. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include "libirecovery.h"

struct events {
    uint64_t ecid;
    HANDLE add;
    HANDLE remove;
};

static void on_device(const irecv_device_event_t *event, void *opaque)
{
    struct events *events = opaque;
    if (event->mode == IRECV_K_DFU_MODE && event->device_info->ecid == events->ecid)
        SetEvent(event->type == IRECV_DEVICE_ADD ? events->add : events->remove);
}

#define CHECK(test) do { if (!(test)) { \
    fprintf(stderr, "failed: %s (status %d)\n", #test, status); goto cleanup; \
} } while (0)

int main(int argc, char **argv)
{
    if (argc != 2)
        return 2;
    uint64_t ecid = strtoull(argv[1], NULL, 16);
    uint64_t other = ecid == 1 ? 2 : ecid ^ 1;
    struct events events = {ecid, CreateEventW(NULL, TRUE, FALSE, NULL), CreateEventW(NULL, TRUE, FALSE, NULL)};
    irecv_client_t client = NULL;
    irecv_device_event_context_t subscription = NULL;
    irecv_error_t status = IRECV_E_UNKNOWN_ERROR;
    int mode = 0;
    int result = 1;
    CHECK(ecid && events.add && events.remove);

    status = irecv_open_with_ecid(&client, other);
    CHECK(status == IRECV_E_NO_DEVICE && !client);
    status = irecv_open_with_ecid_and_attempts(&client, ecid, 3);
    CHECK(status == IRECV_E_SUCCESS && client);
    CHECK(irecv_get_mode(client, &mode) == IRECV_E_SUCCESS && mode == IRECV_K_DFU_MODE);
    CHECK(irecv_get_device_info(client)->ecid == ecid);
    unsigned char desc[18];
    CHECK(irecv_usb_control_transfer(client, 0x80, 6, 0x100, 0, desc, sizeof(desc), 3000) == sizeof(desc));
    CHECK(desc[8] == 0xac && desc[9] == 0x05 && desc[10] == 0x27 && desc[11] == 0x12);
    irecv_close(client);
    client = NULL;

    status = irecv_device_event_subscribe(&subscription, on_device, &events);
    CHECK(status == IRECV_E_SUCCESS && subscription);
    CHECK(WaitForSingleObject(events.add, 7000) == WAIT_OBJECT_0);
    status = irecv_open_with_ecid_and_attempts(&client, ecid, 3);
    CHECK(status == IRECV_E_SUCCESS && client);
    printf("ATTACHED 05ac:1227 ECID 0x%" PRIx64 " (wrong ECID rejected)\n", ecid);
    fflush(stdout);
    CHECK(WaitForSingleObject(events.remove, 7000) == WAIT_OBJECT_0);
    CHECK(irecv_usb_control_transfer(client, 0x80, 6, 0x100, 0, desc, sizeof(desc), 3000) ==
          IRECV_E_NO_DEVICE);
    printf("DETACHED ECID 0x%" PRIx64 "\n", ecid);
    result = 0;

cleanup:
    if (client) irecv_close(client);
    if (subscription) irecv_device_event_unsubscribe(subscription);
    if (events.add) CloseHandle(events.add);
    if (events.remove) CloseHandle(events.remove);
    return result;
}
