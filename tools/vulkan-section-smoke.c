/* Verify that Vulkan writes through a 16 KiB alias of a Win32 RAM section. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <vulkan/vulkan.h>
#include <stdio.h>

#define REQUIRE(x) do { if (!(x)) { fprintf(stderr, "%s failed at line %d\n", #x, __LINE__); return 1; } } while (0)
#define VK(call) do { VkResult r = (call); if (r != VK_SUCCESS) { fprintf(stderr, "%s: VkResult %d\n", #call, r); return 1; } } while (0)

int main(void)
{
    const DWORD page = 16 * 1024, offset = 3 * page;
    const uint32_t marker = 0x5631364b;
    HANDLE process = GetCurrentProcess();
    HANDLE kernel = GetModuleHandleW(L"kernelbase.dll");
    typeof(&VirtualAlloc2) alloc = (typeof(alloc))GetProcAddress(kernel, "VirtualAlloc2");
    typeof(&MapViewOfFile3) map = (typeof(map))GetProcAddress(kernel, "MapViewOfFile3");
    typeof(&UnmapViewOfFile2) unmap = (typeof(unmap))GetProcAddress(kernel, "UnmapViewOfFile2");
    REQUIRE(alloc && map && unmap);
    HANDLE section = CreateFileMappingW(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE, 0, 4 * page, NULL);
    REQUIRE(section);
    uint8_t *original = MapViewOfFile(section, FILE_MAP_WRITE, 0, 0, 4 * page);
    uint8_t *reserved = alloc(process, NULL, 2 * page, MEM_RESERVE | MEM_RESERVE_PLACEHOLDER,
                              PAGE_NOACCESS, NULL, 0);
    REQUIRE(original && reserved);
    REQUIRE(VirtualFree(reserved, page, MEM_RELEASE | MEM_PRESERVE_PLACEHOLDER));
    void *alias = map(section, process, reserved + page, offset, page,
                      MEM_REPLACE_PLACEHOLDER, PAGE_READWRITE, NULL, 0);
    REQUIRE(alias == reserved + page);

    VkApplicationInfo app = { .sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .apiVersion = VK_API_VERSION_1_3 };
    VkInstanceCreateInfo instance_info = { .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &app };
    VkInstance instance;
    VK(vkCreateInstance(&instance_info, NULL, &instance));
    VkPhysicalDevice physical;
    uint32_t count = 1;
    VK(vkEnumeratePhysicalDevices(instance, &count, &physical));
    REQUIRE(count == 1);
    VkPhysicalDeviceExternalMemoryHostPropertiesEXT import_limits = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_EXTERNAL_MEMORY_HOST_PROPERTIES_EXT,
    };
    VkPhysicalDeviceProperties2 props = { .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2, .pNext = &import_limits };
    vkGetPhysicalDeviceProperties2(physical, &props);
    VkDeviceSize alignment = import_limits.minImportedHostPointerAlignment;
    printf("%s: host pointer alignment %llu bytes\n", props.properties.deviceName, (unsigned long long)alignment);
    REQUIRE(alignment && (uintptr_t)alias % alignment == 0 && page % alignment == 0);

    VkQueueFamilyProperties families[32];
    count = ARRAYSIZE(families);
    vkGetPhysicalDeviceQueueFamilyProperties(physical, &count, families);
    uint32_t family = 0;
    while (family < count && !(families[family].queueFlags & VK_QUEUE_TRANSFER_BIT)) {
        ++family;
    }
    REQUIRE(family < count);
    const float priority = 1.0f;
    const char *extension = VK_EXT_EXTERNAL_MEMORY_HOST_EXTENSION_NAME;
    VkDeviceQueueCreateInfo queue_info = { .sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
        .queueFamilyIndex = family, .queueCount = 1, .pQueuePriorities = &priority };
    VkDeviceCreateInfo device_info = { .sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO,
        .queueCreateInfoCount = 1, .pQueueCreateInfos = &queue_info,
        .enabledExtensionCount = 1, .ppEnabledExtensionNames = &extension };
    VkDevice device;
    VK(vkCreateDevice(physical, &device_info, NULL, &device));
    VkQueue queue;
    vkGetDeviceQueue(device, family, 0, &queue);
    PFN_vkGetMemoryHostPointerPropertiesEXT from_pointer = (PFN_vkGetMemoryHostPointerPropertiesEXT)
        vkGetDeviceProcAddr(device, "vkGetMemoryHostPointerPropertiesEXT");
    REQUIRE(from_pointer);
    VkMemoryHostPointerPropertiesEXT pointer = { .sType = VK_STRUCTURE_TYPE_MEMORY_HOST_POINTER_PROPERTIES_EXT };
    VK(from_pointer(device, VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT, alias, &pointer));

    VkExternalMemoryBufferCreateInfo external = { .sType = VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_BUFFER_CREATE_INFO,
        .handleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT };
    VkBufferCreateInfo buffer_info = { .sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO, .pNext = &external,
        .size = page, .usage = VK_BUFFER_USAGE_TRANSFER_DST_BIT };
    VkBuffer buffer;
    VK(vkCreateBuffer(device, &buffer_info, NULL, &buffer));
    VkMemoryRequirements req;
    vkGetBufferMemoryRequirements(device, buffer, &req);
    REQUIRE(req.size <= page);
    VkPhysicalDeviceMemoryProperties memory_props;
    vkGetPhysicalDeviceMemoryProperties(physical, &memory_props);
    VkMemoryPropertyFlags wanted = VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
    uint32_t allowed = pointer.memoryTypeBits & req.memoryTypeBits, type = 0;
    while (type < memory_props.memoryTypeCount &&
           (!(allowed & (1u << type)) || (memory_props.memoryTypes[type].propertyFlags & wanted) != wanted)) {
        ++type;
    }
    REQUIRE(type < memory_props.memoryTypeCount);
    VkImportMemoryHostPointerInfoEXT import = { .sType = VK_STRUCTURE_TYPE_IMPORT_MEMORY_HOST_POINTER_INFO_EXT,
        .handleType = VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT, .pHostPointer = alias };
    VkMemoryAllocateInfo memory_info = { .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .pNext = &import,
        .allocationSize = page, .memoryTypeIndex = type };
    VkDeviceMemory memory;
    VK(vkAllocateMemory(device, &memory_info, NULL, &memory));
    VK(vkBindBufferMemory(device, buffer, memory, 0));

    VkCommandPoolCreateInfo pool_info = { .sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO, .queueFamilyIndex = family };
    VkCommandPool pool;
    VK(vkCreateCommandPool(device, &pool_info, NULL, &pool));
    VkCommandBufferAllocateInfo commands = { .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO,
        .commandPool = pool, .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = 1 };
    VkCommandBuffer command;
    VK(vkAllocateCommandBuffers(device, &commands, &command));
    VkCommandBufferBeginInfo begin = { .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO };
    VK(vkBeginCommandBuffer(command, &begin));
    vkCmdFillBuffer(command, buffer, 0, page, marker);
    VkMemoryBarrier barrier = { .sType = VK_STRUCTURE_TYPE_MEMORY_BARRIER,
        .srcAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT, .dstAccessMask = VK_ACCESS_HOST_READ_BIT };
    vkCmdPipelineBarrier(command, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_HOST_BIT,
                         0, 1, &barrier, 0, NULL, 0, NULL);
    VK(vkEndCommandBuffer(command));
    VkSubmitInfo submit = { .sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1,
        .pCommandBuffers = &command };
    VkFenceCreateInfo fence_info = { .sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO };
    VkFence fence;
    VK(vkCreateFence(device, &fence_info, NULL, &fence));
    VK(vkQueueSubmit(queue, 1, &submit, fence));
    VK(vkWaitForFences(device, 1, &fence, VK_TRUE, 3 * 1000 * 1000 * 1000ull));
    for (DWORD i = 0; i < page; i += sizeof(marker)) {
        REQUIRE(*(const volatile uint32_t *)(original + offset + i) == marker);
    }
    printf("PASS: Vulkan wrote %lu bytes through a non-64 KiB-aligned section alias.\n", (unsigned long)page);
    vkDestroyFence(device, fence, NULL);
    vkDestroyCommandPool(device, pool, NULL);
    vkDestroyBuffer(device, buffer, NULL);
    vkFreeMemory(device, memory, NULL);
    vkDestroyDevice(device, NULL);
    vkDestroyInstance(instance, NULL);
    REQUIRE(unmap(process, alias, 0));
    REQUIRE(VirtualFree(reserved, 0, MEM_RELEASE));
    REQUIRE(UnmapViewOfFile(original));
    REQUIRE(CloseHandle(section));
    return 0;
}
