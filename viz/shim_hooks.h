/*
 * shim_hooks.h - force-included (gcc -include) into every littlefs translation
 * unit of the visualizer DLL.
 *
 * littlefs guards all of its diagnostic macros with #ifndef, so defining them
 * here, before lfs_util.h is parsed, reroutes them without patching upstream:
 *
 *   LFS_ASSERT            -> longjmp back to the shim entry point, which returns
 *                            SHIM_ERR_ASSERT instead of abort()ing the GUI process
 *   LFS_DEBUG/WARN/ERROR  -> forwarded to a Python callback (Messages tab)
 */
#ifndef SHIM_HOOKS_H
#define SHIM_HOOKS_H

void shim_assert_fail(const char *expr, const char *file, int line);
void shim_log(int level, const char *file, int line, const char *fmt, ...);

#define LFS_ASSERT(test) \
    do { if (!(test)) shim_assert_fail(#test, __FILE__, __LINE__); } while (0)

#define LFS_DEBUG(...) shim_log(1, __FILE__, __LINE__, __VA_ARGS__)
#define LFS_WARN(...)  shim_log(2, __FILE__, __LINE__, __VA_ARGS__)
#define LFS_ERROR(...) shim_log(3, __FILE__, __LINE__, __VA_ARGS__)

#endif
