"""
Cross-checks the pure-Python decoder (lfs_disk.py) and the op recorder against
the real littlefs C library. Run:  python viz/selftest.py
"""
from __future__ import annotations

import random
import sys

from lfs_disk import Decoder
from lfs_native import (O_CREAT, O_RDWR, SHIM_ERR_ASSERT, TYPE_DIR, Geometry, LfsError,
                        LittleFS, Recorder, apply_op)

FAILS = 0
LFS_ASSERTS: list[str] = []


def check(cond: bool, msg: str) -> None:
    global FAILS
    if not cond:
        FAILS += 1
        print("  FAIL:", msg)


def c_tree(fs: LittleFS, path="/") -> dict:
    out = {}
    for name, typ, size in fs.listdir(path):
        p = (path.rstrip("/") + "/" + name) if path != "/" else "/" + name
        if typ == TYPE_DIR:
            out[p] = ("dir", 0)
            out.update(c_tree(fs, p))
        else:
            out[p] = ("file", size)
    return out


def py_tree(view) -> dict:
    return {e.path: ("dir" if e.is_dir else "file", 0 if e.is_dir else e.size)
            for e in view.entries if not e.moving}


def compare(fs: LittleFS, label: str) -> None:
    geo = fs.geometry
    dec = Decoder(geo.block_size, geo.block_count)
    img = fs.image()
    view = dec.decode(img)
    check(not view.errors, f"{label}: decoder errors {view.errors}")
    ct, pt = c_tree(fs), py_tree(view)
    check(ct == pt, f"{label}: tree mismatch\n    C : {sorted(ct.items())[:8]}\n    py: {sorted(pt.items())[:8]}")
    for path, (kind, _) in ct.items():
        if kind != "file":
            continue
        loc = fs.file_location(path)
        e = view.entry_by_path(path)
        if e is None:
            continue
        check(set(loc["pair"]) == set(e.mdir.pair), f"{label}: {path} pair {loc['pair']} vs {e.mdir.pair}")
        check(loc["id"] == e.id, f"{label}: {path} id {loc['id']} vs {e.id}")
        check(loc["inline"] == (e.struct == "inline"), f"{label}: {path} inline flag")
        if not loc["inline"]:
            check(loc["head"] == e.ctz_head, f"{label}: {path} ctz head {loc['head']} vs {e.ctz_head}")
        check(loc["size"] == e.size, f"{label}: {path} size {loc['size']} vs {e.size}")
    used_c = set(fs.fs_traverse())
    used_py = {b.block for b in view.blocks if b.role != "free"}
    check(used_c == used_py, f"{label}: in-use blocks differ: C-only {sorted(used_c - used_py)[:10]}, "
                             f"py-only {sorted(used_py - used_c)[:10]}")
    for b in range(geo.block_count):
        dec.kind_map(img, view, b)  # must not raise


def recorded(fs: LittleFS, fn, cap=15000):
    before = fs.image()
    rec = Recorder(before, fs.geometry.block_size, cap)
    fs.recorder = rec
    try:
        fn()
    finally:
        fs.recorder = None
    img = bytearray(rec.base)
    for op in rec.ops:
        apply_op(img, op, fs.geometry.block_size)
    check(bytes(img) == fs.image(), "recorder replay does not reproduce the final image")
    return before, rec


def boot_counter(fs, n):
    for _ in range(n):
        fs.file_open("/boot_count", O_RDWR | O_CREAT)
        raw = fs.file_read(4)
        v = int.from_bytes(raw, "little") if len(raw) == 4 else 0
        fs.file_seek(0)
        fs.file_write((v + 1).to_bytes(4, "little"))
        fs.file_close()


def run(geo: Geometry, seed: int) -> None:
    print(f"geometry {geo.block_size}x{geo.block_count}, cycles={geo.block_cycles}, seed={seed}")
    fs = LittleFS(log=lambda lvl, m: None)
    fs.configure(geo)
    fs.format()
    fs.mount()
    compare(fs, "fresh")

    recorded(fs, lambda: boot_counter(fs, 150), cap=500)  # small cap exercises folding
    compare(fs, "boot counter")
    check(fs.read_file("/boot_count") == (150).to_bytes(4, "little"), "boot counter value")

    for i in range(40):
        fs.write_file(f"/file{i}.txt", f"Content of file {i}".encode())
    compare(fs, "many files")

    fs.write_file("/meta.txt", b"\xaa" + bytes(4999))
    compare(fs, "large file")

    fs.mkdir("/config")
    fs.mkdir("/config/config1")
    fs.mkdir("/config/config1/foo")
    fs.write_file("/config/config.bin", b"\x55" * min(0x10000, geo.size // 4))
    compare(fs, "folders")

    fs.rename("/meta.txt", "/config/config1/meta.txt")
    compare(fs, "rename across dirs")

    rnd = random.Random(seed)
    names = [f"/r{i}" for i in range(12)]
    for step in range(150):
        p = rnd.choice(names)
        r = rnd.random()
        try:
            if r < 0.5:
                fs.write_file(p, rnd.randbytes(rnd.choice([1, 8, 40, 64, 65, 300, 1500, 5000])))
            elif r < 0.7:
                fs.write_file(p, rnd.randbytes(rnd.randint(1, 200)), mode="append")
            elif r < 0.85:
                fs.remove(p)
            else:
                fs.rename(p, rnd.choice(names))
        except LfsError as exc:
            if exc.code == SHIM_ERR_ASSERT:
                # a littlefs bug, not a decoder bug: note it, remount, carry on
                LFS_ASSERTS.append(f"{geo.block_size}x{geo.block_count} step {step}: {exc}")
                fs.mount()
            elif exc.code not in (-2, -28, -21, -17, -39, -36):  # -36: NOSPC on create
                check(False, f"unexpected {exc}")
        if step % 25 == 0:
            compare(fs, f"random step {step}")
    compare(fs, "random end")

    # power loss: cut at random points of a recorded action, decode + remount
    for p in names:
        try:
            fs.remove(p)
        except LfsError:
            pass
    before, rec = recorded(fs, lambda: (fs.write_file("/plc", rnd.randbytes(min(3000, geo.size // 16))),
                                        fs.write_file("/boot_count", b"\x01\x02\x03\x04", "inplace")))
    final = fs.image()
    fs.unmount()
    for k in sorted(rnd.sample(range(len(rec.ops) + 1), min(25, len(rec.ops) + 1))):
        img = bytearray(rec.base)
        for op in rec.ops[:k]:
            apply_op(img, op, geo.block_size)
        fs.load_image(bytes(img))
        try:
            fs.mount()
        except LfsError as exc:
            check(False, f"remount after power cut at op {k} failed: {exc}")
            continue
        compare(fs, f"power cut at op {k}/{len(rec.ops)}")
        fs.drop_mount()
    fs.load_image(final)
    fs.mount()
    compare(fs, "restored")
    fs.unmount()


if __name__ == "__main__":
    run(Geometry(), seed=1)                                               # main.c config
    run(Geometry(block_size=512, block_count=64, cache_size=64, lookahead_size=8,
                 block_cycles=5), seed=2)                                  # forces relocations
    run(Geometry(block_size=256, block_count=256, cache_size=32, prog_size=16, read_size=16,
                 lookahead_size=16, block_cycles=10), seed=3)              # prog_size > 1
    for a in LFS_ASSERTS:
        print("  littlefs assertion (not a decoder failure):", a)
    print("OK" if not FAILS else f"{FAILS} failure(s)")
    sys.exit(1 if FAILS else 0)
