/* Desktop Duplication timestamps the visible desktop image on the QPC clock.
 * Sample only the phone content; cursor-only updates don't have LastPresentTime.
 * Build with MSYS2 CLANG64: clang -O2 window-present-capture.c -o window-present-capture.exe
 * -ld3d11 -ldxgi -ldxguid -luser32 (on one line).
 */
#define WIN32_LEAN_AND_MEAN
#define COBJMACROS
#include <windows.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>

#define CHECK(call) do { \
    hr = (call); \
    if (FAILED(hr)) { \
        fprintf(stderr, "%s: 0x%08lx\n", #call, (unsigned long)hr); \
        return 1; \
    } \
} while (0)

/* Ignore the desktop's unused alpha bytes. */
static uint64_t hash_pixels(const D3D11_MAPPED_SUBRESOURCE *map, UINT w, UINT h)
{
    uint64_t hash = UINT64_C(14695981039346656037);
    for (UINT y = 0; y < h; y++) {
        const uint32_t *row = (const uint32_t *)((const BYTE *)map->pData + y * map->RowPitch);
        for (UINT x = 0; x < w; x++) {
            hash = (hash ^ (row[x] & UINT32_C(0xffffff))) * UINT64_C(1099511628211);
        }
    }
    return hash;
}

int main(int argc, char **argv)
{
    IDXGIFactory1 *factory;
    IDXGIAdapter1 *adapter;
    IDXGIOutput *output;
    IDXGIOutput1 *output1;
    IDXGIOutputDuplication *dup;
    ID3D11Device *dev;
    ID3D11DeviceContext *ctx;
    ID3D11Texture2D *staging;
    DXGI_OUTPUT_DESC screen;
    DXGI_OUTDUPL_DESC dupl_desc;
    LARGE_INTEGER freq;
    HRESULT hr;
    RECT region;

    if (argc != 5) {
        fprintf(stderr, "usage: window-present-capture LEFT TOP RIGHT BOTTOM (physical pixels)\n");
        return 2;
    }
    region = (RECT){strtol(argv[1], NULL, 10), strtol(argv[2], NULL, 10),
                    strtol(argv[3], NULL, 10), strtol(argv[4], NULL, 10)};
    if (region.left >= region.right || region.top >= region.bottom) {
        fprintf(stderr, "empty capture region\n");
        return 2;
    }

    CHECK(CreateDXGIFactory1(&IID_IDXGIFactory1, (void **)&factory));
    for (UINT a = 0; ; a++) {
        hr = IDXGIFactory1_EnumAdapters1(factory, a, &adapter);
        if (hr == DXGI_ERROR_NOT_FOUND) {
            fprintf(stderr, "capture region is not entirely on one monitor\n");
            return 1;
        }
        CHECK(hr);
        for (UINT i = 0; ; i++) {
            hr = IDXGIAdapter1_EnumOutputs(adapter, i, &output);
            if (hr == DXGI_ERROR_NOT_FOUND) {
                break;
            }
            CHECK(hr);
            CHECK(IDXGIOutput_GetDesc(output, &screen));
            RECT m = screen.DesktopCoordinates;
            if (screen.AttachedToDesktop && region.left >= m.left && region.top >= m.top &&
                region.right <= m.right && region.bottom <= m.bottom) {
                goto monitor_found;
            }
            IDXGIOutput_Release(output);
        }
        IDXGIAdapter1_Release(adapter);
    }

monitor_found:
    CHECK(IDXGIOutput_QueryInterface(output, &IID_IDXGIOutput1, (void **)&output1));
    CHECK(D3D11CreateDevice((IDXGIAdapter *)adapter, D3D_DRIVER_TYPE_UNKNOWN, NULL, 0, NULL, 0,
                            D3D11_SDK_VERSION, &dev, NULL, &ctx));
    CHECK(IDXGIOutput1_DuplicateOutput(output1, (IUnknown *)dev, &dup));
    IDXGIOutputDuplication_GetDesc(dup, &dupl_desc);
    if (dupl_desc.Rotation != DXGI_MODE_ROTATION_IDENTITY) {
        fprintf(stderr, "use a non-rotated monitor for desktop duplication\n");
        return 1;
    }

    D3D11_TEXTURE2D_DESC desc = {
        .Width = region.right - region.left, .Height = region.bottom - region.top,
        .MipLevels = 1, .ArraySize = 1, .Format = DXGI_FORMAT_B8G8R8A8_UNORM,
        .SampleDesc = {1, 0}, .Usage = D3D11_USAGE_STAGING, .CPUAccessFlags = D3D11_CPU_ACCESS_READ,
    };
    D3D11_BOX box = {
        .left = region.left - screen.DesktopCoordinates.left,
        .top = region.top - screen.DesktopCoordinates.top,
        .right = region.right - screen.DesktopCoordinates.left,
        .bottom = region.bottom - screen.DesktopCoordinates.top,
        .back = 1,
    };
    CHECK(ID3D11Device_CreateTexture2D(dev, &desc, NULL, &staging));
    QueryPerformanceFrequency(&freq);
    printf("ready %" PRId64 "\n", (int64_t)freq.QuadPart);
    fflush(stdout);

    BOOL first = TRUE;
    for (;;) {
        DXGI_OUTDUPL_FRAME_INFO frame;
        IDXGIResource *resource;
        hr = IDXGIOutputDuplication_AcquireNextFrame(dup, 250, &frame, &resource);
        if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
            continue;
        }
        CHECK(hr);
        if (first || frame.LastPresentTime.QuadPart) {
            ID3D11Texture2D *desktop;
            D3D11_MAPPED_SUBRESOURCE map;
            CHECK(IDXGIResource_QueryInterface(resource, &IID_ID3D11Texture2D, (void **)&desktop));
            ID3D11DeviceContext_CopySubresourceRegion(ctx, (ID3D11Resource *)staging, 0, 0, 0, 0,
                                                    (ID3D11Resource *)desktop, 0, &box);
            ID3D11Texture2D_Release(desktop);
            CHECK(ID3D11DeviceContext_Map(ctx, (ID3D11Resource *)staging, 0, D3D11_MAP_READ, 0, &map));
            uint64_t hash = hash_pixels(&map, desc.Width, desc.Height);
            ID3D11DeviceContext_Unmap(ctx, (ID3D11Resource *)staging, 0);
            LARGE_INTEGER stamp = frame.LastPresentTime;
            if (!stamp.QuadPart) {
                /* Initial still image; a baseline, never a presented update. */
                QueryPerformanceCounter(&stamp);
            }
            printf("%" PRId64 " %lu %016" PRIx64 "\n", (int64_t)stamp.QuadPart,
                   (unsigned long)frame.AccumulatedFrames, hash);
            if (fflush(stdout) == EOF) {
                return 1;
            }
            first = FALSE;
        }
        IDXGIResource_Release(resource);
        CHECK(IDXGIOutputDuplication_ReleaseFrame(dup));
    }
}
