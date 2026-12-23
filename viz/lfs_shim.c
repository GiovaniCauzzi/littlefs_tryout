/*
 * lfs_shim.c - thin C wrapper that exposes the real littlefs (external/littlefs)
 * to the Python visualizer through ctypes.
 *
 * - Owns an emulated NOR flash buffer with the same semantics as main.c:
 *   erase sets a block to 0xFF, prog can only clear bits (flash &= data).
 * - Every block-device operation is reported to an optional trace callback,
 *   so Python can record and replay exactly what littlefs did to the flash.
 *   Consecutive reads of the same block are merged into one trace record to
 *   keep the volume manageable (littlefs reads a lot, in cache_size chunks).
 * - LFS_ASSERT is redirected (see shim_hooks.h) to longjmp back here, so a
 *   misuse returns SHIM_ERR_ASSERT instead of aborting the Python process.
 *
 * Build (done automatically by lfs_native.py):
 *   gcc -O2 -shared -static-libgcc -include viz/shim_hooks.h -Iexternal/littlefs
 *       viz/lfs_shim.c external/littlefs/lfs.c external/littlefs/lfs_util.c
 *       -o viz/build/lfs_shim.dll
 */
#include <setjmp.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "lfs.h"

#ifdef _WIN32
#define EXPORT __declspec(dllexport)
#else
#define EXPORT __attribute__((visibility("default")))
#endif

#define SHIM_ERR_ASSERT (-1000) /* littlefs assertion fired, state reset   */
#define SHIM_ERR_STATE  (-1001) /* call not valid in the current state      */

enum { OP_READ = 0, OP_PROG = 1, OP_ERASE = 2, OP_SYNC = 3 };

enum {
    ST_READ_OPS,
    ST_READ_BYTES,
    ST_PROG_OPS,
    ST_PROG_BYTES,
    ST_ERASE_OPS,
    ST_SYNC_OPS,
    ST_BAD_PROG_BYTES, /* prog tried to flip a 0 bit back to 1 */
    ST_COUNT
};

typedef void (*shim_trace_fn)(int op, uint32_t block, uint32_t off,
                              uint32_t size, uint32_t count, uint32_t bytes,
                              const uint8_t *data);
typedef void (*shim_log_fn)(int level, const char *msg);
typedef void (*shim_dirent_fn)(const char *name, int type, uint32_t size);

/* ---- state -------------------------------------------------------------- */

static struct lfs_config g_cfg;
static lfs_t g_lfs;
static lfs_file_t g_file;
static int g_mounted;
static int g_file_open;

static uint8_t *g_flash;
static uint32_t *g_erase_counts;
static uint64_t g_stats[ST_COUNT];

static shim_trace_fn g_trace;
static shim_log_fn g_log;

static jmp_buf g_jmp;
static volatile int g_armed;
static char g_assert_msg[512];

static struct {
    int pending;
    uint32_t block, lo, hi, count, bytes;
} g_rd;

/* ---- trace helpers ------------------------------------------------------ */

static void trace_flush_read(void) {
    if (g_rd.pending) {
        g_rd.pending = 0;
        if (g_trace) {
            g_trace(OP_READ, g_rd.block, g_rd.lo, g_rd.hi - g_rd.lo,
                    g_rd.count, g_rd.bytes, NULL);
        }
    }
}

static const char *basename_of(const char *path) {
    const char *a = strrchr(path, '/');
    const char *b = strrchr(path, '\\');
    const char *p = a > b ? a : b;
    return p ? p + 1 : path;
}

void shim_log(int level, const char *file, int line, const char *fmt, ...) {
    char msg[600];
    int n = snprintf(msg, sizeof(msg), "%s:%d: ", basename_of(file), line);
    if (n < 0) {
        n = 0;
    }
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(msg + n, sizeof(msg) - (size_t)n, fmt, ap);
    va_end(ap);
    if (g_log) {
        g_log(level, msg);
    } else {
        fprintf(stderr, "%s\n", msg);
    }
}

void shim_assert_fail(const char *expr, const char *file, int line) {
    snprintf(g_assert_msg, sizeof(g_assert_msg), "%s:%d: assertion failed: %s",
             basename_of(file), line, expr);
    if (g_log) {
        g_log(4, g_assert_msg);
    }
    if (g_armed) {
        g_armed = 0;
        longjmp(g_jmp, 1);
    }
    abort();
}

/*
 * Every exported call into littlefs is bracketed by GUARD_BEGIN/GUARD_END.
 * If an assertion fires we land back in the setjmp branch: the littlefs state
 * can no longer be trusted, so we forget about the mount and open file.
 */
#define GUARD_BEGIN()                  \
    if (setjmp(g_jmp) != 0) {          \
        g_armed = 0;                   \
        trace_flush_read();            \
        g_mounted = 0;                 \
        g_file_open = 0;               \
        return SHIM_ERR_ASSERT;        \
    }                                  \
    g_armed = 1

#define GUARD_END()        \
    do {                   \
        g_armed = 0;       \
        trace_flush_read(); \
    } while (0)

/* ---- block device ------------------------------------------------------- */

static int bd_check(lfs_block_t block, lfs_off_t off, lfs_size_t size) {
    if (block >= g_cfg.block_count || off + size > g_cfg.block_size) {
        shim_log(3, __FILE__, __LINE__,
                 "block device access out of range: block %u off %u size %u",
                 (unsigned)block, (unsigned)off, (unsigned)size);
        return LFS_ERR_IO;
    }
    return 0;
}

static int bd_read(const struct lfs_config *c, lfs_block_t block,
                   lfs_off_t off, void *buffer, lfs_size_t size) {
    int err = bd_check(block, off, size);
    if (err) {
        return err;
    }
    memcpy(buffer, g_flash + (size_t)block * c->block_size + off, size);
    g_stats[ST_READ_OPS]++;
    g_stats[ST_READ_BYTES] += size;

    if (g_trace) {
        if (g_rd.pending && g_rd.block == block) {
            if (off < g_rd.lo) {
                g_rd.lo = off;
            }
            if (off + size > g_rd.hi) {
                g_rd.hi = off + size;
            }
            g_rd.count++;
            g_rd.bytes += size;
        } else {
            trace_flush_read();
            g_rd.pending = 1;
            g_rd.block = block;
            g_rd.lo = off;
            g_rd.hi = off + size;
            g_rd.count = 1;
            g_rd.bytes = size;
        }
    }
    return 0;
}

static int bd_prog(const struct lfs_config *c, lfs_block_t block,
                   lfs_off_t off, const void *buffer, lfs_size_t size) {
    int err = bd_check(block, off, size);
    if (err) {
        return err;
    }
    uint8_t *p = g_flash + (size_t)block * c->block_size + off;
    const uint8_t *b = (const uint8_t *)buffer;
    for (lfs_size_t i = 0; i < size; i++) {
        if ((p[i] & b[i]) != b[i]) {
            g_stats[ST_BAD_PROG_BYTES]++;
        }
        p[i] &= b[i]; /* NOR flash: programming can only clear bits */
    }
    g_stats[ST_PROG_OPS]++;
    g_stats[ST_PROG_BYTES] += size;

    trace_flush_read();
    if (g_trace) {
        g_trace(OP_PROG, block, off, size, 1, size, b);
    }
    return 0;
}

static int bd_erase(const struct lfs_config *c, lfs_block_t block) {
    int err = bd_check(block, 0, 0);
    if (err) {
        return err;
    }
    memset(g_flash + (size_t)block * c->block_size, 0xFF, c->block_size);
    g_erase_counts[block]++;
    g_stats[ST_ERASE_OPS]++;

    trace_flush_read();
    if (g_trace) {
        g_trace(OP_ERASE, block, 0, c->block_size, 1, c->block_size, NULL);
    }
    return 0;
}

static int bd_sync(const struct lfs_config *c) {
    (void)c;
    g_stats[ST_SYNC_OPS]++;
    trace_flush_read();
    if (g_trace) {
        g_trace(OP_SYNC, 0, 0, 0, 1, 0, NULL);
    }
    return 0;
}

/* ---- device / configuration -------------------------------------------- */

EXPORT uint32_t shim_lfs_version(void) { return LFS_VERSION; }
EXPORT uint32_t shim_lfs_disk_version(void) { return LFS_DISK_VERSION; }
EXPORT const char *shim_last_assert(void) { return g_assert_msg; }

EXPORT void shim_set_trace(shim_trace_fn fn) {
    trace_flush_read();
    g_trace = fn;
}

EXPORT void shim_set_log(shim_log_fn fn) { g_log = fn; }

static void forget_mount(void) {
    if (g_mounted) {
        if (g_file_open) {
            lfs_file_close(&g_lfs, &g_file);
        }
        lfs_unmount(&g_lfs);
    }
    g_mounted = 0;
    g_file_open = 0;
}

/*
 * (Re)configure the device. Changing the geometry allocates a fresh, fully
 * erased flash; otherwise the flash contents and wear counters are kept.
 * inline_max: 0 = littlefs default, 0xFFFFFFFF = disable inline files.
 */
EXPORT int shim_configure(uint32_t read_size, uint32_t prog_size,
                          uint32_t block_size, uint32_t block_count,
                          uint32_t cache_size, uint32_t lookahead_size,
                          int32_t block_cycles, uint32_t inline_max,
                          uint32_t compact_thresh, uint32_t metadata_max) {
    if (block_size == 0 || block_count == 0) {
        return LFS_ERR_INVAL;
    }
    GUARD_BEGIN();
    forget_mount();
    GUARD_END();

    int new_geometry = !g_flash || block_size != g_cfg.block_size ||
                       block_count != g_cfg.block_count;
    if (new_geometry) {
        free(g_flash);
        free(g_erase_counts);
        g_flash = malloc((size_t)block_size * block_count);
        g_erase_counts = calloc(block_count, sizeof(uint32_t));
        if (!g_flash || !g_erase_counts) {
            free(g_flash);
            free(g_erase_counts);
            g_flash = NULL;
            g_erase_counts = NULL;
            return LFS_ERR_NOMEM;
        }
        memset(g_flash, 0xFF, (size_t)block_size * block_count);
    }

    memset(&g_cfg, 0, sizeof(g_cfg));
    g_cfg.read = bd_read;
    g_cfg.prog = bd_prog;
    g_cfg.erase = bd_erase;
    g_cfg.sync = bd_sync;
    g_cfg.read_size = read_size;
    g_cfg.prog_size = prog_size;
    g_cfg.block_size = block_size;
    g_cfg.block_count = block_count;
    g_cfg.cache_size = cache_size;
    g_cfg.lookahead_size = lookahead_size;
    g_cfg.block_cycles = block_cycles;
    g_cfg.inline_max = inline_max;
    g_cfg.compact_thresh = compact_thresh;
    g_cfg.metadata_max = metadata_max;
    memset(g_stats, 0, sizeof(g_stats));
    return 0;
}

EXPORT uint8_t *shim_flash_ptr(void) { return g_flash; }
EXPORT uint32_t *shim_erase_counts_ptr(void) { return g_erase_counts; }

EXPORT void shim_get_stats(uint64_t *out) {
    memcpy(out, g_stats, sizeof(g_stats));
}

EXPORT void shim_reset_wear(void) {
    if (g_erase_counts) {
        memset(g_erase_counts, 0, g_cfg.block_count * sizeof(uint32_t));
    }
    memset(g_stats, 0, sizeof(g_stats));
}

EXPORT int shim_is_mounted(void) { return g_mounted; }
EXPORT int shim_file_is_open(void) { return g_file_open; }

/* ---- filesystem --------------------------------------------------------- */

EXPORT int shim_format(void) {
    if (!g_flash) {
        return SHIM_ERR_STATE;
    }
    GUARD_BEGIN();
    forget_mount();
    int err = lfs_format(&g_lfs, &g_cfg);
    GUARD_END();
    return err;
}

EXPORT int shim_mount(void) {
    if (!g_flash || g_mounted) {
        return SHIM_ERR_STATE;
    }
    GUARD_BEGIN();
    int err = lfs_mount(&g_lfs, &g_cfg);
    GUARD_END();
    g_mounted = (err == 0);
    return err;
}

EXPORT int shim_unmount(void) {
    if (!g_mounted) {
        return SHIM_ERR_STATE;
    }
    GUARD_BEGIN();
    int err = 0;
    if (g_file_open) {
        err = lfs_file_close(&g_lfs, &g_file);
        g_file_open = 0;
    }
    int err2 = lfs_unmount(&g_lfs);
    GUARD_END();
    g_mounted = 0;
    return err ? err : err2;
}

/* Abandon the mount without writing anything (simulates a power cut). */
EXPORT void shim_drop_mount(void) {
    if (g_mounted) {
        /* lfs_unmount only frees RAM buffers, it never touches the flash */
        g_file_open = 0;
        lfs_unmount(&g_lfs);
    }
    g_mounted = 0;
    g_file_open = 0;
}

#define REQUIRE_MOUNTED()       \
    if (!g_mounted) {           \
        return SHIM_ERR_STATE;  \
    }

EXPORT int shim_mkdir(const char *path) {
    REQUIRE_MOUNTED();
    GUARD_BEGIN();
    int err = lfs_mkdir(&g_lfs, path);
    GUARD_END();
    return err;
}

EXPORT int shim_remove(const char *path) {
    REQUIRE_MOUNTED();
    GUARD_BEGIN();
    int err = lfs_remove(&g_lfs, path);
    GUARD_END();
    return err;
}

EXPORT int shim_rename(const char *oldpath, const char *newpath) {
    REQUIRE_MOUNTED();
    GUARD_BEGIN();
    int err = lfs_rename(&g_lfs, oldpath, newpath);
    GUARD_END();
    return err;
}

EXPORT int shim_stat(const char *path, int32_t *type, uint32_t *size) {
    REQUIRE_MOUNTED();
    struct lfs_info info;
    GUARD_BEGIN();
    int err = lfs_stat(&g_lfs, path, &info);
    GUARD_END();
    if (!err) {
        *type = info.type;
        *size = info.size;
    }
    return err;
}

EXPORT int32_t shim_fs_size(void) {
    REQUIRE_MOUNTED();
    GUARD_BEGIN();
    lfs_ssize_t res = lfs_fs_size(&g_lfs);
    GUARD_END();
    return res;
}

EXPORT int shim_fs_gc(void) {
    REQUIRE_MOUNTED();
    GUARD_BEGIN();
    int err = lfs_fs_gc(&g_lfs);
    GUARD_END();
    return err;
}

EXPORT int shim_fs_mkconsistent(void) {
    REQUIRE_MOUNTED();
    GUARD_BEGIN();
    int err = lfs_fs_mkconsistent(&g_lfs);
    GUARD_END();
    return err;
}

struct traverse_ctx {
    uint32_t *out;
    uint32_t cap;
    uint32_t n;
};

static int traverse_cb(void *data, lfs_block_t block) {
    struct traverse_ctx *ctx = data;
    if (ctx->n < ctx->cap) {
        ctx->out[ctx->n] = block;
    }
    ctx->n++;
    return 0;
}

/* Fill out[] with every block littlefs considers in use; returns the count. */
EXPORT int32_t shim_fs_traverse(uint32_t *out, uint32_t cap) {
    REQUIRE_MOUNTED();
    struct traverse_ctx ctx = {out, cap, 0};
    GUARD_BEGIN();
    int err = lfs_fs_traverse(&g_lfs, traverse_cb, &ctx);
    GUARD_END();
    return err ? err : (int32_t)ctx.n;
}

EXPORT int shim_dir_list(const char *path, shim_dirent_fn cb) {
    REQUIRE_MOUNTED();
    lfs_dir_t dir;
    struct lfs_info info;
    GUARD_BEGIN();
    int err = lfs_dir_open(&g_lfs, &dir, path);
    if (err) {
        GUARD_END();
        return err;
    }
    while ((err = lfs_dir_read(&g_lfs, &dir, &info)) > 0) {
        if (strcmp(info.name, ".") != 0 && strcmp(info.name, "..") != 0) {
            cb(info.name, info.type, info.size);
        }
    }
    int cerr = lfs_dir_close(&g_lfs, &dir);
    GUARD_END();
    if (err < 0) {
        return err;
    }
    return cerr;
}

/*
 * Where does littlefs keep this file? out[] = { mdir pair[0], mdir pair[1],
 * id, inline?, ctz head, ctz size }. Used to cross-check the Python decoder.
 */
EXPORT int shim_file_location(const char *path, uint32_t *out) {
    REQUIRE_MOUNTED();
    lfs_file_t f;
    GUARD_BEGIN();
    int err = lfs_file_open(&g_lfs, &f, path, LFS_O_RDONLY);
    if (!err) {
        out[0] = f.m.pair[0];
        out[1] = f.m.pair[1];
        out[2] = f.id;
        out[3] = (f.flags & LFS_F_INLINE) ? 1 : 0;
        out[4] = f.ctz.head;
        out[5] = f.ctz.size;
        err = lfs_file_close(&g_lfs, &f);
    }
    GUARD_END();
    return err;
}

/* ---- single open-file slot --------------------------------------------- */

EXPORT int shim_file_open(const char *path, int flags) {
    REQUIRE_MOUNTED();
    if (g_file_open) {
        return SHIM_ERR_STATE;
    }
    GUARD_BEGIN();
    int err = lfs_file_open(&g_lfs, &g_file, path, flags);
    GUARD_END();
    g_file_open = (err == 0);
    return err;
}

#define REQUIRE_FILE()                      \
    if (!g_mounted || !g_file_open) {       \
        return SHIM_ERR_STATE;              \
    }

EXPORT int shim_file_close(void) {
    REQUIRE_FILE();
    GUARD_BEGIN();
    int err = lfs_file_close(&g_lfs, &g_file);
    GUARD_END();
    g_file_open = 0; /* closed even on error, as littlefs does */
    return err;
}

EXPORT int32_t shim_file_read(void *buffer, uint32_t size) {
    REQUIRE_FILE();
    GUARD_BEGIN();
    lfs_ssize_t res = lfs_file_read(&g_lfs, &g_file, buffer, size);
    GUARD_END();
    return res;
}

EXPORT int32_t shim_file_write(const void *buffer, uint32_t size) {
    REQUIRE_FILE();
    GUARD_BEGIN();
    lfs_ssize_t res = lfs_file_write(&g_lfs, &g_file, buffer, size);
    GUARD_END();
    return res;
}

EXPORT int32_t shim_file_seek(int32_t off, int whence) {
    REQUIRE_FILE();
    GUARD_BEGIN();
    lfs_soff_t res = lfs_file_seek(&g_lfs, &g_file, off, whence);
    GUARD_END();
    return res;
}

EXPORT int shim_file_sync(void) {
    REQUIRE_FILE();
    GUARD_BEGIN();
    int err = lfs_file_sync(&g_lfs, &g_file);
    GUARD_END();
    return err;
}

EXPORT int shim_file_truncate(uint32_t size) {
    REQUIRE_FILE();
    GUARD_BEGIN();
    int err = lfs_file_truncate(&g_lfs, &g_file, size);
    GUARD_END();
    return err;
}

EXPORT int32_t shim_file_size(void) {
    REQUIRE_FILE();
    GUARD_BEGIN();
    lfs_soff_t res = lfs_file_size(&g_lfs, &g_file);
    GUARD_END();
    return res;
}
