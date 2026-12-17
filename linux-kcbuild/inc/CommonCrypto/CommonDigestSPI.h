#pragma once
// SPDX-License-Identifier: GPL-3.0-or-later
// x86sim's one-shot CCDigest, plus the streaming SPI AppCacheBuilder::generateUUID uses (SHA-256 only)
#include_next <CommonCrypto/CommonDigestSPI.h>
#include <stdlib.h>
typedef struct CCDigestCtx { CCDigestAlgorithm alg; CC_SHA256_CTX sha256; } *CCDigestRef;
static inline size_t CCDigestGetOutputSize(CCDigestAlgorithm alg) { return alg == kCCDigestSHA256 ? 32 : 0; }
static inline CCDigestRef CCDigestCreate(CCDigestAlgorithm alg) {
    if (alg != kCCDigestSHA256) return NULL;
    CCDigestRef r = (CCDigestRef)calloc(1, sizeof(*r)); r->alg = alg; CC_SHA256_Init(&r->sha256); return r;
}
static inline int CCDigestUpdate(CCDigestRef r, const void *d, size_t n) {
    if (!r) return -1;
    while (n) { CC_LONG c = n > 0x40000000 ? 0x40000000 : (CC_LONG)n; CC_SHA256_Update(&r->sha256, d, c); d = (const char *)d + c; n -= c; }
    return 0;
}
static inline int CCDigestFinal(CCDigestRef r, void *out) { if (!r) return -1; CC_SHA256_Final((unsigned char *)out, &r->sha256); return 0; }
static inline void CCDigestDestroy(CCDigestRef r) { free(r); }
