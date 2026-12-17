// SPDX-License-Identifier: GPL-3.0-or-later
// vphone-kcbuild: `kmutil create` for the boot kernel collections vphone-cli links, on Linux, with dyld's open-source
// kernel collection builder (cache-builder/kernel_collection_builder.cpp, the code of libKernelCollectionBuilder.dylib).
//
//   vphone-kcbuild create -a arm64e -n boot -s all|none|allkexts [-z] [-x] -R VOLUME -k KERNEL -r REPOSITORY
//                         -b BUNDLE_ID... [--compress] [--img4-encode] [--split-ro-rx-tags] -B OUTPUT
//                         [--km-build-version KernelManagement_host-463.100.7] [--codeless-root PATH]
//
// --codeless-root: the volume path recorded in _CodelessKextBundlePath in place of -R's real path. kmutil records the
// volume's absolute path there, so its length decides where __PRELINK_INFO ends and every page after it; vphone-cli
// gives the length of the build root Apple linked the base in (KernelCacheMixer.buildRootLength).
//
// What kmutil adds around the builder, as Apple's kernelcaches record it (__PRELINK_INFO of iOS 18.6's
// kernelcache.release.vresearch101, linked by KernelManagement_host-463.100.7):
//   - only the bundles named with -b (-x, the only mode vphone-cli uses), each with the arch's OSBundleLibraries;
//   - each kext's Info.plist with OSBundleUUID (its executable's LC_UUID), CFBundleNumericVersion (the packed
//     'vers' number CFBundle derives from CFBundleVersion), _InfoPlistDigest (SHA-256 of the Info.plist file) and,
//     in every IOKitPersonalities entry, IOPersonalityPublisher and a missing CFBundleIdentifier;
//   - kexts with no executable as codeless kexts, with _CodelessKextBundlePath (the bundle's absolute path, which is
//     why the volume's path length decides the layout after __PRELINK_INFO); the KPI pseudo-kexts
//     (OSKernelResource) are codeless too, without that key;
//   - _PrelinkBundlePath relative to the volume root (-R);
//   - KMBuildVersion, ManagerVersion and OSPrelinkInfoContainsUUIDs at the top of __PRELINK_INFO.
// The output is the collection itself: --compress / --img4-encode are accepted and left to the caller, which wraps
// the payload in its IM4P (vphone-cli re-wraps kmutil's output anyway, KernelCacheMixer.finalize).

#include <CoreFoundation/CFBase.h>
#include <CoreFoundation/CFArray.h>
#include <CoreFoundation/CFData.h>
#include <CoreFoundation/CFDictionary.h>
#include <CoreFoundation/CFNumber.h>
#include <CoreFoundation/CFPropertyList.h>
#include <CoreFoundation/CFString.h>
#include <CommonCrypto/CommonDigest.h>
#include <dirent.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#include <algorithm>
#include <map>
#include <string>
#include <vector>
#include <mach-o/loader.h>
#include "kernel_collection_builder.h"

namespace {

[[noreturn]] void die(const char* fmt, const char* a = "", const char* b = "") {
    fprintf(stderr, "vphone-kcbuild: ");
    fprintf(stderr, fmt, a, b);
    fputc('\n', stderr);
    exit(1);
}

struct File {
    const uint8_t* bytes = nullptr;
    size_t size = 0;
};

File mapFile(const std::string& path) {
    int fd = open(path.c_str(), O_RDONLY);
    if ( fd < 0 )
        die("cannot open %s", path.c_str());
    struct stat st;
    fstat(fd, &st);
    File f;
    f.size = (size_t)st.st_size;
    if ( f.size ) {
        void* m = mmap(nullptr, f.size, PROT_READ, MAP_PRIVATE, fd, 0);
        if ( m == MAP_FAILED )
            die("cannot map %s", path.c_str());
        f.bytes = (const uint8_t*)m;
    }
    close(fd);
    return f;
}

bool exists(const std::string& path) {
    struct stat st;
    return stat(path.c_str(), &st) == 0;
}

CFStringRef str(const std::string& s) { return CFStringCreateWithCString(kCFAllocatorDefault, s.c_str(), kCFStringEncodingUTF8); }

std::string cstr(CFTypeRef ref) {
    if ( ref == nullptr || CFGetTypeID(ref) != CFStringGetTypeID() )
        return {};
    CFStringRef s = (CFStringRef)ref;
    CFIndex len = CFStringGetMaximumSizeForEncoding(CFStringGetLength(s), kCFStringEncodingUTF8) + 1;
    std::string out(len, '\0');
    if ( !CFStringGetCString(s, out.data(), len, kCFStringEncodingUTF8) )
        return {};
    out.resize(strlen(out.c_str()));
    return out;
}

// CFBundle's numeric version ('vers' resource layout): major (BCD, <= 99), minor and bug-fix (one BCD digit each),
// stage (development 0x20, alpha 0x40, beta 0x60, final 0x80) and its revision (<= 255); 0 when the string does not
// fit. "1.0.2" -> 0x01028000, "24.6.0" -> 0x24608000, "420.3" -> 0.
uint32_t numericVersion(const std::string& v) {
    const char* p = v.c_str();
    auto digits = [&](int maxDigits, int& out) {
        int n = 0;
        out = 0;
        while ( *p >= '0' && *p <= '9' ) {
            if ( ++n > maxDigits )
                return false;
            out = out * 10 + (*p++ - '0');
        }
        return n > 0;
    };
    int major = 0, minor = 0, bug = 0, stage = 0x80, rev = 0;
    if ( !digits(2, major) )
        return 0;
    if ( *p == '.' ) {
        ++p;
        if ( !digits(1, minor) )
            return 0;
        if ( *p == '.' ) {
            ++p;
            if ( !digits(1, bug) )
                return 0;
        }
    }
    if ( *p ) {
        switch ( *p ) {
            case 'd': stage = 0x20; break;
            case 'a': stage = 0x40; break;
            case 'b': stage = 0x60; break;
            case 'f': stage = 0x80; break;
            default: return 0;
        }
        ++p;
        if ( !digits(3, rev) || rev > 255 || *p )
            return 0;
        if ( stage == 0x80 && rev == 0 )
            return 0;
    }
    auto bcd = [](int n) { return (uint32_t)(((n / 10) << 4) | (n % 10)); };
    return (bcd(major) << 24) | ((uint32_t)minor << 20) | ((uint32_t)bug << 16) | ((uint32_t)stage << 8) | (uint32_t)rev;
}

bool machOUUID(const File& f, uint8_t uuid[16]) {
    if ( f.size < sizeof(mach_header_64) )
        return false;
    const mach_header_64* mh = (const mach_header_64*)f.bytes;
    if ( mh->magic != MH_MAGIC_64 )
        return false;
    const uint8_t* lc = f.bytes + sizeof(mach_header_64);
    for ( uint32_t i = 0; i < mh->ncmds && lc + sizeof(load_command) <= f.bytes + f.size; ++i ) {
        const load_command* cmd = (const load_command*)lc;
        if ( cmd->cmd == LC_UUID ) {
            memcpy(uuid, ((const uuid_command*)cmd)->uuid, 16);
            return true;
        }
        lc += cmd->cmdsize;
    }
    return false;
}

struct Bundle {
    std::string id;
    std::string path;            // absolute
    std::string infoPlistPath;   // absolute
    std::string executablePath;  // absolute; empty for a codeless kext
    CFDictionaryRef info = nullptr;
};

void scan(const std::string& dir, bool plugins, const char* arch, std::map<std::string, Bundle>& out) {
    DIR* d = opendir(dir.c_str());
    if ( d == nullptr )
        return;
    std::vector<std::string> names;
    while ( dirent* e = readdir(d) ) {
        std::string n = e->d_name;
        if ( n.size() > 5 && n.compare(n.size() - 5, 5, ".kext") == 0 )
            names.push_back(n);
    }
    closedir(d);
    for ( const std::string& n : names ) {
        Bundle b;
        b.path = dir + "/" + n;
        bool contents = exists(b.path + "/Contents/Info.plist");
        b.infoPlistPath = b.path + (contents ? "/Contents/Info.plist" : "/Info.plist");
        if ( !exists(b.infoPlistPath) ) {
            // System.kext has no Info.plist of its own, only its KPI pseudo-kexts in PlugIns
            if ( plugins )
                scan(b.path + "/PlugIns", false, arch, out);
            continue;
        }
        File f = mapFile(b.infoPlistPath);
        CFDataRef data = CFDataCreate(kCFAllocatorDefault, f.bytes, (CFIndex)f.size);
        CFPropertyListRef plist = CFPropertyListCreateWithData(kCFAllocatorDefault, data, kCFPropertyListImmutable, nullptr, nullptr);
        CFRelease(data);
        munmap((void*)f.bytes, f.size);
        if ( plist == nullptr || CFGetTypeID(plist) != CFDictionaryGetTypeID() )
            die("bad Info.plist %s", b.infoPlistPath.c_str());
        b.info = (CFDictionaryRef)plist;
        b.id = cstr(CFDictionaryGetValue(b.info, CFSTR("CFBundleIdentifier")));
        std::string exe = cstr(CFDictionaryGetValue(b.info, CFSTR("CFBundleExecutable")));
        if ( !exe.empty() ) {
            std::string p = b.path + (contents ? "/Contents/MacOS/" : "/") + exe;
            if ( exists(p) )
                b.executablePath = p;
        }
        if ( !b.id.empty() && out.find(b.id) == out.end() )
            out[b.id] = b;
        if ( plugins )
            scan(b.path + (contents ? "/Contents/PlugIns" : "/PlugIns"), false, arch, out);
    }
}

std::vector<std::string> dependencies(CFDictionaryRef info, const char* arch) {
    std::string archKey = std::string("OSBundleLibraries_") + arch;
    CFStringRef k = str(archKey);
    CFTypeRef deps = CFDictionaryGetValue(info, k);
    CFRelease(k);
    if ( deps == nullptr )
        deps = CFDictionaryGetValue(info, CFSTR("OSBundleLibraries"));
    std::vector<std::string> out;
    if ( deps != nullptr && CFGetTypeID(deps) == CFDictionaryGetTypeID() ) {
        CFIndex n = CFDictionaryGetCount((CFDictionaryRef)deps);
        std::vector<const void*> keys(n);
        CFDictionaryGetKeysAndValues((CFDictionaryRef)deps, keys.data(), nullptr);
        for ( const void* key : keys )
            out.push_back(cstr((CFTypeRef)key));
    }
    return out;
}

// The dependencies kmutil hands the builder: a kext's OSBundleLibraries and theirs, transitively (the builder binds
// each import to the first of them that exports it, and kexts import from their libraries' libraries: iOS 18 mixes
// carry 26.x kexts whose KPI imports moved between symbol sets). Direct libraries first, each level sorted.
std::vector<std::string> closure(const Bundle& b, const std::map<std::string, Bundle>& bundles, const char* arch) {
    std::vector<std::string> out, level = dependencies(b.info, arch);
    std::map<std::string, bool> seen;
    seen[b.id] = true;
    while ( !level.empty() ) {
        std::sort(level.begin(), level.end());
        std::vector<std::string> next;
        for ( const std::string& id : level ) {
            if ( seen[id] )
                continue;
            seen[id] = true;
            out.push_back(id);
            auto it = bundles.find(id);
            if ( it != bundles.end() )
                for ( const std::string& d : dependencies(it->second.info, arch) )
                    next.push_back(d);
        }
        level = next;
    }
    return out;
}

// The Info.plist kmutil hands the builder for `b`
CFDictionaryRef kmutilInfo(const Bundle& b, const File& exe, bool kpi, const std::string& volume, const std::string& codelessRoot) {
    CFMutableDictionaryRef d = CFDictionaryCreateMutableCopy(kCFAllocatorDefault, 0, b.info);

    uint8_t uuid[16];
    if ( exe.bytes && machOUUID(exe, uuid) ) {
        CFDataRef u = CFDataCreate(kCFAllocatorDefault, uuid, 16);
        CFDictionarySetValue(d, CFSTR("OSBundleUUID"), u);
        CFRelease(u);
    }
    int32_t nv = (int32_t)numericVersion(cstr(CFDictionaryGetValue(b.info, CFSTR("CFBundleVersion"))));
    CFNumberRef n = CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &nv);
    CFDictionarySetValue(d, CFSTR("CFBundleNumericVersion"), n);
    CFRelease(n);

    File plist = mapFile(b.infoPlistPath);
    uint8_t digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(plist.bytes, (CC_LONG)plist.size, digest);
    munmap((void*)plist.bytes, plist.size);
    CFDataRef dg = CFDataCreate(kCFAllocatorDefault, digest, sizeof(digest));
    CFDictionarySetValue(d, CFSTR("_InfoPlistDigest"), dg);
    CFRelease(dg);

    CFTypeRef pers = CFDictionaryGetValue(b.info, CFSTR("IOKitPersonalities"));
    if ( pers != nullptr && CFGetTypeID(pers) == CFDictionaryGetTypeID() ) {
        CFMutableDictionaryRef out = CFDictionaryCreateMutable(kCFAllocatorDefault, 0, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
        CFIndex count = CFDictionaryGetCount((CFDictionaryRef)pers);
        std::vector<const void*> keys(count), values(count);
        CFDictionaryGetKeysAndValues((CFDictionaryRef)pers, keys.data(), values.data());
        CFStringRef id = str(b.id);
        for ( CFIndex i = 0; i < count; ++i ) {
            if ( CFGetTypeID(values[i]) != CFDictionaryGetTypeID() ) {
                CFDictionarySetValue(out, keys[i], values[i]);
                continue;
            }
            CFMutableDictionaryRef p = CFDictionaryCreateMutableCopy(kCFAllocatorDefault, 0, (CFDictionaryRef)values[i]);
            if ( !CFDictionaryContainsKey(p, CFSTR("CFBundleIdentifier")) )
                CFDictionarySetValue(p, CFSTR("CFBundleIdentifier"), id);
            CFDictionarySetValue(p, CFSTR("IOPersonalityPublisher"), id);
            CFDictionarySetValue(out, keys[i], p);
            CFRelease(p);
        }
        CFRelease(id);
        CFDictionarySetValue(d, CFSTR("IOKitPersonalities"), out);
        CFRelease(out);
    }

    if ( b.executablePath.empty() && !kpi ) {
        CFStringRef p = str((codelessRoot.empty() ? volume : codelessRoot) + b.path.substr(volume.size()));
        CFDictionarySetValue(d, CFSTR("_CodelessKextBundlePath"), p);
        CFRelease(p);
    }
    return d;
}

void builderErrors(KernelCollectionBuilder* kcb, const char* what) {
    uint64_t count = 0;
    const char* const* errors = getErrors(kcb, &count);
    for ( uint64_t i = 0; errors && i < count; ++i )
        fprintf(stderr, "vphone-kcbuild: %s: %s\n", what, errors[i]);
    CFDictionaryRef kextErrors = getKextErrors(kcb);
    if ( kextErrors != nullptr ) {
        CFIndex n = CFDictionaryGetCount(kextErrors);
        std::vector<const void*> keys(n), values(n);
        CFDictionaryGetKeysAndValues(kextErrors, keys.data(), values.data());
        for ( CFIndex i = 0; i < n; ++i ) {
            CFArrayRef list = (CFArrayRef)values[i];
            for ( CFIndex j = 0; j < CFArrayGetCount(list); ++j )
                fprintf(stderr, "vphone-kcbuild: %s: %s\n", cstr((CFTypeRef)keys[i]).c_str(), cstr(CFArrayGetValueAtIndex(list, j)).c_str());
        }
    }
}

std::string absolute(const std::string& p) {
    char buf[PATH_MAX];
    if ( realpath(p.c_str(), buf) == nullptr )
        die("no such path %s", p.c_str());
    return buf;
}

} // namespace

int main(int argc, const char* argv[]) {
    if ( argc < 2 || strcmp(argv[1], "create") != 0 )
        die("usage: vphone-kcbuild create -a arm64e -n boot -s all -x -R VOLUME -k KERNEL -r REPOSITORY -b ID... -B OUTPUT");
    std::string arch = "arm64e", kind = "boot", strip = "none", volume, kernel, output, codelessRoot, kmBuild = "KernelManagement_host-463.100.7";
    std::vector<std::string> repositories, ids;
    bool explicitOnly = false, verbose = false;
    for ( int i = 2; i < argc; ++i ) {
        std::string a = argv[i];
        auto value = [&]() -> std::string {
            if ( i + 1 >= argc )
                die("%s needs a value", a.c_str());
            return argv[++i];
        };
        if ( a == "-a" || a == "--arch" ) arch = value();
        else if ( a == "-n" || a == "--new" ) kind = value();
        else if ( a == "-s" || a == "--strip" ) strip = value();
        else if ( a == "-x" || a == "--explicit-only" ) explicitOnly = true;
        else if ( a == "-z" || a == "-v" || a == "--verbose" ) verbose = verbose || a != "-z";
        else if ( a == "-R" || a == "--volume-root" ) volume = value();
        else if ( a == "-k" || a == "--kernel" ) kernel = value();
        else if ( a == "-r" || a == "--repository" ) repositories.push_back(value());
        else if ( a == "-b" || a == "--bundle-identifier" ) ids.push_back(value());
        else if ( a == "-B" || a == "--boot-path" ) output = value();
        else if ( a == "--km-build-version" ) kmBuild = value();
        else if ( a == "--codeless-root" ) codelessRoot = value();
        else if ( a == "--compress" || a == "--img4-encode" || a == "--split-ro-rx-tags" ) {}
        else die("unknown option %s", a.c_str());
    }
    if ( kind != "boot" )
        die("only boot collections (-n boot), not %s", kind.c_str());
    if ( volume.empty() || kernel.empty() || output.empty() )
        die("-R, -k and -B are required");
    volume = absolute(volume);
    // kmutil's -B is relative to the volume root
    if ( output[0] == '/' )
        output = volume + output;

    std::map<std::string, Bundle> bundles;
    for ( const std::string& r : repositories )
        scan(absolute(r), true, arch.c_str(), bundles);

    StripMode stripMode = strip == "all" ? stripAll : strip == "allkexts" ? stripAllKexts : stripNone;
    CFStringRef archRef = str(arch);
    BuildOptions_v1 options = { 1, baseKC, stripMode, archRef, verbose };
    KernelCollectionBuilder* kcb = createKernelCollectionBuilder(&options);

    std::string kernelPath = absolute(kernel);
    File k = mapFile(kernelPath);
    CFStringRef kp = str(kernelPath);
    CFDataRef kd = CFDataCreateWithBytesNoCopy(kCFAllocatorDefault, k.bytes, (CFIndex)k.size, kCFAllocatorNull);
    if ( !addKernelFile(kcb, kp, kd) ) {
        builderErrors(kcb, "kernel");
        return 1;
    }

    std::vector<std::string> queue = ids;
    std::map<std::string, bool> done;
    for ( size_t q = 0; q < queue.size(); ++q ) {
        const std::string id = queue[q];
        if ( done[id] )
            continue;
        done[id] = true;
        auto it = bundles.find(id);
        if ( it == bundles.end() ) {
            fprintf(stderr, "vphone-kcbuild: no bundle %s in the repositories\n", id.c_str());
            return 1;
        }
        const Bundle& b = it->second;
        bool kpi = CFDictionaryGetValue(b.info, CFSTR("OSKernelResource")) == kCFBooleanTrue;
        // A KPI pseudo-kext goes in codeless, but its Info.plist still records its executable's UUID
        File exe, uuidSource;
        if ( !b.executablePath.empty() )
            uuidSource = mapFile(b.executablePath);
        if ( !kpi )
            exe = uuidSource;
        std::vector<std::string> deps = closure(b, bundles, arch.c_str());
        CFMutableArrayRef depsRef = CFArrayCreateMutable(kCFAllocatorDefault, 0, &kCFTypeArrayCallBacks);
        for ( const std::string& dep : deps ) {
            CFStringRef s = str(dep);
            CFArrayAppendValue(depsRef, s);
            CFRelease(s);
            if ( !explicitOnly )
                queue.push_back(dep);
        }
        if ( b.path.compare(0, volume.size(), volume) != 0 )
            die("%s is outside the volume %s", b.path.c_str(), volume.c_str());
        CFStringRef bundlePath = str(b.path.substr(volume.size()));
        CFStringRef bundleID = str(id);
        CFStringRef kextPath = exe.bytes ? str(b.executablePath) : nullptr;
        CFDataRef kextData = exe.bytes ? CFDataCreateWithBytesNoCopy(kCFAllocatorDefault, exe.bytes, (CFIndex)exe.size, kCFAllocatorNull) : nullptr;
        KextFileData_v1 file = { 1, kextPath, kextData, depsRef, bundleID, bundlePath, kmutilInfo(b, uuidSource, kpi, volume, codelessRoot), binaryStripNone };
        if ( !addKextDataFile(kcb, &file) ) {
            builderErrors(kcb, id.c_str());
            return 1;
        }
    }

    CFMutableDictionaryRef extra = CFDictionaryCreateMutable(kCFAllocatorDefault, 0, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    CFStringRef km = str(kmBuild);
    CFDictionarySetValue(extra, CFSTR("KMBuildVersion"), km);
    int32_t one = 1;
    CFNumberRef oneRef = CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &one);
    CFDictionarySetValue(extra, CFSTR("ManagerVersion"), oneRef);
    CFDictionarySetValue(extra, CFSTR("OSPrelinkInfoContainsUUIDs"), kCFBooleanTrue);
    if ( !addPrelinkInfo(kcb, extra) ) {
        builderErrors(kcb, "prelink info");
        return 1;
    }

    bool ok = runKernelCollectionBuilder(kcb);
    builderErrors(kcb, "build");
    if ( !ok )
        return 1;
    uint64_t count = 0;
    const CollectionFileResult_v1* const* results = getCollectionFileResults(kcb, &count);
    for ( uint64_t i = 0; i < count; ++i ) {
        if ( results[i]->fileKind != baseKC )
            continue;
        CFDataRef data = results[i]->data;
        FILE* f = fopen(output.c_str(), "wb");
        if ( f == nullptr || fwrite(CFDataGetBytePtr(data), 1, (size_t)CFDataGetLength(data), f) != (size_t)CFDataGetLength(data) || fclose(f) != 0 )
            die("cannot write %s", output.c_str());
        fprintf(stderr, "vphone-kcbuild: wrote %s (%ld bytes)\n", output.c_str(), (long)CFDataGetLength(data));
        return 0;
    }
    die("the builder produced no boot collection");
}
