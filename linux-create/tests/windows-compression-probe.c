#include <stdio.h>
#include <string.h>

#include "compression.h"

static uint8_t source[65536];
static uint8_t encoded[sizeof(source) + 512];
static uint8_t decoded[sizeof(source) + 1];

static int test_codec(compression_algorithm codec)
{
    size_t length = compression_encode_buffer(encoded, sizeof(encoded), source,
                                               sizeof(source), NULL, codec);
    if (length == 0 || length >= sizeof(source) ||
        compression_decode_buffer(decoded, sizeof(decoded), encoded, length,
                                  NULL, codec) != sizeof(source) ||
        memcmp(decoded, source, sizeof(source)) != 0) {
        return 0;
    }
    if (codec == COMPRESSION_LZFSE) {
        return 1;
    }

    memset(decoded, 0, sizeof(decoded));
    compression_stream stream = {
        .dst_ptr = decoded, .dst_size = sizeof(decoded),
        .src_ptr = encoded, .src_size = length,
    };
    if (compression_stream_init(&stream, COMPRESSION_STREAM_DECODE, codec) !=
        COMPRESSION_STATUS_OK) {
        return 0;
    }
    compression_status status = compression_stream_process(&stream,
                                                           COMPRESSION_STREAM_FINALIZE);
    compression_stream_destroy(&stream);
    return status == COMPRESSION_STATUS_END && stream.src_size == 0 &&
           stream.dst_size == 1 && memcmp(decoded, source, sizeof(source)) == 0;
}

int main(void)
{
    for (size_t i = 0; i < sizeof(source); ++i) {
        source[i] = (uint8_t)(i / 128 + i % 23);
    }
    const compression_algorithm codecs[] = {
        COMPRESSION_LZFSE, COMPRESSION_LZMA, COMPRESSION_ZLIB,
    };
    for (size_t i = 0; i < sizeof(codecs) / sizeof(codecs[0]); ++i) {
        if (!test_codec(codecs[i])) {
            fprintf(stderr, "codec %#x failed round-trip\n", (unsigned)codecs[i]);
            return 1;
        }
        printf("codec %#x round-trip passed\n", (unsigned)codecs[i]);
    }
    return 0;
}
