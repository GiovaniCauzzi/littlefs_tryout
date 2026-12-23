"""
ctypes binding to the real littlefs (external/littlefs) via viz/lfs_shim.c.

The shim owns an emulated NOR flash (same semantics as main.c) and reports
every read / prog / erase / sync to Python, where a Recorder keeps them so the
GUI can replay, byte by byte, what littlefs did to the flash.
"""
from __future__ import annotations

import ctypes as C
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, fields
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
LFS_DIR = REPO / "external" / "littlefs"
BUILD_DIR = HERE / "build"

if sys.platform == "win32":
    DLL_NAME = "lfs_shim.dll"
elif sys.platform == "darwin":
    DLL_NAME = "lfs_shim.dylib"
else:
    DLL_NAME = "lfs_shim.so"

SHIM_SOURCES = [HERE / "lfs_shim.c", HERE / "shim_hooks.h"]
LFS_SOURCES = [LFS_DIR / "lfs.c", LFS_DIR / "lfs_util.c"]
LFS_HEADERS = [LFS_DIR / "lfs.h", LFS_DIR / "lfs_util.h"]

# block device op kinds (must match lfs_shim.c)
READ, PROG, ERASE, SYNC = 0, 1, 2, 3
OP_NAMES = {READ: "read", PROG: "prog", ERASE: "erase", SYNC: "sync"}

# open flags (lfs.h, stable public API)
O_RDONLY, O_WRONLY, O_RDWR = 1, 2, 3
O_CREAT, O_EXCL, O_TRUNC, O_APPEND = 0x0100, 0x0200, 0x0400, 0x0800
SEEK_SET, SEEK_CUR, SEEK_END = 0, 1, 2
TYPE_REG, TYPE_DIR = 1, 2

SHIM_ERR_ASSERT = -1000
SHIM_ERR_STATE = -1001

ERROR_NAMES = {
    0: "LFS_ERR_OK",
    -5: "LFS_ERR_IO",
    -84: "LFS_ERR_CORRUPT",
    -2: "LFS_ERR_NOENT",
    -17: "LFS_ERR_EXIST",
    -20: "LFS_ERR_NOTDIR",
    -21: "LFS_ERR_ISDIR",
    -39: "LFS_ERR_NOTEMPTY",
    -9: "LFS_ERR_BADF",
    -27: "LFS_ERR_FBIG",
    -22: "LFS_ERR_INVAL",
    -28: "LFS_ERR_NOSPC",
    -12: "LFS_ERR_NOMEM",
    -61: "LFS_ERR_NOATTR",
    -36: "LFS_ERR_NAMETOOLONG",
    SHIM_ERR_ASSERT: "littlefs assertion failed",
    SHIM_ERR_STATE: "not valid in the current state (mounted? file open?)",
}


def flags_str(flags: int) -> str:
    acc = {O_RDONLY: "RDONLY", O_WRONLY: "WRONLY", O_RDWR: "RDWR"}.get(flags & 3, "?")
    parts = [acc]
    for bit, name in ((O_CREAT, "CREAT"), (O_EXCL, "EXCL"), (O_TRUNC, "TRUNC"), (O_APPEND, "APPEND")):
        if flags & bit:
            parts.append(name)
    return "|".join(parts)


class LfsError(Exception):
    def __init__(self, code: int, what: str, detail: str = ""):
        self.code = code
        self.what = what
        name = ERROR_NAMES.get(code, f"error {code}")
        msg = f"{what} failed: {name} ({code})"
        if detail:
            msg += f" - {detail}"
        super().__init__(msg)


# --------------------------------------------------------------------------
# building the shim
# --------------------------------------------------------------------------

def find_compiler() -> str | None:
    cand = os.environ.get("CC")
    if cand and shutil.which(cand):
        return shutil.which(cand)
    for name in ("gcc", "cc", "clang"):
        path = shutil.which(name)
        if path:
            return path
    if sys.platform == "win32":
        for root in (r"C:\msys64\ucrt64\bin", r"C:\msys64\mingw64\bin", r"C:\msys64\clang64\bin"):
            for exe in ("gcc.exe", "clang.exe"):
                path = Path(root) / exe
                if path.exists():
                    return str(path)
    return None


def dll_path() -> Path:
    return BUILD_DIR / DLL_NAME


def needs_build() -> bool:
    out = dll_path()
    if not out.exists():
        return True
    mtime = out.stat().st_mtime
    return any(src.exists() and src.stat().st_mtime > mtime
               for src in SHIM_SOURCES + LFS_SOURCES + LFS_HEADERS)


def build_shim(force: bool = False, log=print) -> Path:
    """Compile lfs_shim + littlefs into a shared library (only when stale)."""
    out = dll_path()
    if not force and not needs_build():
        return out
    missing = [str(p) for p in SHIM_SOURCES + LFS_SOURCES if not p.exists()]
    if missing:
        raise RuntimeError(
            "littlefs sources not found:\n  " + "\n  ".join(missing) +
            "\nRun: git submodule update --init")
    cc = find_compiler()
    if not cc:
        raise RuntimeError("No C compiler found (gcc/clang). Install MSYS2 gcc or set CC.")
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [cc, "-O2", "-shared", "-include", str(HERE / "shim_hooks.h"), f"-I{LFS_DIR}",
           *map(str, SHIM_SOURCES[:1] + LFS_SOURCES), "-o", str(out)]
    if sys.platform == "win32":
        cmd.insert(1, "-static-libgcc")
    else:
        cmd.insert(1, "-fPIC")
    env = dict(os.environ)
    env["PATH"] = str(Path(cc).parent) + os.pathsep + env.get("PATH", "")
    log("building littlefs shim: " + " ".join(Path(c).name if i == 0 else c for i, c in enumerate(cmd)))
    res = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if res.returncode != 0:
        raise RuntimeError(f"Building the littlefs shim failed:\n{res.stdout}\n{res.stderr}")
    return out


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

@dataclass
class Geometry:
    """struct lfs_config knobs. Defaults mirror main.c."""
    read_size: int = 1
    prog_size: int = 1
    block_size: int = 4096
    block_count: int = 128
    cache_size: int = 64
    lookahead_size: int = 16          # BLOCK_COUNT / 8
    block_cycles: int = 100000        # WEAR_LEVELING
    inline_max: int = 0               # 0 = littlefs default, -1 = no inline files
    compact_thresh: int = 0           # 0 = default (~88%), -1 = never compact early
    metadata_max: int = 0             # 0 = block_size

    @property
    def size(self) -> int:
        return self.block_size * self.block_count

    @property
    def effective_inline_max(self) -> int:
        if self.inline_max == -1:
            return 0
        if self.inline_max:
            return self.inline_max
        return min(self.cache_size, 1022, (self.metadata_max or self.block_size) // 8)

    def copy(self, **changes) -> "Geometry":
        vals = {f.name: getattr(self, f.name) for f in fields(self)}
        vals.update(changes)
        return Geometry(**vals)

    def validate(self) -> list[str]:
        """Mirror the LFS_ASSERTs in lfs_init() so we can explain bad configs."""
        e = []
        if min(self.read_size, self.prog_size, self.cache_size, self.block_size, self.block_count) <= 0:
            return ["all sizes and counts must be > 0"]
        if self.cache_size % self.read_size:
            e.append("cache_size must be a multiple of read_size")
        if self.cache_size % self.prog_size:
            e.append("cache_size must be a multiple of prog_size")
        if self.block_size % self.cache_size:
            e.append("block_size must be a multiple of cache_size")
        if self.block_size < 128:
            e.append("block_size must be >= 128")
        if self.block_count < 2:
            e.append("block_count must be >= 2 (the superblock needs a pair)")
        if self.block_cycles == 0:
            e.append("block_cycles must not be 0 (use -1 to disable wear leveling)")
        if self.lookahead_size <= 0:
            e.append("lookahead_size must be > 0")
        if self.compact_thresh not in (0, -1):
            if self.compact_thresh < self.block_size // 2 or self.compact_thresh > self.block_size:
                e.append("compact_thresh must be within [block_size/2, block_size]")
        if self.metadata_max:
            if self.metadata_max > self.block_size or self.block_size % self.metadata_max:
                e.append("metadata_max must divide block_size")
            if self.metadata_max % self.read_size or self.metadata_max % self.prog_size:
                e.append("metadata_max must be a multiple of read_size and prog_size")
        if self.inline_max not in (0, -1):
            limit = (self.metadata_max or self.block_size) // 8
            if self.inline_max > self.cache_size or self.inline_max > 1022 or self.inline_max > limit:
                e.append(f"inline_max must be <= cache_size, <= 1022 and <= {limit}")
        if self.size > 64 * 1024 * 1024:
            e.append("keep the emulated flash under 64 MiB")
        return e


# --------------------------------------------------------------------------
# recording
# --------------------------------------------------------------------------

class Op:
    """One block-device operation as seen by the emulated flash."""
    __slots__ = ("kind", "block", "off", "size", "count", "nbytes", "data", "phase")

    def __init__(self, kind, block, off, size, count, nbytes, data, phase):
        self.kind = kind
        self.block = block
        self.off = off
        self.size = size
        self.count = count      # merged read calls (1 for prog/erase)
        self.nbytes = nbytes    # bytes transferred (reads: sum of merged reads)
        self.data = data        # bytes programmed (prog only)
        self.phase = phase      # index into Recorder.phases


_FF_CACHE: dict[int, bytes] = {}


def apply_op(img: bytearray, op: Op, block_size: int, limit: int | None = None) -> None:
    """Apply a recorded op to an image. limit: only the first N bytes of a prog (torn write)."""
    if op.kind == PROG:
        data = op.data if limit is None else op.data[:limit]
        n = len(data)
        if not n:
            return
        a = op.block * block_size + op.off
        old = int.from_bytes(img[a:a + n], "little")
        img[a:a + n] = (old & int.from_bytes(data, "little")).to_bytes(n, "little")
    elif op.kind == ERASE:
        ff = _FF_CACHE.get(block_size)
        if ff is None:
            ff = _FF_CACHE[block_size] = b"\xff" * block_size
        a = op.block * block_size
        img[a:a + block_size] = ff


class Recorder:
    """Collects ops for one GUI action, keeping at most ~2*cap of them.

    When the list grows past 2*cap, the oldest cap ops are folded into
    `base` (the image the remaining ops start from), so long scenarios keep
    an exact replayable window of the most recent operations.
    """

    def __init__(self, base: bytes, block_size: int, cap: int = 15000):
        self.base = bytearray(base)
        self.block_size = block_size
        self.cap = cap
        self.ops: list[Op] = []
        self.dropped = 0
        self.phases: list[str] = []
        self.phase = -1
        self.user_bytes_written = 0
        self.user_bytes_read = 0

    def set_phase(self, label: str) -> None:
        self.phases.append(label)
        self.phase = len(self.phases) - 1

    def add(self, op: Op) -> None:
        self.ops.append(op)
        if len(self.ops) >= 2 * self.cap:
            bs = self.block_size
            for o in self.ops[:self.cap]:
                apply_op(self.base, o, bs)
            del self.ops[:self.cap]
            self.dropped += self.cap


# --------------------------------------------------------------------------
# the binding
# --------------------------------------------------------------------------

TRACE_FN = C.CFUNCTYPE(None, C.c_int, C.c_uint32, C.c_uint32, C.c_uint32,
                       C.c_uint32, C.c_uint32, C.POINTER(C.c_uint8))
LOG_FN = C.CFUNCTYPE(None, C.c_int, C.c_char_p)
DIRENT_FN = C.CFUNCTYPE(None, C.c_char_p, C.c_int, C.c_uint32)

LOG_LEVELS = {1: "debug", 2: "warn", 3: "error", 4: "assert"}


class LittleFS:
    """Real littlefs on an emulated flash, with every block-device op traced."""

    def __init__(self, path: Path | None = None, log=None, build_log=print):
        path = path or build_shim(log=build_log)
        self.lib = C.CDLL(str(path))
        self._prototypes()
        self.log = log or (lambda level, msg: None)
        self.recorder: Recorder | None = None
        self.geometry: Geometry | None = None
        self._trace_cb = TRACE_FN(self._on_trace)
        self._log_cb = LOG_FN(self._on_log)
        self.lib.shim_set_trace(self._trace_cb)
        self.lib.shim_set_log(self._log_cb)
        v = self.lib.shim_lfs_version()
        dv = self.lib.shim_lfs_disk_version()
        self.version = f"{v >> 16}.{v & 0xffff}"
        self.disk_version = f"{dv >> 16}.{dv & 0xffff}"

    def _prototypes(self) -> None:
        L = self.lib
        u32, i32, cp = C.c_uint32, C.c_int32, C.c_char_p
        sig = {
            "shim_lfs_version": (u32, []),
            "shim_lfs_disk_version": (u32, []),
            "shim_last_assert": (cp, []),
            "shim_set_trace": (None, [TRACE_FN]),
            "shim_set_log": (None, [LOG_FN]),
            "shim_configure": (C.c_int, [u32, u32, u32, u32, u32, u32, i32, u32, u32, u32]),
            "shim_flash_ptr": (C.c_void_p, []),
            "shim_erase_counts_ptr": (C.c_void_p, []),
            "shim_get_stats": (None, [C.POINTER(C.c_uint64)]),
            "shim_reset_wear": (None, []),
            "shim_is_mounted": (C.c_int, []),
            "shim_file_is_open": (C.c_int, []),
            "shim_format": (C.c_int, []),
            "shim_mount": (C.c_int, []),
            "shim_unmount": (C.c_int, []),
            "shim_drop_mount": (None, []),
            "shim_mkdir": (C.c_int, [cp]),
            "shim_remove": (C.c_int, [cp]),
            "shim_rename": (C.c_int, [cp, cp]),
            "shim_stat": (C.c_int, [cp, C.POINTER(i32), C.POINTER(u32)]),
            "shim_fs_size": (i32, []),
            "shim_fs_gc": (C.c_int, []),
            "shim_fs_mkconsistent": (C.c_int, []),
            "shim_fs_traverse": (i32, [C.POINTER(u32), u32]),
            "shim_dir_list": (C.c_int, [cp, DIRENT_FN]),
            "shim_file_location": (C.c_int, [cp, C.POINTER(u32)]),
            "shim_file_open": (C.c_int, [cp, C.c_int]),
            "shim_file_close": (C.c_int, []),
            "shim_file_read": (i32, [C.c_void_p, u32]),
            "shim_file_write": (i32, [C.c_void_p, u32]),
            "shim_file_seek": (i32, [i32, C.c_int]),
            "shim_file_sync": (C.c_int, []),
            "shim_file_truncate": (C.c_int, [u32]),
            "shim_file_size": (i32, []),
        }
        for name, (res, args) in sig.items():
            fn = getattr(L, name)
            fn.restype = res
            fn.argtypes = args

    # ---- callbacks (may run on a worker thread) ---------------------------

    def _on_trace(self, kind, block, off, size, count, nbytes, data):
        rec = self.recorder
        if rec is None:
            return
        try:
            payload = C.string_at(data, size) if kind == PROG else None
            rec.add(Op(kind, block, off, size, count, nbytes, payload, rec.phase))
        except Exception as exc:  # never let an exception unwind into C
            print("trace callback error:", exc, file=sys.stderr)

    def _on_log(self, level, msg):
        try:
            self.log(LOG_LEVELS.get(level, str(level)), msg.decode("utf-8", "replace"))
        except Exception as exc:
            print("log callback error:", exc, file=sys.stderr)

    # ---- helpers -----------------------------------------------------------

    def _phase(self, label: str) -> None:
        if self.recorder is not None:
            self.recorder.set_phase(label)

    def _check(self, res: int, what: str) -> int:
        if res < 0:
            detail = ""
            if res == SHIM_ERR_ASSERT:
                detail = (self.lib.shim_last_assert() or b"").decode("utf-8", "replace")
            raise LfsError(res, what, detail)
        return res

    @staticmethod
    def _p(path: str) -> bytes:
        return path.encode("utf-8")

    # ---- device ------------------------------------------------------------

    def configure(self, geo: Geometry) -> None:
        problems = geo.validate()
        if problems:
            raise ValueError("; ".join(problems))
        inline = 0xFFFFFFFF if geo.inline_max == -1 else geo.inline_max
        compact = 0xFFFFFFFF if geo.compact_thresh == -1 else geo.compact_thresh
        self._check(self.lib.shim_configure(
            geo.read_size, geo.prog_size, geo.block_size, geo.block_count,
            geo.cache_size, geo.lookahead_size, geo.block_cycles, inline,
            compact, geo.metadata_max), "configure")
        self.geometry = geo.copy()

    def image(self) -> bytes:
        return C.string_at(self.lib.shim_flash_ptr(), self.geometry.size)

    def load_image(self, data: bytes) -> None:
        size = self.geometry.size
        buf = bytes(data[:size]).ljust(size, b"\xff")
        C.memmove(self.lib.shim_flash_ptr(), buf, size)

    def erase_counts(self) -> list[int]:
        n = self.geometry.block_count
        arr = (C.c_uint32 * n).from_address(self.lib.shim_erase_counts_ptr())
        return list(arr)

    def reset_wear(self) -> None:
        self.lib.shim_reset_wear()

    def stats(self) -> dict[str, int]:
        out = (C.c_uint64 * 7)()
        self.lib.shim_get_stats(out)
        keys = ("read_ops", "read_bytes", "prog_ops", "prog_bytes",
                "erase_ops", "sync_ops", "bad_prog_bytes")
        return dict(zip(keys, out))

    @property
    def mounted(self) -> bool:
        return bool(self.lib.shim_is_mounted())

    @property
    def has_open_file(self) -> bool:
        return bool(self.lib.shim_file_is_open())

    # ---- filesystem --------------------------------------------------------

    def format(self) -> None:
        self._phase("lfs_format()")
        self._check(self.lib.shim_format(), "lfs_format")

    def mount(self) -> None:
        self._phase("lfs_mount()")
        self._check(self.lib.shim_mount(), "lfs_mount")

    def unmount(self) -> None:
        self._phase("lfs_unmount()")
        self._check(self.lib.shim_unmount(), "lfs_unmount")

    def drop_mount(self) -> None:
        """Forget the mount without touching flash (power cut)."""
        self.lib.shim_drop_mount()

    def mkdir(self, path: str) -> None:
        self._phase(f'lfs_mkdir("{path}")')
        self._check(self.lib.shim_mkdir(self._p(path)), f'lfs_mkdir("{path}")')

    def remove(self, path: str) -> None:
        self._phase(f'lfs_remove("{path}")')
        self._check(self.lib.shim_remove(self._p(path)), f'lfs_remove("{path}")')

    def rename(self, old: str, new: str) -> None:
        self._phase(f'lfs_rename("{old}", "{new}")')
        self._check(self.lib.shim_rename(self._p(old), self._p(new)), f'lfs_rename("{old}")')

    def stat(self, path: str) -> tuple[int, int] | None:
        self._phase(f'lfs_stat("{path}")')
        t, s = C.c_int32(), C.c_uint32()
        res = self.lib.shim_stat(self._p(path), C.byref(t), C.byref(s))
        if res == -2:
            return None
        self._check(res, f'lfs_stat("{path}")')
        return t.value, s.value

    def listdir(self, path: str = "/") -> list[tuple[str, int, int]]:
        out: list[tuple[str, int, int]] = []

        def cb(name, typ, size):
            out.append((name.decode("utf-8", "replace"), typ, size))

        self._phase(f'lfs_dir_read("{path}")')
        self._check(self.lib.shim_dir_list(self._p(path), DIRENT_FN(cb)), f'lfs_dir_open("{path}")')
        return out

    def fs_size(self) -> int:
        self._phase("lfs_fs_size()")
        return self._check(self.lib.shim_fs_size(), "lfs_fs_size")

    def fs_gc(self) -> None:
        self._phase("lfs_fs_gc()")
        self._check(self.lib.shim_fs_gc(), "lfs_fs_gc")

    def fs_mkconsistent(self) -> None:
        self._phase("lfs_fs_mkconsistent()")
        self._check(self.lib.shim_fs_mkconsistent(), "lfs_fs_mkconsistent")

    def fs_traverse(self) -> list[int]:
        self._phase("lfs_fs_traverse()")
        cap = max(64, self.geometry.block_count * 4)
        buf = (C.c_uint32 * cap)()
        n = self._check(self.lib.shim_fs_traverse(buf, cap), "lfs_fs_traverse")
        return list(buf[:min(n, cap)])

    def file_location(self, path: str) -> dict:
        out = (C.c_uint32 * 6)()
        self._check(self.lib.shim_file_location(self._p(path), out), f'lfs_file_open("{path}")')
        return {"pair": (out[0], out[1]), "id": out[2], "inline": bool(out[3]),
                "head": out[4], "size": out[5]}

    # ---- files -------------------------------------------------------------

    def file_open(self, path: str, flags: int) -> None:
        label = f'lfs_file_open("{path}", {flags_str(flags)})'
        self._phase(label)
        self._check(self.lib.shim_file_open(self._p(path), flags), label)

    def file_close(self) -> None:
        self._phase("lfs_file_close()")
        self._check(self.lib.shim_file_close(), "lfs_file_close")

    def file_write(self, data: bytes) -> int:
        self._phase(f"lfs_file_write({len(data)} bytes)")
        n = self._check(self.lib.shim_file_write(data, len(data)), "lfs_file_write")
        if self.recorder is not None:
            self.recorder.user_bytes_written += n
        return n

    def file_read(self, size: int) -> bytes:
        self._phase(f"lfs_file_read({size} bytes)")
        buf = C.create_string_buffer(max(size, 1))
        n = self._check(self.lib.shim_file_read(buf, size), "lfs_file_read")
        if self.recorder is not None:
            self.recorder.user_bytes_read += n
        return buf.raw[:n]

    def file_seek(self, off: int, whence: int = SEEK_SET) -> int:
        self._phase("lfs_file_rewind()" if (off, whence) == (0, SEEK_SET) else f"lfs_file_seek({off}, {whence})")
        return self._check(self.lib.shim_file_seek(off, whence), "lfs_file_seek")

    def file_sync(self) -> None:
        self._phase("lfs_file_sync()")
        self._check(self.lib.shim_file_sync(), "lfs_file_sync")

    def file_truncate(self, size: int) -> None:
        self._phase(f"lfs_file_truncate({size})")
        self._check(self.lib.shim_file_truncate(size), "lfs_file_truncate")

    def file_size(self) -> int:
        self._phase("lfs_file_size()")
        return self._check(self.lib.shim_file_size(), "lfs_file_size")

    # ---- conveniences ------------------------------------------------------

    def write_file(self, path: str, data: bytes, mode: str = "trunc") -> None:
        """mode: 'trunc' (replace), 'append', or 'inplace' (overwrite from offset 0)."""
        flags = {"trunc": O_WRONLY | O_CREAT | O_TRUNC,
                 "append": O_WRONLY | O_CREAT | O_APPEND,
                 "inplace": O_RDWR | O_CREAT}[mode]
        self.file_open(path, flags)
        try:
            self.file_write(data)
        except BaseException:
            self._close_quietly()
            raise
        self.file_close()

    def read_file(self, path: str, limit: int = 1 << 24) -> bytes:
        self.file_open(path, O_RDONLY)
        try:
            data = self.file_read(min(self.file_size(), limit))
        except BaseException:
            self._close_quietly()
            raise
        self.file_close()
        return data

    def _close_quietly(self) -> None:
        """Close after an error without masking the original exception."""
        if self.has_open_file:
            try:
                self.file_close()
            except LfsError:
                pass
