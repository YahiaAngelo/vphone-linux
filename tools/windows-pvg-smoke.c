/* Native Windows smoke for reims-vgpu's Apple PVG C ABI and Vulkan framebuffer. */
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <reims_vgpu.h>

#define CHECK(expr) do { \
    if (!(expr)) { fprintf(stderr, "line %d: %s\n", __LINE__, #expr); return 1; } \
} while (0)
#define RVG(expr) do { \
    RvgStatus status = (expr); \
    if (status != RVG_OK) { \
        fprintf(stderr, "line %d: %s: %s\n", __LINE__, #expr, rvg_status_message(status)); \
        return 1; \
    } \
} while (0)

static LONG frame_ready;

static void frame_available(void *ctx)
{
    (void)ctx;
    InterlockedExchange(&frame_ready, 1);
}

static void interrupt(void *ctx, uint32_t vector)
{
    (void)ctx;
    (void)vector;
}

int main(void)
{
    enum { W = 64, H = 32, PAGE_SHIFT = 14, PAGE = 1 << PAGE_SHIFT };
    const uint64_t gpa = 0x70000000;
    HANDLE section = CreateFileMappingW(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE,
                                        0, PAGE, NULL);
    CHECK(section);
    uint32_t *ram = MapViewOfFile(section, FILE_MAP_WRITE, 0, 0, PAGE);
    CHECK(ram);
    for (unsigned y = 0; y < H; ++y) {
        for (unsigned x = 0; x < W; ++x) {
            ram[y * W + x] = x < W / 2 ? 0xffff0000u : 0xff00ff00u;
        }
    }

    const RvgMemoryRange range = { gpa, PAGE, ram };
    const RvgMemoryMap map = { &range, 1 };
    const RvgMemoryRangeFile file = { .handle = section };
    const RvgHostCallbacks host = { .struct_size = sizeof(host), .raise_interrupt = interrupt };
    const RvgDeviceConfig device_config = {
        .struct_size = sizeof(device_config), .display_port_count = 1,
        .memory_map = &map, .callbacks = &host, .memory_files = &file,
        .guest_page_shift = PAGE_SHIFT,
    };
    RvgDevice *device = NULL;
    RVG(rvg_device_create(&device_config, &device));
    CHECK(CloseHandle(section));

    const RvgDisplayCallbacks display_callbacks = {
        .struct_size = sizeof(display_callbacks), .new_frame = frame_available,
    };
    const RvgWindowConfig window = { .struct_size = sizeof(window) };
    const RvgDisplayConfig display_config = {
        .struct_size = sizeof(display_config), .serial_number = 1,
        .width_millimeters = 50, .height_millimeters = 25,
        .callbacks = &display_callbacks, .window = &window,
    };
    RvgDisplay *display = NULL;
    RVG(rvg_display_create(device, &display_config, &display));
    const RvgDisplayMode mode = { W, H, 0, 60.0 };
    rvg_display_set_modes(display, &mode, 1);

    /* Apple's EFI mode: binary v245, mode on, size, depth, stride, page and span. */
    rvg_device_mmio_write(device, 0x1034, 0xf5);
    rvg_device_mmio_write(device, 0x1200, 1);
    rvg_device_mmio_write(device, 0x121c, (H << 16) | W);
    rvg_device_mmio_write(device, 0x1218, 32);
    rvg_device_mmio_write(device, 0x1228, W * 4);
    rvg_device_mmio_write(device, 0x1210, (uint32_t)(gpa >> PAGE_SHIFT));
    rvg_device_mmio_write(device, 0x1214, PAGE);
    const ULONGLONG deadline = GetTickCount64() + 4000;
    while (!InterlockedCompareExchange(&frame_ready, 0, 0) && GetTickCount64() < deadline) {
        Sleep(5);
    }
    CHECK(InterlockedCompareExchange(&frame_ready, 0, 0));

    const RvgFrameTargetConfig target_config = {
        .struct_size = sizeof(target_config), .width = W, .height = H,
        .format = RVG_PIXEL_FORMAT_BGRA8_UNORM,
    };
    RvgFrameTarget *target = NULL;
    RvgFrame *frame = NULL;
    RVG(rvg_frame_target_create(device, &target_config, &target));
    RVG(rvg_display_encode_frame(display, target, NULL, &frame));
    RVG(rvg_frame_commit(frame));
    RVG(rvg_frame_wait(frame));
    uint32_t pixels[W * H];
    RVG(rvg_frame_target_read_pixels(target, pixels, W * 4, sizeof(pixels)));
    const uint32_t left = pixels[(H / 2) * W + W / 4];
    const uint32_t right = pixels[(H / 2) * W + 3 * W / 4];
    fprintf(stdout, "EFI BGRA samples: left=0x%08lx right=0x%08lx\n",
            (unsigned long)left, (unsigned long)right);
    CHECK((left & 0xffffffu) == 0xff0000u);
    CHECK((right & 0xffffffu) == 0x00ff00u);

    rvg_frame_release(frame);
    rvg_frame_target_release(target);
    rvg_device_mmio_write(device, 0x1200, 0);
    rvg_display_release(display);
    rvg_device_release(device);
    CHECK(UnmapViewOfFile(ram));
    puts("PASS: a section-backed 16 KiB guest EFI framebuffer rendered through Vulkan.");
    return 0;
}
