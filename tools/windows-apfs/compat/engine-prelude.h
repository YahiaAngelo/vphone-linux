/*
 * Force-included into winapfs' kshim and linux-apfs-rw sources for the CLANG64 build.
 *  - kshim.h declares current_time(struct inode *) before any file-scope struct inode,
 *    which MSVC accepts but clang scopes to the prototype; declare the tag first.
 *  - kshim.h calls MSVC intrinsics (__popcnt64, _BitScan*, _ReadWriteBarrier) and
 *    expects <intrin.h> to come with <Windows.h> as it does under MSVC.
 *  - kshim.h defines __packed away, and apfs.h packs apfs_raw.h's on-disk structs with
 *    #pragma pack only #ifdef _MSC_VER. Include apfs_raw.h here, packed the same way, so
 *    its include guard makes every later include use these layouts.
 */
struct inode;
#include <intrin.h>
#include <linux/types.h>
#include <linux/uuid.h>
#pragma pack(push, 1)
#include <apfs_raw.h>
#pragma pack(pop)

_Static_assert(sizeof(struct apfs_obj_phys) == 32, "apfs_obj_phys layout");
_Static_assert(sizeof(struct apfs_key_header) == 8, "apfs_key_header layout");
_Static_assert(sizeof(struct apfs_drec_hashed_key) == 12, "apfs_drec_hashed_key layout");
_Static_assert(sizeof(struct apfs_btree_node_phys) == 56, "apfs_btree_node_phys layout");
