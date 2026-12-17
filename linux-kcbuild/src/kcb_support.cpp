// SPDX-License-Identifier: GPL-3.0-or-later
// Linux build of dyld's kernel collection builder: what this source subset leaves undefined
#include <stdlib.h>
#include <span>
#include "ChainedFixups.h"
namespace mach_o {
// The base PointerFormat's writer: every format the kernel collection builder writes overrides it
void ChainedFixups::PointerFormat::writeChainEntry(const Fixup&, const void*, uint64_t, std::span<const MappedSegment*>) const { abort(); }
}
