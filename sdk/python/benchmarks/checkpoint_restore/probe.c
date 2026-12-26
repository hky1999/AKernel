// SPDX-License-Identifier: Apache-2.0
// Deterministic probe5 data generator for the file-based SDK benchmark.
// 256 MiB RAM + 32 MiB file, two 4 KiB edits and a per-child XOR patch.
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <openssl/evp.h>
#include <openssl/sha.h>
#include <sys/random.h>
#include <unistd.h>
static inline uint32_t xorshift32(uint32_t x) {
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    return x;
}

static void fill_page(uint8_t page[4096], uint32_t base_seed, size_t page_idx, size_t total_pages) {
    size_t p50 = (total_pages * 50) / 100;
    size_t p80 = (total_pages * 80) / 100;
    uint32_t s = base_seed ^ (uint32_t)(page_idx * 2654435761u + 1u);
    if (s == 0) s = 1;

    if (page_idx < p50) {
        /* 50%: Structured JSON-like records (compressible ~5:1 under LZ4) */
        size_t pos = 0;
        for (int rec = 0; rec < 30 && pos < 4096; rec++) {
            s = xorshift32(s);
            char line[160];
            int n = snprintf(line, sizeof(line),
                "{\"tenant\":\"akcr-bench\",\"page\":\"%06zu\",\"rec\":\"%02d\",\"status\":\"active\","
                "\"service\":\"agent-sandbox\",\"val\":\"%08x\",\"pad\":\"aaaaaaaaaaaa\"}\n",
                page_idx, rec, s);
            if (n <= 0) break;
            size_t copy = (size_t)n;
            if (pos + copy > 4096) copy = 4096 - pos;
            memcpy(page + pos, line, copy);
            pos += copy;
        }
        if (pos < 4096) memset(page + pos, ' ', 4096 - pos);
    } else if (page_idx < p80) {
        /* 30%: High-entropy binary stream (incompressible ~1:1 under LZ4) */
        uint32_t *w = (uint32_t *)page;
        for (int i = 0; i < 1024; i++) {
            s = xorshift32(s);
            w[i] = s;
        }
    } else {
        /* 20%: Sparse arena page (64 B structured header + 4032 B zero tail) */
        memset(page, 0, 4096);
        s = xorshift32(s);
        snprintf((char *)page, 64, "SPARSE_ARENA_HDR page=\"%06zu\" seed=%08x magic=AKCR", page_idx, s);
    }
}

static void fill_patch_page(uint8_t page[4096], uint32_t patch_seed) {
    uint32_t s = patch_seed ? patch_seed : 1;
    uint32_t *w = (uint32_t *)page;
    for (int i = 0; i < 1024; i++) {
        s = xorshift32(s);
        w[i] = s;
    }
}


#define MIB (1U << 20)
#define RAM_BYTES (256 * MIB)
#define FILE_BYTES (32 * MIB)

static void fail(const char *where) {
    perror(where);
    exit(1);
}

static void write_page(int fd, const void *p, off_t off) {
    if (pwrite(fd, p, 4096, off) != 4096) fail("pwrite");
}

static void digest(FILE *out, const void *p, size_t len) {
    unsigned char sum[SHA256_DIGEST_LENGTH];
    if (!SHA256(p, len, sum)) fail("sha256");
    for (size_t i = 0; i < sizeof(sum); i++) fprintf(out, "%02x", sum[i]);
}

static void digest_file(FILE *out, int fd) {
    unsigned char buf[64 * 1024], sum[SHA256_DIGEST_LENGTH];
    unsigned int size;
    EVP_MD_CTX *ctx = EVP_MD_CTX_new();
    if (!ctx || !EVP_DigestInit_ex(ctx, EVP_sha256(), NULL)) fail("digest init");
    for (off_t off = 0; off < FILE_BYTES; off += sizeof(buf)) {
        if (pread(fd, buf, sizeof(buf), off) != sizeof(buf)) fail("pread");
        if (!EVP_DigestUpdate(ctx, buf, sizeof(buf))) fail("digest update");
    }
    if (!EVP_DigestFinal_ex(ctx, sum, &size) || size != sizeof(sum)) fail("digest");
    EVP_MD_CTX_free(ctx);
    for (size_t i = 0; i < size; i++) fprintf(out, "%02x", sum[i]);
}

static void patch(unsigned char *mem, int disk, unsigned command) {
    unsigned char page[4096];
    if (command == 1 || command == 2) {
        size_t off = command * 17 * 4096;
        fill_patch_page(mem + off, 200000 + command * 1000);
        fill_patch_page(page, 100000 + command * 1000);
        write_page(disk, page, off);
    } else if (command >= 10 && command <= 109) {
        for (size_t i = 0; i < 32 * MIB; i++) mem[64 * MIB + i] ^= command;
        for (unsigned i = 0; i < 256; i++) {
            fill_patch_page(page, 300000 + command * 1000 + i);
            write_page(disk, page, 8 * MIB + i * 4096);
        }
    } else {
        exit(2);
    }
    if (fsync(disk)) fail("fsync");
}

int main(void) {
    // The driver creates an empty private working directory per sandbox.
    unsigned char *mem = mmap(NULL, RAM_BYTES, PROT_READ | PROT_WRITE,
                              MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (mem == MAP_FAILED) fail("mmap");
    int disk = open("value", O_RDWR | O_CREAT | O_EXCL, 0600);
    if (disk == -1) fail("open");
    unsigned char page[4096];
    for (unsigned i = 0; i < FILE_BYTES / 4096; i++) {
        fill_page(page, 17, i, FILE_BYTES / 4096);
        write_page(disk, page, i * 4096);
    }
    if (fsync(disk)) fail("fsync");
    for (unsigned i = 0; i < RAM_BYTES / 4096; i++)
        fill_page(mem + i * 4096, 29, i, RAM_BYTES / 4096);

    // Only the live process holds this value. A cold start must not pass.
    uint64_t marker;
    if (getrandom(&marker, sizeof(marker), 0) != sizeof(marker)) fail("getrandom");
    for (;;) {
        FILE *input = fopen("ask", "r");
        if (!input) {
            usleep(1000);
            continue;
        }
        unsigned command;
        if (fscanf(input, "%u", &command) != 1) return 2;
        if (fclose(input) || unlink("ask")) fail("request");
        if (command != 0 && command != 5) patch(mem, disk, command);
        FILE *out = fopen("pending", "wx");
        if (!out) fail("response");
        fprintf(out, "%016llx ", (unsigned long long)marker);
        if (command == 5) {
            digest(out, mem + 48923 * 4096, 4096);
        } else {
            digest(out, mem, RAM_BYTES);
            fputc(' ', out);
            digest_file(out, disk);
        }
        if (fclose(out) || rename("pending", "res")) fail("publish response");
    }
}
