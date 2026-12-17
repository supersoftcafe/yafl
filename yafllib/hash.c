
#include "yafl.h"
#include <string.h>


EXPORT int32_t float64_hash(double f) {
    // -0.0 == +0.0 but their bits differ; normalise to +0.0 so equal floats hash equal.
    if (f == 0.0) f = 0.0;
    uint64_t bits;
    memcpy(&bits, &f, sizeof(bits));
    // XOR-fold to 32 bits
    uint32_t h = (uint32_t)(bits ^ (bits >> 32));
    return (int32_t)(h & 0x7fffffffu);
}


EXPORT int32_t float32_hash(float f) {
    if (f == 0.0f) f = 0.0f;  // collapse -0.0 / +0.0 — see float64_hash
    uint32_t bits;
    memcpy(&bits, &f, sizeof(bits));
    return (int32_t)(bits & 0x7fffffffu);
}

// ── the [hashed] slot ────────────────────────────────────────────────────────
// A `[hashed]` enum's every leaf carries a hidden int32 `$hash` slot placed
// DIRECTLY AFTER the vtable pointer — a fixed offset shared by all [hashed]
// types, which is what lets these two functions exist once instead of per
// type. 0 means "not yet computed"; a computed 0 is stored and returned as 1,
// deterministically (the same reservation str_hash documents).
//
// The store is a plain racy write, and that is deliberate: the value is a
// deterministic function of immutable content, so two threads racing write
// the same word, and a write lost to a concurrent compaction move just means
// a later recompute. No CAS, no write barrier (scalar), and NOT [mutable] —
// pinning every hashed object from compaction would cost far more than the
// occasional recompute.
int32_t yafl_hash_peek(object_t* v) {
    return *(int32_t*)((char*)v + sizeof(vtable_t*));
}

int32_t yafl_hash_store(object_t* v, int32_t h) {
    if (h == 0) h = 1;
    *(int32_t*)((char*)v + sizeof(vtable_t*)) = h;
    return h;
}


// ── MD5 (RFC 1321), for the compiler's names ─────────────────────────────────
// The YAFL compiler names every declaration `name@hash6`: six alphanumerics of
// the base64 of the MD5 of "file:line:column", as the Python compiler takes
// them from hashlib. It mints thousands per compile, so the digest and its
// base64 are here; the compiler filters the alphanumerics itself (#235).

static const uint32_t md5_sines[64] = {
    0xd76aa478, 0xe8c7b756, 0x242070db, 0xc1bdceee, 0xf57c0faf, 0x4787c62a, 0xa8304613, 0xfd469501,
    0x698098d8, 0x8b44f7af, 0xffff5bb1, 0x895cd7be, 0x6b901122, 0xfd987193, 0xa679438e, 0x49b40821,
    0xf61e2562, 0xc040b340, 0x265e5a51, 0xe9b6c7aa, 0xd62f105d, 0x02441453, 0xd8a1e681, 0xe7d3fbc8,
    0x21e1cde6, 0xc33707d6, 0xf4d50d87, 0x455a14ed, 0xa9e3e905, 0xfcefa3f8, 0x676f02d9, 0x8d2a4c8a,
    0xfffa3942, 0x8771f681, 0x6d9d6122, 0xfde5380c, 0xa4beea44, 0x4bdecfa9, 0xf6bb4b60, 0xbebfbc70,
    0x289b7ec6, 0xeaa127fa, 0xd4ef3085, 0x04881d05, 0xd9d4d039, 0xe6db99e5, 0x1fa27cf8, 0xc4ac5665,
    0xf4292244, 0x432aff97, 0xab9423a7, 0xfc93a039, 0x655b59c3, 0x8f0ccc92, 0xffeff47d, 0x85845dd1,
    0x6fa87e4f, 0xfe2ce6e0, 0xa3014314, 0x4e0811a1, 0xf7537e82, 0xbd3af235, 0x2ad7d2bb, 0xeb86d391,
};

static const uint8_t md5_shifts[64] = {
    7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
    5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
    4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
    6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
};

// One 64-byte block into the state.
static void md5_block(uint32_t state[4], const uint8_t block[64]) {
    uint32_t words[16];
    for (int index = 0; index < 16; index++)
        words[index] = (uint32_t)block[index * 4] | (uint32_t)block[index * 4 + 1] << 8
                     | (uint32_t)block[index * 4 + 2] << 16 | (uint32_t)block[index * 4 + 3] << 24;
    // RFC 1321's A, B, C and D.
    uint32_t first = state[0], second = state[1], third = state[2], fourth = state[3];
    for (int round = 0; round < 64; round++) {
        uint32_t mixed;
        int word;
        if (round < 16)      { mixed = (second & third) | (~second & fourth); word = round; }
        else if (round < 32) { mixed = (fourth & second) | (~fourth & third); word = (5 * round + 1) % 16; }
        else if (round < 48) { mixed = second ^ third ^ fourth;               word = (3 * round + 5) % 16; }
        else                 { mixed = third ^ (second | ~fourth);            word = (7 * round) % 16; }
        uint32_t sum = first + mixed + md5_sines[round] + words[word];
        first = fourth;
        fourth = third;
        third = second;
        second = second + (sum << md5_shifts[round] | sum >> (32 - md5_shifts[round]));
    }
    state[0] += first;
    state[1] += second;
    state[2] += third;
    state[3] += fourth;
}

// Standard base64, with padding, of the MD5 digest of `message`'s bytes: 24
// characters.
EXPORT str_t hash_md5_base64(object_t* self, str_t message) {
    (void)self;
    static const char alphabet[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    int32_t length = str_length(message);
    uint32_t state[4] = { 0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476 };
    uint8_t block[64];
    int32_t done = 0;
    for (; length - done >= 64; done += 64) {
        str_copy_range(message, done, 64, block);
        md5_block(state, block);
    }
    // The last bytes, 0x80, zeros, and the length in bits, little-endian: in
    // one block when they fit, else in two.
    int32_t left = length - done;
    str_copy_range(message, done, left, block);
    block[left] = 0x80;
    memset(block + left + 1, 0, (size_t)(63 - left));
    if (left >= 56) {
        md5_block(state, block);
        memset(block, 0, 56);
    }
    uint64_t bits = (uint64_t)length * 8;
    for (int index = 0; index < 8; index++)
        block[56 + index] = (uint8_t)(bits >> (8 * index));
    md5_block(state, block);

    uint8_t digest[18] = { 0 };   // two zero bytes past the end for the last group
    for (int index = 0; index < 16; index++)
        digest[index] = (uint8_t)(state[index / 4] >> (8 * (index % 4)));
    char text[24];
    for (int group = 0; group < 6; group++) {
        uint32_t triple = (uint32_t)digest[group * 3] << 16 | (uint32_t)digest[group * 3 + 1] << 8
                        | (uint32_t)digest[group * 3 + 2];
        text[group * 4] = alphabet[triple >> 18 & 63];
        text[group * 4 + 1] = alphabet[triple >> 12 & 63];
        text[group * 4 + 2] = alphabet[triple >> 6 & 63];
        text[group * 4 + 3] = alphabet[triple & 63];
    }
    text[22] = '=';   // 16 bytes are five whole groups and one byte over
    text[23] = '=';
    return str_from_bytes((const uint8_t*)text, 24);
}
