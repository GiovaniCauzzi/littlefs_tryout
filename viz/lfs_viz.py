#!/usr/bin/env python3
"""
littlefs flash visualizer
=========================

Runs the *real* littlefs from external/littlefs (compiled into a small shared
library on first start) on an emulated NOR flash, records every block-device
operation, and shows byte by byte what each file-system call does to memory.

    python viz/lfs_viz.py

Map: one tile per erase block, one pixel per byte. Frame color = block role,
pixel color = what that byte is (see legend). Click a tile to inspect it,
hover for details, scrub the timeline to replay an operation op by op, and cut
the power at any point to see what littlefs recovers.
"""
from __future__ import annotations

import math
import queue
import random
import re
import struct
import sys
import threading
import time
import traceback
import zlib
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

import lfs_disk as D
from lfs_native import (ERASE, O_CREAT, O_RDONLY, O_RDWR, PROG, READ, SHIM_ERR_ASSERT, SYNC,
                        Geometry, LfsError, LittleFS, Recorder, apply_op)

# --------------------------------------------------------------------------
# theme (dark; categorical slots from the validated default palette)
# --------------------------------------------------------------------------
BG = "#0b0b0b"
SURFACE = "#191919"
SURFACE2 = "#222222"
SURFACE3 = "#2a2a2a"
INK = "#efefef"
INK2 = "#9c9c9c"
INK3 = "#6b6b6b"
GRID = "#303030"
SELECT = "#1b64be"
HILITE = "#f2a600"
UI_FONT = ("Segoe UI", 9)
UI_BOLD = ("Segoe UI", 9, "bold")
UI_TITLE = ("Segoe UI", 11, "bold")
MONO = ("Consolas", 9)
MONO_SMALL = ("Consolas", 8)

# Byte colors were checked (OKLab dE, protan/deutan simulation) for every pair of kinds that
# can sit next to each other inside a commit: rev -> create -> tag -> name -> tag -> struct or
# inline data -> CRC.  File contents are orange wherever they live (inline or CTZ), and header
# words (tag headers, CTZ skip pointers) share one light neutral.  The hover text, the
# inspector table and the hex view name every byte, so color is never the only cue.
KIND_COLORS = {
    D.K_ERASED: "#262626",
    D.K_STALE: "#4f4f4f",
    D.K_REV: "#d28e05",
    D.K_TAG: "#b8c2ce",
    D.K_NAME: "#338ced",
    D.K_STRUCT: "#e24d8b",
    D.K_INLINE: "#e76624",
    D.K_SUPER: "#00a888",
    D.K_TAIL: "#0aac23",
    D.K_CRC: "#9887ef",
    D.K_PAD: "#3d3d3d",
    D.K_OLD: "#44536b",
    D.K_TORN: "#93403f",
    D.K_CTZ_PTR: "#b8c2ce",
    D.K_CTZ_DATA: "#e76624",
    D.K_ATTR: "#ee7fac",
    D.K_SPLICE: "#f2d16b",
    D.K_GSTATE: "#0aac23",
}
ROLE_COLORS = {"super": "#00a888", "meta": "#338ced", "data": "#e76624", "free": GRID}
ROLE_NAMES = {"super": "superblock + root dir", "meta": "metadata pair (directory)",
              "data": "file data (CTZ skip-list)", "free": "free"}

LEGEND_BYTES = [   # in the order the bytes appear inside a commit
    (D.K_REV, "revision count"), (D.K_SPLICE, "create / delete"), (D.K_TAG, "tag header / skip pointer"),
    (D.K_NAME, "name"), (D.K_STRUCT, "dir / CTZ struct"), (D.K_INLINE, "file data (inline or CTZ)"),
    (D.K_SUPER, "superblock"), (D.K_TAIL, "tail / gstate"), (D.K_CRC, "commit CRC"),
    (D.K_OLD, "superseded"), (D.K_TORN, "uncommitted"), (D.K_STALE, "stale"), (D.K_ERASED, "erased 0xFF"),
]
WEAR_RAMP = ["#0e3d7e", "#0f4a96", "#1757ac", "#1b64be", "#2370cd", "#257de0", "#338ced",
             "#519ced", "#6aabf1", "#84b9f3", "#9dc8f7", "#b6d5f8", "#cce3fd"]
OP_COLORS = {READ: INK2, PROG: INK, ERASE: "#eb6263", SYNC: INK3}
OP_LABEL = {READ: "read", PROG: "prog", ERASE: "erase", SYNC: "sync"}

SCALE = 1.0             # UI scale factor (screen DPI / 96), set at startup


def px(n):
    return int(round(n * SCALE))


CAP = 5000              # recorder window: keeps the last 5000..10000 ops of an action
KEEP_OPS_FOR = 40       # older actions drop their op logs to save memory


def autowrap(label):
    label.bind("<Configure>", lambda e: label.configure(wraplength=max(50, e.width - 4)))


def hex2rgb(h):
    return int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)


def blend(c1, c2, t):
    a, b = hex2rgb(c1), hex2rgb(c2)
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def _tables(dim: bool):
    r, g, b = bytearray(256), bytearray(256), bytearray(256)
    sr, sg, sb = hex2rgb(SURFACE)
    for i in range(256):
        r[i], g[i], b[i] = sr, sg, sb
    for k, col in KIND_COLORS.items():
        c = blend(col, SURFACE, 0.6) if dim else col
        r[k], g[k], b[k] = hex2rgb(c)
    return bytes(r), bytes(g), bytes(b)


TABLES = {False: _tables(False), True: _tables(True)}


def tile_dims(bs: int):
    w = 1 << math.ceil(math.log2(math.sqrt(bs)))
    return w, math.ceil(bs / w)


def tile_ppm(km: bytearray, w: int, h: int, dim: bool) -> bytes:
    n = w * h
    if len(km) < n:
        km = km + bytes([255]) * (n - len(km))
    R, G, B = TABLES[dim]
    px = bytearray(3 * n)
    px[0::3] = km.translate(R)
    px[1::3] = km.translate(G)
    px[2::3] = km.translate(B)
    return b"P6 %d %d 255\n" % (w, h) + px


_NONERASED = bytes([0x00] + [0xFF] * 255)   # K_ERASED == 0


def downsample(km: bytearray, bpp: int) -> bytes:
    """One kind per group of bpp bytes; any non-erased byte wins, so no write is ever hidden."""
    if bpp <= 1:
        return bytes(km)
    n = -(-len(km) // bpp)
    km = bytes(km) + bytes(n * bpp - len(km))
    res = km[0::bpp]
    ones = (1 << (8 * n)) - 1
    R = int.from_bytes(res, "little")
    for i in range(1, bpp):
        M = int.from_bytes(res.translate(_NONERASED), "little")
        P = int.from_bytes(km[i::bpp], "little")
        R = (R & M) | (P & (ones ^ M))
        res = R.to_bytes(n, "little")
    return res


def fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KiB"
    return f"{n / 1048576:.2f} MiB"


def hexdump(data: bytes, limit: int = 4096) -> str:
    lines = []
    for off in range(0, min(len(data), limit), 16):
        chunk = data[off:off + 16]
        hx = " ".join(f"{c:02x}" for c in chunk)
        asc = "".join(chr(c) if 32 <= c < 127 else "." for c in chunk)
        lines.append(f"{off:06x}  {hx:<47}  {asc}")
    if len(data) > limit:
        lines.append(f"… {len(data) - limit} more bytes")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# scenarios (mirroring main.c)
# --------------------------------------------------------------------------

class Cancelled(Exception):
    pass


def sc_boot_counter(ctx, n):
    fs = ctx.fs
    for i in range(n):
        ctx.step(i, n)
        fs.file_open("/testFile.txt", O_RDWR | O_CREAT)
        raw = fs.file_read(4)
        count = int.from_bytes(raw, "little") if len(raw) == 4 else 0
        fs.file_seek(0)
        fs.file_write((count + 1).to_bytes(4, "little"))
        fs.file_close()
    return f"boot_count = {count + 1}"


def sc_many_files(ctx, n):
    fs = ctx.fs
    for i in range(n):
        ctx.step(i, 2 * n)
        fs.write_file(f"/file{i}.txt", f"Content of file {i}".encode(), mode="inplace")
    for i in range(n):
        ctx.step(n + i, 2 * n)
        fs.read_file(f"/file{i}.txt")
    return f"{n} files written and read back"


def sc_large_file(ctx, n):
    fs = ctx.fs
    content = b"\xaa" + bytes(n - 1)          # char content[5000] = {0xaa};
    fs.write_file("/meta.txt", content, mode="inplace")
    st = fs.stat("/meta.txt")
    return f"meta.txt: {st[1]} bytes"


CONFIG = struct.pack("<B3xII32s", 0xAB, 0xDEADBEEF, 1, b"Hello, LittleFS!")   # config_header_t


def sc_config(ctx, n):
    fs = ctx.fs
    for i in range(n):
        ctx.step(i, n)
        fs.file_open("/config.bin", O_RDWR | O_CREAT)
        fs.file_write(CONFIG)
        fs.file_sync()
        fs.file_close()
        fs.file_open("/config.bin", O_RDONLY)
        back = fs.file_read(len(CONFIG))
        fs.file_close()
        if back != CONFIG:
            raise RuntimeError("Loaded config does not match saved config!")
    return f"config.bin rewritten {n}x, {len(CONFIG)} bytes, verified"


def sc_folders(ctx, n):
    fs = ctx.fs
    for d in ("/config", "/config/config1", "/config/config1/foo", "/config/config1/bar", "/config/config2"):
        fs.mkdir(d)
    content = b"\x55" * n
    fs.file_open("/config/config.bin", O_RDWR | O_CREAT)
    fs.file_write(content)
    fs.file_sync()
    fs.file_close()
    fs.file_open("/config/config.bin", O_RDONLY)
    back = fs.file_read(n)
    fs.file_close()
    if back != content:
        raise RuntimeError("Loaded content does not match saved content!")
    return f"5 dirs + /config/config.bin ({n} bytes) verified"


def sc_append_log(ctx, n):
    fs = ctx.fs
    for i in range(n):
        ctx.step(i, n)
        fs.write_file("/log.txt", f"[{i:05d}] sensor=0x{(i * 2654435761) & 0xffff:04x}\n".encode(), mode="append")
    return f"/log.txt: {fs.stat('/log.txt')[1]} bytes"


SCENARIOS = [
    ("Boot counter  (main.c: basic)", sc_boot_counter, 200, "iterations",
     "Open testFile.txt, read a 4-byte counter, rewind, write counter+1, close - the classic littlefs "
     "example. The file is inline, so every update is a tiny commit appended to the root pair's log "
     "(block 0/1). Superseded commits pile up (dark blue-gray) until the block is full, then littlefs "
     "compacts the live tags into the other half of the pair - the only erase. Set block_cycles low "
     "(Device...) to watch wear leveling relocate the pair."),
    ("Many files  (main.c: multiple_files)", sc_many_files, 60, "files",
     "Create file0.txt ... fileN.txt with 'Content of file N', then read them all back. Each small "
     "file lives inline in a directory metadata block. When a block can't hold the directory any "
     "more littlefs splits it: a new pair is allocated and linked with a HARDTAIL."),
    ("Large file  (main.c: file_metadata)", sc_large_file, 5000, "bytes",
     "Write one 5000-byte meta.txt. It is larger than inline_max, so its data goes into a CTZ "
     "skip-list: data blocks that start with back-pointers (light gray). The directory only stores a "
     "CTZSTRUCT with the head block and the size."),
    ("Config struct  (main.c: simulate_binary_config_file)", sc_config, 40, "iterations",
     "Rewrite a 44-byte config_header_t (flag, 0xDEADBEEF magic, version, string) with "
     "open/write/sync/close, then read it back and compare. Look at the INLINESTRUCT payload in the "
     "root pair: the magic shows up as 'ef be ad de'."),
    ("Folders  (main.c: explore_folders)", sc_folders, 0x10000, "file bytes",
     "mkdir /config, /config/config1/{foo,bar}, /config/config2 and write a 64 KiB "
     "/config/config.bin. Every directory gets its own metadata pair; the parent holds a DIRSTRUCT "
     "pointing at it, and all pairs are threaded together with SOFTTAILs."),
    ("Append log  (extra)", sc_append_log, 120, "records",
     "Append ~25-byte records to /log.txt. The file starts inline, then migrates to a CTZ block when "
     "it outgrows inline_max. Each append to a CTZ file copies the partly-filled last block to a "
     "fresh one (copy-on-write) and re-commits the CTZSTRUCT."),
]

DEVICE_PRESETS = [
    ("main.c - 4 KiB x 128 (512 KiB)", Geometry()),
    ("Small & readable - 512 B x 64 (32 KiB)", Geometry(block_size=512, block_count=64, lookahead_size=8,
                                                         block_cycles=500)),
    ("Wear-leveling demo - 512 B x 32, block_cycles 4", Geometry(block_size=512, block_count=32,
                                                                   lookahead_size=8, block_cycles=4)),
    ("Coarse prog - 1 KiB x 64, read/prog 16", Geometry(block_size=1024, block_count=64, read_size=16,
                                                         prog_size=16, lookahead_size=8, block_cycles=500)),
    ("Big NOR - 4 KiB x 512 (2 MiB)", Geometry(block_count=512, lookahead_size=64)),
]


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------

class Action:
    """One user action: the ops littlefs issued and the images around them."""

    def __init__(self, index, title, before, rec: Recorder, after, counts_after, stats, error, result):
        self.index = index
        self.title = title
        self.before_z = zlib.compress(before, 1)
        self.base_z = zlib.compress(bytes(rec.base), 1) if rec.dropped else self.before_z
        self.after_z = zlib.compress(after, 1)
        self.ops = rec.ops
        self.phases = rec.phases
        self.dropped = rec.dropped
        self.user_written = rec.user_bytes_written
        self.user_read = rec.user_bytes_read
        self.counts_after = counts_after
        self.stats = stats
        self.error = error
        self.result = result
        self.ops_discarded = False
        self._after = None

    def before(self) -> bytes:
        return zlib.decompress(self.before_z)

    def base(self) -> bytes:
        return zlib.decompress(self.base_z)

    def after(self) -> bytes:
        if self._after is None:
            self._after = zlib.decompress(self.after_z)
        return self._after

    def drop_cache(self):
        self._after = None


class Display:
    """Everything needed to draw one moment in time."""

    def __init__(self, dec: D.Decoder, img: bytes, view: D.FsView, counts, cur_op, activity):
        self.dec = dec
        self.img = img
        self.view = view
        self.counts = counts
        self.cur_op = cur_op
        self.activity = activity
        self._regs = {}

    def regions(self, b):
        r = self._regs.get(b)
        if r is None:
            r = self._regs[b] = self.dec.regions(self.img, self.view, b)
        return r

    def describe_byte(self, b, off):
        bi = self.view.blocks[b]
        bs = self.dec.bs
        val = self.img[b * bs + off]
        ch = chr(val) if 32 <= val < 127 else "."
        reg = D.region_at(self.regions(b), off)
        if reg is None:
            what = "erased (0xFF)" if val == 0xFF else "stale data - not referenced by the filesystem"
        else:
            what = reg[3]
        return f"block {b} @ 0x{off:0{len(f'{bs - 1:x}')}x}  =  0x{val:02x} '{ch}'   {what}"


def block_title(bi: D.BlockInfo, view: D.FsView) -> str:
    if bi.role in ("super", "meta"):
        md = bi.mdir
        if bi.role == "super" and md.path != "/":
            root = view.root.mdirs[0].pair if view.root and view.root.mdirs else None
            what = f"superblock anchor (root directory moved to {D.fmt_pair(root)})"
        elif bi.role == "super":
            what = "superblock + root directory"
        else:
            what = f"directory {bi.owner}"
        if md and md.active is not None:
            partner = md.inactive if bi.sub == "active" else md.active
            return f"{what} - metadata pair {D.fmt_pair(md.pair)}, {bi.sub.upper()} half (partner: block {partner})"
        return f"{what} - metadata pair {D.fmt_pair(md.pair) if md else ''} (corrupt)"
    if bi.role == "data":
        e = bi.entry
        idx = bi.ctz[1]
        return f"file data of {bi.owner} - CTZ block {idx + 1} of {len(e.ctz_blocks)}"
    return "free block - " + ("erased" if bi.sub == "erased" else "holds stale data (garbage, reusable)")


# --------------------------------------------------------------------------
# flash map
# --------------------------------------------------------------------------

class FlashMap:
    # (bytes per pixel, pixel scale), smallest tiles first
    ZOOMS = [(16, 1), (8, 1), (4, 1), (2, 1), (1, 1), (1, 2), (1, 3), (1, 4), (1, 6), (1, 8)]
    LABEL_H = 14
    BORDER = 2
    PAD = 7

    def __init__(self, app, parent):
        self.app = app
        self.frame = ttk.Frame(parent, style="Plane.TFrame")
        self.canvas = tk.Canvas(self.frame, bg=BG, highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(self.frame, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vsb.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        self.frame.rowconfigure(0, weight=1)
        self.frame.columnconfigure(0, weight=1)

        self.zoom_choice = None   # None = fit
        self.zoom = (1, 1)
        self.mode = "bytes"
        self.cells = {}           # block -> (x, y) of cell origin
        self.items = {}           # block -> dict of canvas item ids
        self.tile_keys = {}
        self.tile_imgs = {}
        self.cols = 1
        self.x0 = self.PAD
        self.geo_key = None
        self._layout_pending = None

        c = self.canvas
        c.bind("<Configure>", lambda e: self.schedule_layout())
        c.bind("<Motion>", self.on_motion)
        c.bind("<Leave>", lambda e: self.hide_tip())
        c.bind("<Button-1>", self.on_click)
        c.bind("<MouseWheel>", self.on_wheel)
        c.bind("<Button-4>", lambda e: c.yview_scroll(-2, "units"))
        c.bind("<Button-5>", lambda e: c.yview_scroll(2, "units"))

    # ---- geometry -----------------------------------------------------

    def schedule_layout(self):
        if self._layout_pending:
            self.canvas.after_cancel(self._layout_pending)
        self._layout_pending = self.canvas.after(60, self.relayout)

    def params(self, zoom=None):
        """(pixels per row, rows, bytes per pixel, pixel scale) of a tile at this zoom."""
        bpp, sc = zoom or self.zoom
        pw, ph = tile_dims(-(-self.app.geo.block_size // bpp))
        return pw, ph, bpp, sc

    @staticmethod
    def zoom_text(z):
        bpp, sc = z
        return f"{sc}×" if bpp == 1 else f"1/{bpp}"

    def tile_px(self, zoom=None):
        pw, ph, _, sc = self.params(zoom)
        return pw * sc, ph * sc

    def cell_size(self, zoom=None):
        tw, th = self.tile_px(zoom)
        return tw + 2 * self.BORDER + self.PAD, th + 2 * self.BORDER + self.LABEL_H + self.PAD

    def fit_zoom(self):
        W = max(200, self.canvas.winfo_width())
        H = max(150, self.canvas.winfo_height())
        n = self.app.geo.block_count
        best = self.ZOOMS[0]
        for z in self.ZOOMS:
            cw, ch = self.cell_size(z)
            cols = max(1, (W - self.PAD) // cw)
            rows = -(-n // cols)
            if rows * ch + self.PAD <= H and cw <= W:
                best = z
        return best

    def relayout(self):
        self._layout_pending = None
        if self.app.display is None:
            return
        zoom = self.zoom_choice or self.fit_zoom()
        W = max(200, self.canvas.winfo_width())
        cw, ch = self.cell_size(zoom)
        cols = max(1, (W - self.PAD) // cw)
        key = (zoom, cols, self.app.geo.block_size, self.app.geo.block_count)
        if key != self.geo_key:
            self.zoom = zoom
            self.update_zoom_label()
            self.cols = cols
            self.geo_key = key
            self.canvas.delete("all")
            self.items.clear()
            self.tile_keys.clear()
            self.tile_imgs.clear()
            self.cells.clear()
            n = self.app.geo.block_count
            # center the grid horizontally
            x0 = self.x0 = max(self.PAD, (W - cols * cw + self.PAD) // 2)
            for b in range(n):
                r, col = divmod(b, cols)
                x, y = x0 + col * cw, self.PAD + r * ch
                self.cells[b] = (x, y)
                tw, th = self.tile_px()
                fx0, fy0 = x, y + self.LABEL_H
                it = {
                    "label": self.canvas.create_text(x, y + 1, text=str(b), anchor="nw", fill=INK2,
                                                     font=MONO_SMALL),
                    "badge": self.canvas.create_text(fx0 + tw + 2 * self.BORDER, y + 1, text="", anchor="ne",
                                                     fill=INK, font=MONO_SMALL),
                    "dot": self.canvas.create_oval(fx0 + tw + 2 * self.BORDER - px(7), y + px(4),
                                                   fx0 + tw + 2 * self.BORDER - 1, y + px(10), outline="",
                                                   fill=INK, state="hidden"),
                    "frame": self.canvas.create_rectangle(fx0, fy0, fx0 + tw + 2 * self.BORDER - 1,
                                                          fy0 + th + 2 * self.BORDER - 1, outline=GRID,
                                                          width=self.BORDER, fill=SURFACE),
                    "img": self.canvas.create_image(fx0 + self.BORDER, fy0 + self.BORDER, anchor="nw"),
                    "wear": self.canvas.create_text(fx0 + self.BORDER + tw // 2, fy0 + self.BORDER + th // 2,
                                                    text="", fill=INK, font=MONO_SMALL, state="hidden"),
                }
                self.items[b] = it
            rows = -(-n // cols)
            self.canvas.configure(scrollregion=(0, 0, W, rows * ch + self.PAD))
        self.draw()

    def set_zoom(self, delta):
        if delta == 0:
            self.zoom_choice = None
        else:
            i = self.ZOOMS.index(self.zoom) if self.zoom in self.ZOOMS else 4
            i = max(0, min(len(self.ZOOMS) - 1, i + delta))
            self.zoom_choice = self.ZOOMS[i]
        self.relayout()

    def update_zoom_label(self):
        self.app.zoom_label.configure(text=("fit " if self.zoom_choice is None else "") + self.zoom_text(self.zoom))

    def image_origin(self, b):
        x, y = self.cells[b]
        return x + self.BORDER, y + self.LABEL_H + self.BORDER

    # ---- drawing ------------------------------------------------------

    def draw(self):
        d = self.app.display
        if d is None or not self.items:
            return
        c = self.canvas
        view = d.view
        pw, ph, bpp, sc = self.params()
        tw, th = self.tile_px()
        maxc = max(d.counts) if d.counts else 0
        cw, _ = self.cell_size()
        for b, it in self.items.items():
            bi = view.blocks[b]
            role_col = ROLE_COLORS[bi.role]
            dim = bi.sub == "inactive"
            outline = blend(role_col, SURFACE, 0.45) if dim else role_col
            if self.mode == "wear":
                cnt = d.counts[b] if d.counts else 0
                if cnt == 0:
                    fill, tcol = SURFACE2, INK3
                else:
                    i = min(len(WEAR_RAMP) - 1, int((len(WEAR_RAMP) - 1) * cnt / max(1, maxc)))
                    fill = WEAR_RAMP[i]
                    tcol = "#0b0b0b" if i >= 8 else INK
                c.itemconfigure(it["img"], state="hidden")
                c.itemconfigure(it["frame"], fill=fill, outline=outline)
                c.itemconfigure(it["wear"], state="normal", text=str(cnt) if th >= 12 else "", fill=tcol)
            else:
                km = d.dec.kind_map(d.img, view, b, d.regions(b))
                key = (hash(bytes(km)), dim, self.zoom)
                if self.tile_keys.get(b) != key:
                    img = tk.PhotoImage(data=tile_ppm(downsample(km, bpp), pw, ph, dim), format="PPM")
                    if sc > 1:
                        img = img.zoom(sc)
                    self.tile_imgs[b] = img
                    self.tile_keys[b] = key
                    c.itemconfigure(it["img"], image=img)
                c.itemconfigure(it["img"], state="normal")
                c.itemconfigure(it["frame"], fill=SURFACE, outline=outline)
                c.itemconfigure(it["wear"], state="hidden")
            act = d.activity.get(b)
            badge = ""
            col = "#eb6263" if act and act[ERASE] else (INK if act and act[PROG] else INK2)
            wide = tw >= px(56)
            if act and wide:
                parts = [(k, v) for k, v in (("E", act[ERASE]), ("P", act[PROG]), ("R", act[READ])) if v]
                badge = " ".join(f"{k}{v}" if v > 1 else k for k, v in parts)
            c.itemconfigure(it["badge"], text=badge, fill=col)
            c.itemconfigure(it["dot"], state="normal" if act and not wide else "hidden", fill=col)
            c.itemconfigure(it["label"], fill=INK if b == self.app.sel_block else INK2)
        self.draw_overlays()

    def range_rects(self, b, start, end):
        """Canvas rectangles covering bytes [start, end) of block b."""
        if end <= start:
            return []
        w, _, bpp, z = self.params()
        ox, oy = self.image_origin(b)
        r0, c0 = divmod(start // bpp, w)
        r1, c1 = divmod((end - 1) // bpp, w)
        spans = []
        if r0 == r1:
            spans.append((c0, r0, c1 + 1, r0 + 1))
        else:
            spans.append((c0, r0, w, r0 + 1))
            if r1 > r0 + 1:
                spans.append((0, r0 + 1, w, r1))
            spans.append((0, r1, c1 + 1, r1 + 1))
        return [(ox + a * z, oy + bb * z, ox + cc * z, oy + dd * z) for a, bb, cc, dd in spans]

    def frame_box(self, b, grow=0):
        x, y = self.cells[b]
        tw, th = self.tile_px()
        fy = y + self.LABEL_H
        return x - grow, fy - grow, x + tw + 2 * self.BORDER - 1 + grow, fy + th + 2 * self.BORDER - 1 + grow

    def draw_overlays(self):
        c = self.canvas
        c.delete("ov")
        d = self.app.display
        app = self.app
        if d is None or not self.cells:
            return
        for b in app.hl_blocks:
            if b in self.cells:
                c.create_rectangle(*self.frame_box(b, 2), outline=INK, dash=(3, 2), width=1, tags="ov")
        op = d.cur_op
        if op is not None and op.kind != SYNC and op.block in self.cells:
            if op.kind == ERASE:
                c.create_rectangle(*self.frame_box(op.block, 1), outline="#eb6263", width=3, tags="ov")
            else:
                for r in self.range_rects(op.block, op.off, op.off + op.size):
                    if op.kind == PROG:
                        c.create_rectangle(*r, outline="#ffffff", width=1, tags="ov")
                    else:
                        c.create_rectangle(*r, outline="#bdbdbd", width=1, dash=(2, 2), tags="ov")
                c.create_rectangle(*self.frame_box(op.block, 1),
                                   outline="#ffffff" if op.kind == PROG else "#9c9c9c", width=1, tags="ov")
        for b, s, e in app.hl_ranges:
            if b in self.cells:
                for r in self.range_rects(b, s, e):
                    c.create_rectangle(*r, outline=HILITE, width=1, tags="ov")
        if app.sel_block is not None and app.sel_block in self.cells:
            c.create_rectangle(*self.frame_box(app.sel_block, 3), outline="#ffffff", width=2, tags="ov")
        c.tag_raise("tip")

    # ---- interaction --------------------------------------------------

    def hit(self, event):
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        tw, th = self.tile_px()
        cw, ch = self.cell_size()
        col, row = int((x - self.x0) // cw), int((y - self.PAD) // ch)
        b = row * self.cols + col
        if 0 <= col < self.cols and row >= 0 and b in self.cells:
            cx, cy = self.cells[b]
            if cx <= x < cx + tw + 2 * self.BORDER and cy <= y < cy + self.LABEL_H + th + 2 * self.BORDER:
                ox, oy = self.image_origin(b)
                w, _, bpp, sc = self.params()
                col = int((x - ox) // sc)
                row = int((y - oy) // sc)
                off = None
                if 0 <= col < w and row >= 0:
                    off = (row * w + col) * bpp
                    if off >= self.app.geo.block_size:
                        off = None
                return b, off, x, y
        return None, None, x, y

    def on_motion(self, event):
        d = self.app.display
        if d is None:
            return
        b, off, x, y = self.hit(event)
        if b is None:
            self.hide_tip()
            self.app.set_hover("")
            return
        bi = d.view.blocks[b]
        lines = [f"block {b}: {block_title(bi, d.view)}"]
        if d.counts:
            lines[0] += f"   ·   erased {d.counts[b]}x in its life"
        act = d.activity.get(b)
        if act:
            done = [f"{v}× {name}" for v, name in ((act[ERASE], "erased"), (act[PROG], "programmed"),
                                                   (act[READ], "read")) if v]
            lines.append("so far in this action: " + ", ".join(done))
        if off is not None and self.mode == "bytes":
            lines.append(d.describe_byte(b, off))
        self.app.set_hover(lines[-1])
        self.show_tip("\n".join(lines), x, y)

    def show_tip(self, text, x, y):
        c = self.canvas
        c.delete("tip")
        t = c.create_text(x + 14, y + 16, text=text, anchor="nw", fill=INK, font=UI_FONT, tags="tip",
                          width=560)
        bx = c.bbox(t)
        # keep inside the visible area
        vx0, vy0 = c.canvasx(0), c.canvasy(0)
        vx1, vy1 = vx0 + c.winfo_width(), vy0 + c.winfo_height()
        dx = min(0, vx1 - 6 - bx[2])
        dy = 0 if bx[3] + 6 < vy1 else -(bx[3] - bx[1]) - 30
        c.move(t, dx, dy)
        bx = c.bbox(t)
        r = c.create_rectangle(bx[0] - 6, bx[1] - 4, bx[2] + 6, bx[3] + 4, fill="#101010", outline=GRID,
                               tags="tip")
        c.tag_raise(t, r)

    def hide_tip(self):
        self.canvas.delete("tip")

    def on_click(self, event):
        b, off, _, _ = self.hit(event)
        if b is not None:
            self.app.select_block(b, focus_off=off)

    def on_wheel(self, event):
        if event.state & 0x0004:  # Ctrl: zoom
            self.set_zoom(1 if event.delta > 0 else -1)
        else:
            self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")


# --------------------------------------------------------------------------
# inspector (right panel)
# --------------------------------------------------------------------------

class Inspector:
    def __init__(self, app, parent):
        self.app = app
        f = self.frame = ttk.Frame(parent, padding=(8, 6))
        top = ttk.Frame(f)
        top.pack(fill="x")
        self.title = ttk.Label(top, text="Inspector", font=UI_TITLE)
        self.title.pack(side="left")
        ttk.Button(top, text="▶", width=3, command=lambda: self.step(1)).pack(side="right")
        ttk.Button(top, text="◀", width=3, command=lambda: self.step(-1)).pack(side="right")
        self.partner_btn = ttk.Button(top, text="⇄ partner", command=self.goto_partner)
        self.partner_btn.pack(side="right", padx=(0, 6))
        self.role = ttk.Label(f, text="Click a block on the map.", font=UI_BOLD)
        self.role.pack(fill="x", pady=(4, 0))
        self.info = ttk.Label(f, text="", foreground=INK2)
        self.info.pack(fill="x", pady=(2, 6))
        autowrap(self.role)
        autowrap(self.info)

        pw = ttk.PanedWindow(f, orient="vertical")
        pw.pack(fill="both", expand=True)
        tf = ttk.Frame(pw)
        cols = ("off", "type", "id", "len", "detail")
        self.tree = ttk.Treeview(tf, columns=cols, show="tree headings", selectmode="browse", height=9)
        for cid, text, wdt, anchor in (("#0", "", 100, "w"), ("off", "off", 46, "e"), ("type", "type", 96, "w"),
                                        ("id", "id", 28, "e"), ("len", "len", 36, "e"),
                                        ("detail", "detail", 160, "w")):
            self.tree.heading(cid, text=text, anchor=anchor)
            self.tree.column(cid, width=px(wdt), anchor=anchor, stretch=(cid == "detail"))
        vsb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        tf.rowconfigure(0, weight=1)
        tf.columnconfigure(0, weight=1)
        for k, col in KIND_COLORS.items():
            self.tree.tag_configure(f"k{k}", foreground=blend(col, INK, 0.35))
        self.tree.tag_configure("bad", foreground="#eb6263")
        self.tree.tag_configure("commit", foreground=INK, font=UI_BOLD)
        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)
        pw.add(tf, weight=2)

        hf = ttk.Frame(pw)
        self.hex = tk.Text(hf, font=MONO, bg=SURFACE, fg=INK, wrap="none", cursor="arrow", bd=0,
                           highlightthickness=0, padx=6, pady=4, insertwidth=0, width=60,
                           selectbackground=SELECT)
        hsb = ttk.Scrollbar(hf, orient="vertical", command=self.hex.yview)
        self.hex.configure(yscrollcommand=hsb.set)
        self.hex.grid(row=0, column=0, sticky="nsew")
        hsb.grid(row=0, column=1, sticky="ns")
        hf.rowconfigure(0, weight=1)
        hf.columnconfigure(0, weight=1)
        for k, col in KIND_COLORS.items():
            if k == D.K_ERASED:
                self.hex.tag_configure(f"k{k}", foreground=INK3)
            else:
                self.hex.tag_configure(f"k{k}", background=blend(col, SURFACE, 0.55), foreground=INK)
        self.hex.tag_configure("addr", foreground=INK3)
        self.hex.tag_configure("gap", foreground=INK3)
        self.hex.tag_configure("hl", background=HILITE, foreground="#0b0b0b")
        self.hex.tag_configure("op", underline=True, foreground="#ffffff")
        self.hex.tag_raise("hl")
        self.hex.bind("<Button-1>", self.on_hex_click)
        pw.add(hf, weight=3)

        self.block = None
        self.row_ranges = {}
        self.row_lines = {}       # byte row -> text line
        self.line_rows = {}       # text line -> byte row
        self.key = None
        self.addr_w = 4

    # ---- content ------------------------------------------------------

    def step(self, delta):
        if self.block is None:
            return
        self.app.select_block((self.block + delta) % self.app.geo.block_count)

    def goto_partner(self):
        d = self.app.display
        if d is None or self.block is None:
            return
        bi = d.view.blocks[self.block]
        if bi.mdir and bi.mdir.active is not None:
            other = bi.mdir.inactive if bi.block == bi.mdir.active else bi.mdir.active
            self.app.select_block(other)

    def show(self, b, force=False):
        d = self.app.display
        if d is None or b is None:
            return
        bs = self.app.geo.block_size
        raw = d.img[b * bs:(b + 1) * bs]
        regs = d.regions(b)
        bi = d.view.blocks[b]
        op = d.cur_op if d.cur_op is not None and d.cur_op.block == b and d.cur_op.kind in (PROG, READ) else None
        cnt = d.counts[b] if d.counts else 0
        title = block_title(bi, d.view)
        # The bytes alone are not enough: the title, labels and erase count also depend on the
        # rest of the flash (root relocated, file renamed, block erased and reprogrammed).
        key = (b, hash(raw), title, bi.sub, cnt, hash(tuple(regs)), op and (op.off, op.size))
        if key == self.key and not force:
            return
        self.key = key
        self.block = b
        self.title.configure(text=f"Block {b}   ·   0x{b * bs:08x} - 0x{(b + 1) * bs - 1:08x}")
        self.role.configure(text=title, foreground=blend(ROLE_COLORS[bi.role], INK, 0.3))
        self.partner_btn.state(["!disabled"] if bi.mdir else ["disabled"])
        self.fill_tree(d, bi, raw, regs)
        self.fill_hex(d, b, raw, regs, op)
        info = [f"erased {cnt}x"]
        if bi.role in ("super", "meta") and bi.mdir and bi.mdir.active is not None:
            log = bi.mdir.log if bi.sub == "active" else bi.mdir.other
            live = sum(1 for t in log.tags if t.live)
            info.append(f"rev {log.rev}")
            info.append(f"{len([c for c in log.commits if c.crc_ok])} commits, "
                        f"{log.end} of {bs} bytes used ({100 * log.end // bs}%)")
            info.append(f"{live} live tags / {len(log.tags)} total")
            if bi.sub == "inactive":
                info.append("inactive half: previous version of this directory, erased on the next compaction")
        elif bi.role == "data":
            blk, idx, pos, s, e = bi.ctz
            info.append(f"CTZ index {idx}: {D.ctz_pointer_count(idx)} skip pointer(s), "
                        f"file bytes {pos}..{pos + e - s - 1}")
        else:
            ff = raw.count(0xFF)
            info.append(f"{bs - ff} programmed bytes, {ff} erased")
        self.info.configure(text="   ·   ".join(info))

    def fill_tree(self, d, bi, raw, regs):
        t = self.tree
        t.delete(*t.get_children())
        self.row_ranges = {}
        bs = self.app.geo.block_size

        def add(parent, text, vals, rng, tags=()):
            iid = t.insert(parent, "end", text=text, values=vals, tags=tags, open=True)
            if rng:
                self.row_ranges[iid] = rng
            return iid

        if bi.role in ("super", "meta") and bi.mdir and bi.mdir.active is not None:
            log = bi.mdir.log if bi.sub == "active" else bi.mdir.other
            add("", "revision", ("0x000", "rev", "", 4, f"revision count = {log.rev} (higher wins in a pair)"),
                (0, 4), (f"k{D.K_REV}",))
            regmap = {}
            for s, e, k, label in regs:
                regmap.setdefault(s, (k, label))
            for cm in log.commits:
                ok = "CRC ok" if cm.crc_ok else "NOT committed (no valid CRC)"
                parent = add("", f"commit {cm.index}",
                             (f"0x{cm.start:03x}", "", "", cm.end - cm.start,
                              f"{len(cm.tags)} tags · {ok}"), (cm.start, cm.end),
                             ("commit",) if cm.crc_ok else ("bad",))
                for tg in cm.tags:
                    hdr = regmap.get(tg.off, (D.K_TAG, ""))[0]
                    kind = regmap.get(tg.data_start, (hdr, ""))[0] if tg.data_end > tg.data_start else hdr
                    desc = d.dec.describe_tag(raw, tg)
                    state = "" if not tg.committed else ("" if tg.live or tg.is_crc or tg.type1 == 0x400
                                                         else "superseded · ")
                    add(parent, "", (f"0x{tg.off:03x}", tg.name, "" if tg.id == 0x3FF else tg.id,
                                     tg.size if not tg.is_delete else "del", state + desc),
                        (tg.off, tg.data_end), (f"k{kind}",))
            if log.stop_off < bs:
                rest = raw[log.stop_off:]
                add("", "end of log", (f"0x{log.stop_off:03x}", "", "", bs - log.stop_off,
                                       f"{log.stop_reason}; {rest.count(0xFF)} bytes erased, ready for "
                                       f"the next commit"), (log.stop_off, bs), (f"k{D.K_ERASED}",))
        elif bi.role == "data":
            for s, e, k, label in regs:
                add("", "pointer" if k == D.K_CTZ_PTR else "data", (f"0x{s:03x}", "", "", e - s, label),
                    (s, e), (f"k{k}",))
            blk, idx, pos, s, e = bi.ctz
            if e < bs:
                add("", "slack", (f"0x{e:03x}", "", "", bs - e, "beyond end of file (unused)"), (e, bs),
                    (f"k{D.K_ERASED}",))
        else:
            runs = 0
            for m in re.finditer(rb"[\x00-\xfe]+", raw):
                add("", "stale", (f"0x{m.start():03x}", "", "", m.end() - m.start(),
                                  "programmed bytes no live structure points to"), (m.start(), m.end()),
                    (f"k{D.K_STALE}",))
                runs += 1
                if runs > 200:
                    break
            if runs == 0:
                add("", "erased", ("0x000", "", "", bs, "all bytes 0xFF - ready to program"), (0, bs),
                    (f"k{D.K_ERASED}",))

    def fill_hex(self, d, b, raw, regs, op):
        bs = self.app.geo.block_size
        km = d.dec.kind_map(d.img, d.view, b, regs)
        hx = self.hex
        hx.configure(state="normal")
        hx.delete("1.0", "end")
        self.addr_w = len(f"{bs - 1:x}")
        self.row_lines, self.line_rows = {}, {}
        line = 1
        rows = (bs + 15) // 16
        r = 0
        erased_kind = D.K_ERASED
        while r < rows:
            base = r * 16
            chunk = raw[base:base + 16]
            # collapse runs of fully-erased rows
            if chunk.count(0xFF) == 16 and km[base:base + 16].count(erased_kind) == 16:
                r2 = r
                while r2 + 1 < rows and raw[(r2 + 1) * 16:(r2 + 2) * 16].count(0xFF) == 16 and \
                        km[(r2 + 1) * 16:(r2 + 2) * 16].count(erased_kind) == 16:
                    r2 += 1
                if r2 > r:
                    hx.insert("end", f"{base:0{self.addr_w}x}  ", "addr")
                    hx.insert("end", f"ff × {(r2 - r + 1) * 16} bytes erased "
                                     f"(0x{base:x} - 0x{(r2 + 1) * 16 - 1:x})\n", "gap")
                    self.line_rows[line] = r
                    self.row_lines[r] = line
                    line += 1
                    r = r2 + 1
                    continue
            hx.insert("end", f"{base:0{self.addr_w}x}  ", "addr")
            # hex area, runs of equal kind share one tag
            i = 0
            n = len(chunk)
            while i < n:
                k = km[base + i]
                j = i + 1
                while j < n and km[base + j] == k and j != 8:
                    j += 1
                txt = " ".join(f"{c:02x}" for c in chunk[i:j])
                hx.insert("end", txt, f"k{k}")
                hx.insert("end", "  " if j == 8 else " ")
                i = j
            hx.insert("end", "   " * (16 - n) + " ")
            i = 0
            while i < n:
                k = km[base + i]
                j = i + 1
                while j < n and km[base + j] == k:
                    j += 1
                txt = "".join(chr(c) if 32 <= c < 127 else "·" for c in chunk[i:j])
                hx.insert("end", txt, f"k{k}")
                i = j
            hx.insert("end", "\n")
            self.line_rows[line] = r
            self.row_lines[r] = line
            line += 1
            r += 1
        if op is not None:
            self.tag_range("op", op.off, op.off + op.size)
        hx.configure(state="disabled")
        self.apply_highlight()

    def cols_for(self, i):
        hs = self.addr_w + 2
        return hs + 3 * i + (1 if i >= 8 else 0), hs + 16 * 3 + 2 + i

    def tag_range(self, tag, start, end):
        hx = self.hex
        for row in range(start // 16, (end - 1) // 16 + 1):
            line = self.row_lines.get(row)
            if line is None or self.line_rows.get(line) != row:
                continue
            a = max(start, row * 16) - row * 16
            z = min(end, row * 16 + 16) - row * 16
            if z <= a:
                continue
            h0, a0 = self.cols_for(a)
            h1, a1 = self.cols_for(z - 1)
            hx.tag_add(tag, f"{line}.{h0}", f"{line}.{h1 + 2}")
            hx.tag_add(tag, f"{line}.{a0}", f"{line}.{a1 + 1}")

    def apply_highlight(self):
        hx = self.hex
        hx.tag_remove("hl", "1.0", "end")
        first = None
        for b, s, e in self.app.hl_ranges:
            if b == self.block:
                self.tag_range("hl", s, e)
                first = s if first is None else min(first, s)
        if first is not None:
            line = self.row_lines.get(first // 16)
            if line:
                hx.see(f"{line}.0")

    # ---- interaction --------------------------------------------------

    def on_tree_select(self, _=None):
        sel = self.tree.selection()
        if not sel or self.block is None:
            return
        rng = self.row_ranges.get(sel[0])
        if rng:
            self.app.set_highlight({self.block}, [(self.block, rng[0], rng[1])], from_inspector=True)

    def on_hex_click(self, event):
        idx = self.hex.index(f"@{event.x},{event.y}")
        line, col = map(int, idx.split("."))
        row = self.line_rows.get(line)
        if row is None:
            return "break"
        hs = self.addr_w + 2
        asc = hs + 16 * 3 + 2
        if col >= asc:
            i = col - asc
        elif col >= hs:
            c = col - hs
            i = c // 3 if c < 24 else 8 + (c - 25) // 3
        else:
            return "break"
        off = row * 16 + max(0, min(15, i))
        self.select_offset(off)
        return "break"

    def select_offset(self, off):
        best = None
        for iid, (s, e) in self.row_ranges.items():
            if s <= off < e and (best is None or (e - s) < (best[2] - best[1])):
                best = (iid, s, e)
        if best:
            self.tree.selection_set(best[0])
            self.tree.see(best[0])
        elif self.block is not None:
            self.app.set_highlight({self.block}, [(self.block, off, off + 1)], from_inspector=True)


# --------------------------------------------------------------------------
# the application
# --------------------------------------------------------------------------

class Ctx:
    def __init__(self, app, fs):
        self.app = app
        self.fs = fs
        self.cancelled = False
        self._last = 0.0

    def step(self, i, n):
        if self.cancelled:
            raise Cancelled()
        now = time.monotonic()
        if now - self._last > 0.08:
            self._last = now
            self.app.msgq.put(("progress", i, n))


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        global SCALE
        SCALE = max(1.0, self.winfo_fpixels("1i") / 96.0)
        self.title("littlefs flash visualizer")
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"{int(sw * 0.94)}x{int(sh * 0.88)}+{int(sw * 0.03)}+{int(sh * 0.03)}")
        self.minsize(px(1100), px(680))
        self.configure(bg=BG)
        setup_style(self)

        self.msgq: queue.Queue = queue.Queue()
        self.busy = False
        self.ctx: Ctx | None = None
        self.actions: list[Action] = []
        self.cur: Action | None = None
        self.pos = 0
        self.display: Display | None = None
        self.sel_block = None
        self.hl_blocks: set = set()
        self.hl_ranges: list = []
        self.visible: list[int] = []
        self.playing = False
        self._tl = None
        self._files_sig = None
        self._file_items = {}

        try:
            self.fs = LittleFS(log=lambda lvl, m: self.msgq.put(("log", lvl, m)), build_log=print)
        except Exception as exc:
            messagebox.showerror("littlefs visualizer", f"Could not load littlefs:\n\n{exc}")
            raise SystemExit(1)
        self.geo = Geometry()
        self.dec = D.Decoder(self.geo.block_size, self.geo.block_count)

        self.build_ui()
        self.bind_keys()
        self.after(50, self.poll)
        self.fs.configure(self.geo)
        self.log("info", f"littlefs v{self.fs.version} (disk v{self.fs.disk_version}) loaded from external/littlefs")
        self.after(100, lambda: self.run_action("format + mount (fresh device)", self._fmt_mount))

    # ---- layout -------------------------------------------------------

    def build_ui(self):
        # toolbar
        tb = ttk.Frame(self, padding=(8, 6), style="Bar.TFrame")
        tb.pack(fill="x")
        self.busy_widgets = []

        def btn(text, cmd, parent=tb, **kw):
            b = ttk.Button(parent, text=text, command=cmd, **kw)
            b.pack(side="left", padx=2)
            self.busy_widgets.append(b)
            return b

        btn("Device…", self.device_dialog)
        btn("Format", lambda: self.run_action("lfs_format + mount", self._fmt_mount))
        btn("Mount", lambda: self.run_action("lfs_mount", lambda c: c.fs.mount()))
        btn("Unmount", lambda: self.run_action("lfs_unmount", lambda c: c.fs.unmount()))
        btn("GC", lambda: self.run_action("lfs_fs_gc", lambda c: (self._ensure(c), c.fs.fs_gc())))
        ttk.Separator(tb, orient="vertical").pack(side="left", fill="y", padx=8)
        btn("Open .bin…", self.open_image)
        btn("Save .bin…", self.save_image)
        ttk.Separator(tb, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Label(tb, text="View", style="Bar.TLabel").pack(side="left", padx=(0, 4))
        self.view_mode = tk.StringVar(value="bytes")
        for val, text in (("bytes", "Bytes"), ("wear", "Wear")):
            ttk.Radiobutton(tb, text=text, value=val, variable=self.view_mode, style="Bar.TRadiobutton",
                            command=self.on_view_mode).pack(side="left")
        ttk.Separator(tb, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Label(tb, text="Zoom", style="Bar.TLabel").pack(side="left", padx=(0, 4))
        ttk.Button(tb, text="−", width=2, command=lambda: self.map.set_zoom(-1)).pack(side="left")
        ttk.Button(tb, text="fit", width=4, command=lambda: self.map.set_zoom(0)).pack(side="left", padx=2)
        ttk.Button(tb, text="+", width=2, command=lambda: self.map.set_zoom(1)).pack(side="left")
        self.zoom_label = ttk.Label(tb, text="fit", style="Bar.TLabel", width=9)
        self.zoom_label.pack(side="left", padx=4)
        self.status = ttk.Label(tb, text="", style="BarInfo.TLabel")
        self.status.pack(side="right")

        # status bar
        sb = ttk.Frame(self, padding=(8, 3), style="Bar.TFrame")
        sb.pack(side="bottom", fill="x")
        self.hover = ttk.Label(sb, text="", style="BarInfo.TLabel")
        self.hover.pack(side="left", fill="x", expand=True)
        self.cancel_btn = ttk.Button(sb, text="Cancel", command=self.cancel_action)
        self.progress = ttk.Progressbar(sb, length=220, mode="determinate")
        self.busy_label = ttk.Label(sb, text="", style="BarInfo.TLabel")

        main = self.main_pw = ttk.PanedWindow(self, orient="horizontal")
        main.pack(fill="both", expand=True)

        left = ttk.Frame(main, padding=(8, 6))
        main.add(left, weight=0)
        center = self.center_pw = ttk.PanedWindow(main, orient="vertical")
        main.add(center, weight=1)
        self.inspector = Inspector(self, main)
        main.add(self.inspector.frame, weight=0)

        self.build_left(left)

        mapf = ttk.Frame(center, style="Plane.TFrame")
        self.map = FlashMap(self, mapf)
        self.map.frame.pack(fill="both", expand=True)
        self.legend = tk.Canvas(mapf, bg=BG, height=44, highlightthickness=0)
        self.legend.pack(fill="x")
        self.legend.bind("<Configure>", lambda e: self.draw_legend())
        center.add(mapf, weight=3)

        nb = ttk.Notebook(center)
        center.add(nb, weight=2)
        self.build_timeline(nb)
        self.build_history(nb)
        self.build_messages(nb)
        self.notebook = nb
        nb.bind("<<NotebookTabChanged>>",
                lambda e: nb.index("current") == 2 and nb.tab(2, text="Messages"))
        self.after(120, self.init_sashes)

    def init_sashes(self):
        self.update_idletasks()
        W = self.main_pw.winfo_width()
        H = self.center_pw.winfo_height()
        if W < 400 or H < 300:
            self.after(120, self.init_sashes)
            return
        left = px(350)
        hex_w = tkfont.Font(font=MONO).measure("0" * 73) + px(46)
        right = min(max(hex_w, px(480)), int(W * 0.42))
        self.main_pw.sashpos(0, left)
        self.main_pw.sashpos(1, W - right)
        self.center_pw.sashpos(0, int(H * 0.56))
        self.map.schedule_layout()

    def build_left(self, left):
        # operations
        ops = ttk.LabelFrame(left, text="File operations", padding=8)
        ops.pack(fill="x")
        ttk.Label(ops, text="Path").grid(row=0, column=0, sticky="w")
        self.path_var = tk.StringVar(value="/hello.txt")
        ttk.Entry(ops, textvariable=self.path_var, width=30).grid(row=0, column=1, columnspan=3, sticky="ew",
                                                                  pady=2)
        ttk.Label(ops, text="Data").grid(row=1, column=0, sticky="w")
        self.data_mode = tk.StringVar(value="Text")
        cb = ttk.Combobox(ops, textvariable=self.data_mode, values=["Text", "Hex", "Fill", "Random"],
                          state="readonly", width=8)
        cb.grid(row=1, column=1, sticky="w", pady=2)
        cb.bind("<<ComboboxSelected>>", lambda e: self.on_data_mode())
        self.size_lbl = ttk.Label(ops, text="size")
        self.size_var = tk.StringVar(value="5000")
        self.size_entry = ttk.Entry(ops, textvariable=self.size_var, width=8)
        self.fill_lbl = ttk.Label(ops, text="byte")
        self.fill_var = tk.StringVar(value="0x55")
        self.fill_entry = ttk.Entry(ops, textvariable=self.fill_var, width=6)
        self.text = tk.Text(ops, height=4, width=34, font=MONO, bg=SURFACE2, fg=INK, insertbackground=INK,
                            bd=0, highlightthickness=1, highlightbackground=GRID, highlightcolor=SELECT,
                            wrap="char", padx=4, pady=3)
        self.text.insert("1.0", "Hello, littlefs!")
        self.text.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(2, 6))
        ops.columnconfigure(1, weight=1)

        bf = ttk.Frame(ops)
        bf.grid(row=3, column=0, columnspan=4, sticky="ew")
        actions = [("Write", self.op_write), ("Append", self.op_append), ("Overwrite", self.op_inplace),
                   ("Read", self.op_read), ("Delete", self.op_delete), ("Mkdir", self.op_mkdir),
                   ("Rename…", self.op_rename), ("Truncate…", self.op_truncate)]
        for i, (text, cmd) in enumerate(actions):
            b = ttk.Button(bf, text=text, command=cmd)
            b.grid(row=i // 4, column=i % 4, sticky="ew", padx=1, pady=1)
            self.busy_widgets.append(b)
        for i in range(4):
            bf.columnconfigure(i, weight=1)
        self.inline_hint = ttk.Label(ops, text="", foreground=INK2, wraplength=px(300))
        self.inline_hint.grid(row=4, column=0, columnspan=4, sticky="w", pady=(4, 0))

        # scenarios
        sc = ttk.LabelFrame(left, text="Scenarios (from main.c)", padding=8)
        sc.pack(fill="x", pady=(8, 0))
        self.sc_var = tk.StringVar(value=SCENARIOS[0][0])
        scb = ttk.Combobox(sc, textvariable=self.sc_var, values=[s[0] for s in SCENARIOS], state="readonly",
                           width=36)
        scb.grid(row=0, column=0, columnspan=3, sticky="ew")
        scb.bind("<<ComboboxSelected>>", lambda e: self.on_scenario())
        self.sc_n = tk.StringVar(value=str(SCENARIOS[0][2]))
        ttk.Entry(sc, textvariable=self.sc_n, width=8).grid(row=1, column=0, sticky="w", pady=4)
        self.sc_unit = ttk.Label(sc, text=SCENARIOS[0][3], foreground=INK2)
        self.sc_unit.grid(row=1, column=1, sticky="w", padx=4)
        self.sc_fresh = tk.BooleanVar(value=True)
        ttk.Checkbutton(sc, text="erase chip + format first", variable=self.sc_fresh).grid(row=2, column=0,
                                                                                         columnspan=2,
                                                                                         sticky="w")
        b = ttk.Button(sc, text="Run", command=self.run_scenario, style="Accent.TButton")
        b.grid(row=1, column=2, rowspan=2, sticky="nsew")
        self.busy_widgets.append(b)
        self.sc_desc = ttk.Label(sc, text=SCENARIOS[0][4], foreground=INK2, wraplength=px(310), justify="left")
        self.sc_desc.grid(row=3, column=0, columnspan=3, sticky="w", pady=(6, 0))
        sc.columnconfigure(1, weight=1)

        # files
        ff = ttk.LabelFrame(left, text="Files on flash (decoded at this moment)", padding=(4, 4))
        ff.pack(fill="both", expand=True, pady=(8, 0))
        self.files = ttk.Treeview(ff, columns=("size", "where"), show="tree headings", selectmode="browse")
        self.files.heading("#0", text="name", anchor="w")
        self.files.heading("size", text="size", anchor="e")
        self.files.heading("where", text="stored", anchor="w")
        self.files.column("#0", width=px(130))
        self.files.column("size", width=px(56), anchor="e", stretch=False)
        self.files.column("where", width=px(130))
        self.files.tag_configure("dir", foreground=blend(ROLE_COLORS["meta"], INK, 0.35))
        self.files.tag_configure("inline", foreground=blend(KIND_COLORS[D.K_INLINE], INK, 0.35))
        self.files.tag_configure("ctz", foreground=blend(ROLE_COLORS["data"], INK, 0.35))
        self.files.tag_configure("sb", foreground=blend(ROLE_COLORS["super"], INK, 0.35))
        self.files.tag_configure("err", foreground="#eb6263")
        vsb = ttk.Scrollbar(ff, orient="vertical", command=self.files.yview)
        self.files.configure(yscrollcommand=vsb.set)
        self.files.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.files.bind("<<TreeviewSelect>>", self.on_file_select)
        self.files.bind("<Double-1>", self.on_file_double)
        self.on_data_mode()

    def build_timeline(self, nb):
        f = ttk.Frame(nb, padding=(8, 6))
        nb.add(f, text="Timeline")
        row = ttk.Frame(f)
        row.pack(fill="x")
        for text, cmd in (("⏮", lambda: self.goto_visible(0)), ("◀", lambda: self.step_op(-1)),
                          ("▶", lambda: self.step_op(1)), ("⏭", lambda: self.goto_visible(None))):
            ttk.Button(row, text=text, width=3, command=cmd).pack(side="left", padx=1)
        self.play_btn = ttk.Button(row, text="▷ Play", width=8, command=self.toggle_play)
        self.play_btn.pack(side="left", padx=(6, 2))
        self.speed = tk.StringVar(value="normal")
        ttk.Combobox(row, textvariable=self.speed, values=["slow", "normal", "fast", "max"], state="readonly",
                     width=7).pack(side="left", padx=2)
        self.show_reads = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="show reads", variable=self.show_reads,
                        command=self.rebuild_oplist).pack(side="left", padx=8)
        self.pos_label = ttk.Label(row, text="", font=UI_BOLD)
        self.pos_label.pack(side="left", padx=8)
        row2 = ttk.Frame(f)
        row2.pack(fill="x", pady=(6, 2))
        self.tear = tk.BooleanVar(value=False)
        ttk.Checkbutton(row2, text="tear next prog", variable=self.tear).pack(side="right", padx=(6, 0))
        b = ttk.Button(row2, text="⚡ Cut power here", command=self.cut_power)
        b.pack(side="right", padx=(8, 0))
        self.busy_widgets.append(b)
        self.scale = ttk.Scale(row2, from_=0, to=1, orient="horizontal", command=self.on_scale)
        self.scale.pack(side="left", fill="x", expand=True)
        self.summary = ttk.Label(f, text="", foreground=INK2, justify="left")
        self.summary.pack(fill="x", pady=(0, 4))
        autowrap(self.summary)

        lf = ttk.Frame(f)
        lf.pack(fill="both", expand=True)
        cols = ("n", "call", "op", "block", "range", "note")
        self.oplist = ttk.Treeview(lf, columns=cols, show="headings", selectmode="browse")
        for cid, text, w, anchor, stretch in (("n", "#", 54, "e", False), ("call", "littlefs call", 300, "w", False),
                                               ("op", "op", 50, "w", False), ("block", "block", 48, "e", False),
                                               ("range", "bytes", 130, "w", False),
                                               ("note", "what it touched", 300, "w", True)):
            self.oplist.heading(cid, text=text, anchor=anchor)
            self.oplist.column(cid, width=px(w), anchor=anchor, stretch=stretch)
        vsb = ttk.Scrollbar(lf, orient="vertical", command=self.oplist.yview)
        self.oplist.configure(yscrollcommand=vsb.set)
        self.oplist.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.oplist.tag_configure("odd", background="#1f1f1f")
        self.oplist.tag_configure("even", background=SURFACE)
        for k, col in OP_COLORS.items():
            self.oplist.tag_configure(f"op{k}", foreground=col)
        self.oplist.bind("<<TreeviewSelect>>", self.on_op_select)
        self.op_detail = ttk.Label(f, text="", justify="left")
        self.op_detail.pack(fill="x", pady=(4, 0))
        autowrap(self.op_detail)

    def build_history(self, nb):
        f = ttk.Frame(nb, padding=(8, 6))
        nb.add(f, text="History")
        cols = ("n", "action", "prog", "erase", "read", "result")
        self.hist = ttk.Treeview(f, columns=cols, show="headings", selectmode="browse")
        for cid, text, w, anchor, stretch in (("n", "#", 40, "e", False), ("action", "action", 330, "w", False),
                                               ("prog", "programmed", 110, "e", False),
                                               ("erase", "erases", 60, "e", False),
                                               ("read", "read", 110, "e", False),
                                               ("result", "result", 300, "w", True)):
            self.hist.heading(cid, text=text, anchor=anchor)
            self.hist.column(cid, width=px(w), anchor=anchor, stretch=stretch)
        self.hist.tag_configure("err", foreground="#eb6263")
        vsb = ttk.Scrollbar(f, orient="vertical", command=self.hist.yview)
        self.hist.configure(yscrollcommand=vsb.set)
        bar = ttk.Frame(f)
        bar.pack(side="bottom", fill="x", pady=(6, 0))
        for text, cmd in (("Restore state before", lambda: self.restore(False)),
                          ("Restore state after", lambda: self.restore(True))):
            b = ttk.Button(bar, text=text, command=cmd)
            b.pack(side="left", padx=2)
            self.busy_widgets.append(b)
        ttk.Label(bar, text="  Restoring loads that flash image and remounts (wear counters stay).",
                  foreground=INK2).pack(side="left")
        self.hist.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.hist.bind("<<TreeviewSelect>>", self.on_hist_select)

    def build_messages(self, nb):
        f = ttk.Frame(nb, padding=(8, 6))
        nb.add(f, text="Messages")
        self.msgs = tk.Text(f, font=MONO, bg=SURFACE, fg=INK, bd=0, highlightthickness=0, wrap="word",
                            padx=6, pady=4, state="disabled")
        vsb = ttk.Scrollbar(f, orient="vertical", command=self.msgs.yview)
        self.msgs.configure(yscrollcommand=vsb.set)
        self.msgs.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        for lvl, col in (("debug", INK3), ("info", INK2), ("ok", "#53c556"), ("warn", "#d28e05"),
                         ("error", "#eb6263"), ("assert", "#eb6263")):
            self.msgs.tag_configure(lvl, foreground=col)

    def draw_legend(self):
        c = self.legend
        c.delete("all")
        W = c.winfo_width()
        x, y = 10, 6
        if self.map.mode == "wear":
            d = self.display
            mx = max(d.counts) if d and d.counts else 0
            c.create_text(x, y + 8, text="erase count (device lifetime):", anchor="w", fill=INK2, font=UI_FONT)
            x += tkfont.Font(font=UI_FONT).measure("erase count (device lifetime):") + 10
            c.create_rectangle(x, y + 2, x + px(18), y + 2 + px(11), fill=SURFACE2, outline=GRID)
            c.create_text(x + px(22), y + 8, text="0", anchor="w", fill=INK2, font=UI_FONT)
            x += px(40)
            step = px(14)
            for i, col in enumerate(WEAR_RAMP):
                c.create_rectangle(x + i * step, y + 2, x + (i + 1) * step, y + 2 + px(11), fill=col, outline="")
            c.create_text(x + len(WEAR_RAMP) * step + 6, y + 8, text=f"1 … {mx}", anchor="w", fill=INK2,
                          font=UI_FONT)
            c.configure(height=y + px(22))
            return
        items = [("frame", ROLE_COLORS[r], ROLE_NAMES[r]) for r in ("super", "meta", "data")] + \
                [("fill", KIND_COLORS[k], name) for k, name in LEGEND_BYTES]
        rows_needed = 1
        fnt = tkfont.Font(font=UI_FONT)
        sw = px(11)
        for kind, col, name in items:
            tw = sw + 6 + fnt.measure(name) + px(16)
            if x + tw > W - 10:
                x = 10
                y += px(18)
                rows_needed += 1
            if kind == "frame":
                c.create_rectangle(x, y + 2, x + sw, y + 2 + sw, outline=col, width=2)
            else:
                c.create_rectangle(x, y + 2, x + sw, y + 2 + sw, fill=col, outline=GRID)
            c.create_text(x + sw + 5, y + 2 + sw // 2, text=name, anchor="w", fill=INK2, font=UI_FONT)
            x += tw
        c.configure(height=y + px(22))

    def bind_keys(self):
        def guard(fn):
            def h(e):
                if isinstance(e.widget, (tk.Entry, ttk.Entry, tk.Text, ttk.Combobox)):
                    return None
                fn()
                return "break"
            return h

        self.bind_all("<Left>", guard(lambda: self.step_op(-1)))
        self.bind_all("<Right>", guard(lambda: self.step_op(1)))
        self.bind_all("<Home>", guard(lambda: self.goto_visible(0)))
        self.bind_all("<End>", guard(lambda: self.goto_visible(None)))
        self.bind_all("<space>", guard(self.toggle_play))

    # ---- logging / status ------------------------------------------------

    def log(self, level, msg):
        self.msgs.configure(state="normal")
        stamp = time.strftime("%H:%M:%S")
        self.msgs.insert("end", f"{stamp}  {msg}\n", level)
        self.msgs.see("end")
        self.msgs.configure(state="disabled")

    def set_hover(self, text):
        self.hover.configure(text=text)

    def update_status(self):
        d = self.display
        if d is None:
            return
        used = sum(1 for b in d.view.blocks if b.role != "free")
        bc = self.geo.block_count
        mounted = "mounted" if self.fs.mounted and not self.busy else ("busy" if self.busy else "not mounted")
        sb = d.view.superblock
        sbtxt = f"disk v{sb['version']}" if sb else "no filesystem"
        self.status.configure(text=f"littlefs v{self.fs.version} · {sbtxt} · {mounted} · "
                                   f"{self.geo.block_size} B × {bc} · {used}/{bc} used")
        lim = self.geo.effective_inline_max
        self.inline_hint.configure(text=f"Files ≤ {lim} bytes are stored inline in their directory's "
                                        f"metadata block; bigger files get CTZ data blocks.")

    # ---- actions -------------------------------------------------------

    def _ensure(self, ctx):
        if not ctx.fs.mounted:
            ctx.fs.mount()

    def _fmt_mount(self, ctx):
        ctx.fs.format()
        ctx.fs.mount()

    def set_busy(self, busy):
        self.busy = busy
        for w in self.busy_widgets:
            w.state(["disabled"] if busy else ["!disabled"])
        if busy:
            self.busy_label.pack(side="right", padx=6)
            self.progress.pack(side="right")
            self.cancel_btn.pack(side="right", padx=6)
            self.progress.configure(value=0, maximum=1)
        else:
            self.busy_label.pack_forget()
            self.progress.pack_forget()
            self.cancel_btn.pack_forget()
        self.update_status()

    def run_action(self, title, fn, on_done=None):
        if self.busy:
            self.bell()
            return
        self.stop_play()
        fs = self.fs
        before = fs.image()
        stats0 = fs.stats()
        rec = Recorder(before, self.geo.block_size, CAP)
        fs.recorder = rec
        ctx = self.ctx = Ctx(self, fs)
        self.set_busy(True)
        self.busy_label.configure(text=title)

        def worker():
            result, error = None, None
            try:
                result = fn(ctx)
            except Cancelled:
                error = "cancelled"
            except LfsError as exc:
                error = str(exc)
                if exc.code == SHIM_ERR_ASSERT:
                    error += "  -> littlefs state was reset, press Mount"
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                traceback.print_exc()
            if error and fs.mounted and fs.has_open_file:
                fs._close_quietly()
            self.msgq.put(("done", title, before, rec, stats0, result, error, on_done))

        threading.Thread(target=worker, daemon=True).start()

    def finish_action(self, title, before, rec, stats0, result, error, on_done):
        fs = self.fs
        fs.recorder = None
        after = fs.image()
        stats1 = fs.stats()
        stats = {k: stats1[k] - stats0.get(k, 0) for k in stats1}
        act = Action(len(self.actions) + 1, title, before, rec, after, fs.erase_counts(), stats, error,
                     result if isinstance(result, str) else None)
        self.actions.append(act)
        if len(self.actions) > KEEP_OPS_FOR:
            old = self.actions[-KEEP_OPS_FOR - 1]
            if not old.ops_discarded:
                old.ops = []
                old.ops_discarded = True
            old.drop_cache()
        self.set_busy(False)
        self.add_history_row(act)
        if error:
            self.log("error", f"#{act.index} {title}: {error}")
        else:
            self.log("ok", f"#{act.index} {title}" + (f"  ->  {act.result}" if act.result else ""))
        if stats.get("bad_prog_bytes"):
            self.log("error", f"#{act.index}: {stats['bad_prog_bytes']} bytes were programmed over "
                              f"non-erased bits (flash can only clear bits)!")
        self.select_action(act, select_row=True)
        if on_done and not error:
            on_done(result)

    def cancel_action(self):
        if self.ctx:
            self.ctx.cancelled = True

    def poll(self):
        try:
            for _ in range(500):
                msg = self.msgq.get_nowait()
                kind = msg[0]
                if kind == "log":
                    _, lvl, text = msg
                    self.log(lvl, "littlefs: " + text)
                    if lvl in ("error", "assert"):
                        self.notebook_flash()
                elif kind == "progress":
                    _, i, n = msg
                    self.progress.configure(maximum=max(1, n), value=i)
                elif kind == "done":
                    self.finish_action(*msg[1:])
        except queue.Empty:
            pass
        self.after(40, self.poll)

    def notebook_flash(self):
        self.notebook.tab(2, text="Messages ●")

    # ---- file operations -------------------------------------------------

    def on_data_mode(self):
        mode = self.data_mode.get()
        for w in (self.size_lbl, self.size_entry, self.fill_lbl, self.fill_entry):
            w.grid_remove()
        if mode in ("Fill", "Random"):
            self.size_lbl.grid(row=1, column=2, sticky="e", padx=(6, 2))
            self.size_entry.grid(row=1, column=3, sticky="w")
            self.text.grid_remove()
            if mode == "Fill":
                self.fill_lbl.grid(row=2, column=2, sticky="e", padx=(6, 2), pady=(2, 6))
                self.fill_entry.grid(row=2, column=3, sticky="w", pady=(2, 6))
        else:
            self.text.grid()

    def get_data(self) -> bytes | None:
        mode = self.data_mode.get()
        try:
            if mode == "Text":
                return self.text.get("1.0", "end-1c").encode("utf-8")
            if mode == "Hex":
                return bytes.fromhex(re.sub(r"0x|[\s,]", "", self.text.get("1.0", "end-1c")))
            n = int(self.size_var.get(), 0)
            if not 0 <= n <= self.geo.size:
                raise ValueError(f"size must be 0..{self.geo.size}")
            if mode == "Fill":
                return bytes([int(self.fill_var.get(), 0) & 0xFF]) * n
            return random.randbytes(n)
        except ValueError as exc:
            messagebox.showerror("Data", f"Invalid data: {exc}")
            return None

    def path(self) -> str:
        p = self.path_var.get().strip() or "/"
        return p if p.startswith("/") else "/" + p

    def op_write(self, mode="trunc"):
        data = self.get_data()
        if data is None:
            return
        p = self.path()
        label = {"trunc": "write", "append": "append", "inplace": "overwrite"}[mode]

        def fn(ctx):
            self._ensure(ctx)
            ctx.fs.write_file(p, data, mode=mode)
            st = ctx.fs.stat(p)
            return f"{p} is now {st[1]} bytes" if st else None

        self.run_action(f"{label} {p} ({fmt_bytes(len(data))})", fn)

    def op_append(self):
        self.op_write("append")

    def op_inplace(self):
        self.op_write("inplace")

    def op_read(self):
        p = self.path()

        def fn(ctx):
            self._ensure(ctx)
            return ctx.fs.read_file(p)

        self.run_action(f"read {p}", fn, on_done=lambda data: self.show_data(p, data))

    def op_delete(self):
        p = self.path()
        self.run_action(f"remove {p}", lambda c: (self._ensure(c), c.fs.remove(p)))

    def op_mkdir(self):
        p = self.path()
        self.run_action(f"mkdir {p}", lambda c: (self._ensure(c), c.fs.mkdir(p)))

    def op_rename(self):
        p = self.path()
        new = simpledialog.askstring("Rename", f"Rename {p} to:", initialvalue=p, parent=self)
        if not new:
            return
        new = new if new.startswith("/") else "/" + new
        self.run_action(f"rename {p} -> {new}", lambda c: (self._ensure(c), c.fs.rename(p, new)))
        self.path_var.set(new)

    def op_truncate(self):
        p = self.path()
        size = simpledialog.askinteger("Truncate", f"Truncate {p} to how many bytes?", initialvalue=0,
                                       minvalue=0, parent=self)
        if size is None:
            return

        def fn(ctx):
            self._ensure(ctx)
            ctx.fs.file_open(p, O_RDWR)
            try:
                ctx.fs.file_truncate(size)
            except LfsError:
                ctx.fs._close_quietly()
                raise
            ctx.fs.file_close()

        self.run_action(f"truncate {p} to {size} B", fn)

    def show_data(self, path, data):
        win = tk.Toplevel(self)
        win.title(f"{path} - {len(data)} bytes")
        win.configure(bg=SURFACE)
        txt = tk.Text(win, font=MONO, bg=SURFACE, fg=INK, bd=0, width=80, height=24, padx=8, pady=6)
        txt.pack(fill="both", expand=True)
        try:
            as_text = data.decode("utf-8")
            if as_text.isprintable() or all(c.isprintable() or c in "\r\n\t" for c in as_text):
                txt.insert("end", "as text:\n", ())
                txt.insert("end", as_text[:4000] + "\n\n")
        except UnicodeDecodeError:
            pass
        txt.insert("end", "hex:\n" + hexdump(data))
        txt.configure(state="disabled")

    def run_scenario(self):
        name = self.sc_var.get()
        sc = next(s for s in SCENARIOS if s[0] == name)
        try:
            n = int(self.sc_n.get(), 0)
            if n <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Scenario", "Enter a positive number.")
            return
        if self.busy:
            self.bell()
            return
        fresh = self.sc_fresh.get()
        if fresh:
            self.fs.drop_mount()
            self.fs.load_image(b"\xff" * self.geo.size)   # memset(flash, 0xFF, FLASH_SIZE)

        def fn(ctx):
            if fresh:
                ctx.fs.format()
                ctx.fs.mount()
            else:
                self._ensure(ctx)
            return sc[1](ctx, n)

        self.run_action(f"{name.split('  ')[0]} ×{n}" + (" (fresh)" if fresh else ""), fn)

    def on_scenario(self):
        sc = next(s for s in SCENARIOS if s[0] == self.sc_var.get())
        self.sc_n.set(str(sc[2]))
        self.sc_unit.configure(text=sc[3])
        self.sc_desc.configure(text=sc[4])

    # ---- device / images -------------------------------------------------

    def device_dialog(self):
        DeviceDialog(self)

    def apply_geometry(self, geo: Geometry, image: bytes | None = None, title=None):
        self.stop_play()
        self.fs.configure(geo)          # new geometry -> fresh erased flash + zero wear
        self.geo = geo.copy()
        self.dec = D.Decoder(geo.block_size, geo.block_count)
        self.map.geo_key = None
        self.sel_block = None
        self.hl_blocks, self.hl_ranges = set(), []
        self._files_sig = None
        self.display = None
        self.cur = None
        self._tl = None
        self.actions.clear()
        self.hist.delete(*self.hist.get_children())
        self.oplist.delete(*self.oplist.get_children())
        if image is not None:
            self.fs.load_image(image)
            self.run_action(title or "load image + mount", lambda c: c.fs.mount())
        else:
            self.run_action(title or "format + mount (new device)", self._fmt_mount)

    def open_image(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(title="Open flash dump",
                                          filetypes=[("Flash images", "*.bin *.img"), ("All files", "*.*")],
                                          initialdir=str(Path(__file__).resolve().parent.parent))
        if not path:
            return
        data = Path(path).read_bytes()
        det = D.detect_geometry(data)
        if det is None:
            if len(data) == self.geo.size:
                if not messagebox.askyesno("Open image", "No littlefs superblock found. Load it with the "
                                                         "current geometry anyway?"):
                    return
                det = (self.geo.block_size, self.geo.block_count)
            else:
                messagebox.showerror("Open image", "No littlefs superblock found and the size does not match "
                                                   "the current device.")
                return
        bs, bc = det
        geo = self.geo.copy(block_size=bs, block_count=bc)
        if geo.block_size % geo.cache_size:
            geo = geo.copy(cache_size=min(geo.block_size, 64), read_size=1, prog_size=1)
        geo = geo.copy(lookahead_size=max(8, (bc + 63) // 64 * 8))
        problems = geo.validate()
        if problems:
            messagebox.showerror("Open image", "; ".join(problems))
            return
        self.log("info", f"opened {path}: block_size={bs}, block_count={bc}")
        self.apply_geometry(geo, data[:geo.size], title=f"open {Path(path).name} + mount")

    def save_image(self):
        if self.display is None:
            return
        path = filedialog.asksaveasfilename(title="Save displayed flash image", defaultextension=".bin",
                                            filetypes=[("Flash images", "*.bin")])
        if path:
            Path(path).write_bytes(self.display.img)
            self.log("info", f"saved displayed image ({fmt_bytes(len(self.display.img))}) to {path}")

    def restore(self, after: bool):
        sel = self.hist.selection()
        if not sel or self.busy:
            return
        act = self.actions[int(sel[0]) - 1]
        img = act.after() if after else act.before()
        self.fs.drop_mount()
        self.fs.load_image(img)
        self.run_action(f"restore state {'after' if after else 'before'} #{act.index} + mount",
                        lambda c: c.fs.mount())

    def cut_power(self):
        act = self.cur
        if act is None or self.busy:
            return
        pos = self.pos
        img = bytearray(self.image_at(act, pos))
        note = ""
        if self.tear.get() and pos < len(act.ops):
            nxt = next((i for i in range(pos, len(act.ops)) if act.ops[i].kind == PROG), None)
            if nxt is not None:
                for i in range(pos, nxt):
                    apply_op(img, act.ops[i], self.geo.block_size)
                half = max(1, act.ops[nxt].size // 2)
                apply_op(img, act.ops[nxt], self.geo.block_size, limit=half)
                note = f", op {act.dropped + nxt + 1} torn after {half} of {act.ops[nxt].size} bytes"
        self.fs.drop_mount()
        self.fs.load_image(bytes(img))

        def fn(ctx):
            ctx.fs.mount()
            names = []

            def walk(path):
                for name, typ, size in ctx.fs.listdir(path):
                    p = (path.rstrip("/") + "/" + name)
                    names.append(f"{p}{'/' if typ == 2 else f' ({size} B)'}")
                    if typ == 2:
                        walk(p)
            walk("/")
            return "remounted OK: " + (", ".join(names[:8]) + (" …" if len(names) > 8 else "") or "empty")

        self.run_action(f"⚡ power cut after op {act.dropped + pos}/{act.dropped + len(act.ops)} of "
                        f"#{act.index}{note} -> remount", fn)

    # ---- timeline --------------------------------------------------------

    def image_at(self, act: Action, pos: int) -> bytes:
        n = len(act.ops)
        if pos >= n:
            return act.after()
        tl = self._tl
        bs = self.geo.block_size
        if tl is None or tl["act"] is not act:
            base = act.base()
            tl = self._tl = {"act": act, "ckpt": {0: base}, "pos": 0, "img": bytearray(base)}
        if pos < tl["pos"]:
            k = max(c for c in tl["ckpt"] if c <= pos)
            tl["pos"], tl["img"] = k, bytearray(tl["ckpt"][k])
        img = tl["img"]
        for i in range(tl["pos"], pos):
            apply_op(img, act.ops[i], bs)
            if (i + 1) % 400 == 0:
                tl["ckpt"].setdefault(i + 1, bytes(img))
        tl["pos"] = pos
        return bytes(img)

    def counts_at(self, act: Action, pos: int):
        counts = list(act.counts_after)
        for op in act.ops[pos:]:
            if op.kind == ERASE:
                counts[op.block] -= 1
        return counts

    def select_action(self, act: Action, select_row=False):
        self.stop_play()
        self.cur = act
        self._tl = None
        self.rebuild_oplist(keep_pos=False)
        if select_row and self.hist.exists(str(act.index)):
            self.hist.selection_set(str(act.index))
            self.hist.see(str(act.index))
        s = act.stats
        prog = s.get("prog_bytes", 0)
        uw = act.user_written
        amp = f"   ·   {fmt_bytes(uw)} of user data -> {fmt_bytes(prog)} programmed ({prog / uw:.1f}×)" if uw else ""
        drop = f"   ·   timeline shows the last {len(act.ops)} ops ({act.dropped} older ops folded)" \
            if act.dropped else ""
        if act.ops_discarded:
            drop = "   ·   op log discarded (old action) - before/after images only"
        self.summary.configure(
            text=f"#{act.index} {act.title}:   {s.get('erase_ops', 0)} erases   ·   "
                 f"{s.get('prog_ops', 0)} progs ({fmt_bytes(prog)})   ·   {s.get('read_ops', 0)} reads "
                 f"({fmt_bytes(s.get('read_bytes', 0))})   ·   {s.get('sync_ops', 0)} syncs{amp}{drop}"
                 + (f"\nERROR: {act.error}" if act.error else "")
                 + (f"\nresult: {act.result}" if act.result and not act.error else ""),
            foreground="#eb6263" if act.error else INK2)
        self.set_position(len(act.ops))

    def rebuild_oplist(self, keep_pos=True):
        act = self.cur
        tv = self.oplist
        tv.delete(*tv.get_children())
        if act is None:
            return
        show_reads = self.show_reads.get()
        self.visible = [i for i, op in enumerate(act.ops) if show_reads or op.kind != READ]
        end_view = self.dec.decode(act.after())
        notes = {}

        def note(b):
            r = notes.get(b)
            if r is None:
                bi = end_view.blocks[b]
                if bi.role == "super":
                    r = (f"superblock/root pair {D.fmt_pair(bi.mdir.pair)}" if bi.mdir.path == "/"
                         else f"superblock anchor {D.fmt_pair(bi.mdir.pair)}")
                elif bi.role == "meta":
                    r = f"dir {bi.owner} pair {D.fmt_pair(bi.mdir.pair)}"
                elif bi.role == "data":
                    r = f"{bi.owner} data [CTZ {bi.ctz[1]}]"
                else:
                    r = "free afterwards" if bi.sub == "erased" else "garbage afterwards"
                notes[b] = r
            return r

        last_phase = None
        parity = 0
        rows = []
        for i in self.visible:
            op = act.ops[i]
            if op.phase != last_phase:
                parity ^= 1
                call = act.phases[op.phase] if 0 <= op.phase < len(act.phases) else ""
                last_phase = op.phase
            else:
                call = ""
            if op.kind == READ:
                rng = f"0x{op.off:x}..0x{op.off + op.size - 1:x}" + (f" ({op.count}×)" if op.count > 1 else "")
            elif op.kind == PROG:
                rng = f"0x{op.off:x} +{op.size}"
            elif op.kind == ERASE:
                rng = "whole block -> 0xFF"
            else:
                rng = ""
            rows.append((str(i), (act.dropped + i + 1, call, OP_LABEL[op.kind],
                                  "" if op.kind == SYNC else op.block, rng,
                                  "" if op.kind == SYNC else note(op.block)),
                         ("odd" if parity else "even", f"op{op.kind}")))
        self._pending_rows = rows
        self._insert_rows(0)
        n = len(act.ops)
        self.scale.configure(to=max(1, n))
        if keep_pos:
            self.set_position(self.pos)

    def _insert_rows(self, start):
        rows = self._pending_rows
        tv = self.oplist
        end = min(len(rows), start + 1500)
        for iid, vals, tags in rows[start:end]:
            tv.insert("", "end", iid=iid, values=vals, tags=tags)
        if end < len(rows):
            self.after(1, lambda: self._insert_rows(end) if self._pending_rows is rows else None)
        else:
            self._sync_op_selection()

    def set_position(self, pos):
        act = self.cur
        if act is None:
            return
        n = len(act.ops)
        pos = max(0, min(n, pos))
        self.pos = pos
        img = self.image_at(act, pos)
        view = self.dec.decode(img)
        counts = self.counts_at(act, pos)
        cur_op = act.ops[pos - 1] if pos > 0 else None
        activity = {}
        for op in act.ops[:pos]:
            if op.kind == SYNC:
                continue
            a = activity.get(op.block)
            if a is None:
                a = activity[op.block] = {READ: 0, PROG: 0, ERASE: 0}
            a[op.kind] += 1
        self.display = Display(self.dec, img, view, counts, cur_op, activity)
        if self.sel_block is None or self.sel_block >= self.geo.block_count:
            sb = view.root.mdirs[0] if view.root and view.root.mdirs else None
            self.sel_block = sb.active if sb and sb.active is not None else 0
        if self.map.geo_key is None or not self.map.items:
            self.map.relayout()
        else:
            self.map.draw()
        self.inspector.show(self.sel_block)
        self.update_files(view)
        self.update_status()
        self._updating_scale = True
        self.scale.set(pos)
        self._updating_scale = False
        tot = act.dropped + n
        where = "end state" if pos == n else ("before first op" if pos == 0 else f"after op {act.dropped + pos}")
        self.pos_label.configure(text=f"{where}   ({act.dropped + pos} / {tot})")
        self.op_detail.configure(text=self.describe_op(act, pos))
        self._sync_op_selection()
        if view.errors and pos == n:
            for e in view.errors[:3]:
                if e != "not formatted":
                    self.log("warn", "decoder: " + e)

    def _sync_op_selection(self):
        act = self.cur
        if act is None:
            return
        iid = str(self.pos - 1)
        self._syncing = True
        try:
            if self.pos > 0 and self.oplist.exists(iid):
                self.oplist.selection_set(iid)
                self.oplist.see(iid)
            else:
                self.oplist.selection_remove(*self.oplist.selection())
        finally:
            self.after_idle(lambda: setattr(self, "_syncing", False))

    def describe_op(self, act, pos):
        if pos == 0:
            return "State before the action. Step forward (▶ or →) to watch littlefs work, op by op."
        op = act.ops[pos - 1]
        d = self.display
        bi = d.view.blocks[op.block] if op.kind != SYNC else None
        phase = act.phases[op.phase] if 0 <= op.phase < len(act.phases) else ""
        head = f"{phase}:  " if phase else ""
        if op.kind == SYNC:
            return head + "sync - littlefs asks the device to flush; everything before this is durable."
        if op.kind == ERASE:
            return head + (f"erase block {op.block}: all {self.geo.block_size} bytes back to 0xFF. "
                           f"littlefs erases a block right before reusing it (compaction, relocation or new data).")
        if op.kind == READ:
            return head + (f"read {op.nbytes} bytes of block {op.block} in {op.count} call(s) "
                           f"(range 0x{op.off:x}..0x{op.off + op.size - 1:x}) - {block_title(bi, d.view)}")
        regs = d.regions(op.block)
        hit = []
        for s, e, k, label in regs:
            if s < op.off + op.size and e > op.off and k not in (D.K_PAD,):
                hit.append(label)
        what = "; ".join(dict.fromkeys(hit)) if hit else "bytes not (yet) part of a committed structure"
        if len(what) > 600:
            what = what[:600] + " …"
        return head + f"prog {op.size} bytes at block {op.block} + 0x{op.off:x}:  {what}"

    def on_scale(self, val):
        if getattr(self, "_updating_scale", False) or self.cur is None:
            return
        pos = int(round(float(val)))
        if pos != self.pos:
            self.set_position(pos)

    def on_op_select(self, _=None):
        if getattr(self, "_syncing", False):
            return
        sel = self.oplist.selection()
        if sel:
            pos = int(sel[0]) + 1
            if pos != self.pos:
                self.stop_play()
                self.set_position(pos)
                op = self.cur.ops[pos - 1]
                if op.kind != SYNC and op.block != self.sel_block:
                    self.select_block(op.block, quiet=True)

    def step_op(self, delta):
        act = self.cur
        if act is None:
            return
        vis = self.visible
        if delta > 0:
            nxt = next((i + 1 for i in vis if i + 1 > self.pos), None)
            if nxt is None:
                nxt = len(act.ops)
        else:
            prev = [i + 1 for i in vis if i + 1 < self.pos]
            nxt = prev[-1] if prev else 0
        if nxt != self.pos:
            self.set_position(nxt)
            op = act.ops[nxt - 1] if nxt > 0 else None
            if op is not None and op.kind != SYNC and op.kind != READ:
                self.select_block(op.block, quiet=True)
        return nxt

    def goto_visible(self, which):
        if self.cur is None:
            return
        self.stop_play()
        self.set_position(0 if which == 0 else len(self.cur.ops))

    def toggle_play(self):
        if self.playing:
            self.stop_play()
            return
        if self.cur is None or not self.cur.ops:
            return
        if self.pos >= len(self.cur.ops):
            self.set_position(0)
        self.playing = True
        self.play_btn.configure(text="❚❚ Pause")
        self._tick()

    def _tick(self):
        if not self.playing:
            return
        before = self.pos
        self.step_op(1)
        if self.pos >= len(self.cur.ops) or self.pos == before:
            self.stop_play()
            return
        delay = {"slow": 700, "normal": 220, "fast": 60, "max": 1}[self.speed.get()]
        self.after(delay, self._tick)

    def stop_play(self):
        self.playing = False
        if hasattr(self, "play_btn"):
            self.play_btn.configure(text="▷ Play")

    # ---- history ---------------------------------------------------------

    def add_history_row(self, act):
        s = act.stats
        self.hist.insert("", "end", iid=str(act.index),
                         values=(act.index, act.title,
                                 f"{s.get('prog_ops', 0)} / {fmt_bytes(s.get('prog_bytes', 0))}",
                                 s.get("erase_ops", 0),
                                 f"{s.get('read_ops', 0)} / {fmt_bytes(s.get('read_bytes', 0))}",
                                 act.error or act.result or "ok"),
                         tags=("err",) if act.error else ())
        self.hist.see(str(act.index))

    def on_hist_select(self, _=None):
        sel = self.hist.selection()
        if not sel:
            return
        act = self.actions[int(sel[0]) - 1]
        if act is not self.cur:
            self.select_action(act)

    # ---- selection / highlight ------------------------------------------

    def select_block(self, b, focus_off=None, quiet=False):
        self.sel_block = b
        if not quiet:
            self.hl_blocks, self.hl_ranges = set(), []
        self.inspector.show(b)
        if focus_off is not None:
            self.inspector.select_offset(focus_off)
        self.map.draw()

    def set_highlight(self, blocks, ranges, from_inspector=False):
        self.hl_blocks = set(blocks)
        self.hl_ranges = list(ranges)
        if from_inspector:
            self.inspector.apply_highlight()
        self.map.draw_overlays()

    def on_view_mode(self):
        self.map.mode = self.view_mode.get()
        self.map.draw()
        self.draw_legend()

    # ---- files tree ------------------------------------------------------

    def update_files(self, view: D.FsView):
        sig = (tuple((e.path, e.size, e.struct, e.ctz_head, e.mdir.pair) for e in view.entries),
               tuple(view.errors), view.superblock is not None)
        if sig == self._files_sig:
            return
        self._files_sig = sig
        tv = self.files
        sel = tv.selection()
        sel_path = self._file_items.get(sel[0]) if sel else None
        tv.delete(*tv.get_children())
        self._file_items = {}
        if view.root is None:
            tv.insert("", "end", text="(no filesystem)", values=("", "; ".join(view.errors)), tags=("err",))
            return
        sb = view.superblock
        iid = tv.insert("", "end", text="superblock", values=("", f"v{sb['version']} · {D.fmt_pair(sb['pair'])}"),
                        tags=("sb",))
        self._file_items[iid] = ("sb", None)
        root_mdirs = view.root.mdirs
        root_iid = tv.insert("", "end", text="/", open=True,
                             values=("", " + ".join(D.fmt_pair(m.pair) for m in root_mdirs)), tags=("dir",))
        self._file_items[root_iid] = ("dir", view.root)

        def add(parent, node):
            for ch in node.children:
                if isinstance(ch, D.DirNode):
                    e = ch.entry
                    i = tv.insert(parent, "end", text=e.name + "/", open=True,
                                  values=("", " + ".join(D.fmt_pair(m.pair) for m in ch.mdirs)), tags=("dir",))
                    self._file_items[i] = ("dir", ch)
                    add(i, ch)
                else:
                    e = ch
                    if e.struct == "inline":
                        where, tag = f"inline in blk {e.mdir.active}", "inline"
                    elif e.struct == "ctz":
                        nb = len(e.ctz_blocks)
                        where, tag = f"CTZ {nb} blk{'s' if nb != 1 else ''}, head {e.ctz_head}", "ctz"
                    else:
                        where, tag = "empty (no struct)", "inline"
                    i = tv.insert(parent, "end", text=e.name, values=(e.size, where), tags=(tag,))
                    self._file_items[i] = ("file", e)

        add(root_iid, view.root)
        if view.errors and view.errors != ["not formatted"]:
            tv.insert("", "end", text="decoder", values=("", "; ".join(view.errors)[:200]), tags=("err",))
        if sel_path:
            for k, v in self._file_items.items():
                if v[1] is not None and getattr(v[1], "path", None) == getattr(sel_path[1], "path", "?"):
                    tv.selection_set(k)
                    break

    def on_file_select(self, _=None):
        sel = self.files.selection()
        if not sel or self.display is None:
            return
        kind, obj = self._file_items.get(sel[0], (None, None))
        if kind == "file":
            e: D.Entry = obj
            blocks = set(e.mdir.blocks) | {cb[0] for cb in e.ctz_blocks}
            ranges = [(e.mdir.active, t.off, t.data_end) for t in e.tags]
            self.path_var.set(e.path)
            self.sel_block = e.mdir.active
            self.inspector.show(e.mdir.active)
            self.set_highlight(blocks, ranges, from_inspector=True)
            self.map.draw()
        elif kind == "dir":
            node: D.DirNode = obj
            blocks = {b for m in node.mdirs for b in m.blocks if b is not None}
            ranges = []
            if node.entry is not None:
                e = node.entry
                ranges = [(e.mdir.active, t.off, t.data_end) for t in e.tags]
                self.path_var.set(node.path + "/")
            if node.mdirs and node.mdirs[0].active is not None:
                self.sel_block = node.mdirs[0].active
                self.inspector.show(self.sel_block)
            self.set_highlight(blocks, ranges, from_inspector=True)
            self.map.draw()
        elif kind == "sb":
            self.select_block(0 if self.display.view.blocks[0].sub == "active" else 1)

    def on_file_double(self, _=None):
        sel = self.files.selection()
        kind, obj = self._file_items.get(sel[0], (None, None)) if sel else (None, None)
        if kind == "file" and not self.busy:
            self.path_var.set(obj.path)
            self.op_read()


# --------------------------------------------------------------------------
# device dialog
# --------------------------------------------------------------------------

class DeviceDialog(tk.Toplevel):
    FIELDS = [
        ("block_size", "block_size", "erase block size in bytes"),
        ("block_count", "block_count", "number of erase blocks"),
        ("read_size", "read_size", "minimum read unit"),
        ("prog_size", "prog_size", "minimum program unit (commits are padded to this)"),
        ("cache_size", "cache_size", "read/prog cache; also caps inline files"),
        ("lookahead_size", "lookahead_size", "allocator bitmap bytes (8 blocks per byte)"),
        ("block_cycles", "block_cycles", "erases before a metadata pair is relocated (-1 = off)"),
        ("inline_max", "inline_max", "0 = default (min(cache, block/8)), -1 = never inline"),
        ("compact_thresh", "compact_thresh", "0 = default, -1 = never compact early"),
        ("metadata_max", "metadata_max", "0 = block_size"),
    ]

    def __init__(self, app: App):
        super().__init__(app)
        self.app = app
        self.title("Emulated flash device")
        self.configure(bg=SURFACE)
        self.transient(app)
        f = ttk.Frame(self, padding=12)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="Preset").grid(row=0, column=0, sticky="w")
        self.preset = tk.StringVar(value="")
        cb = ttk.Combobox(f, textvariable=self.preset, values=[p[0] for p in DEVICE_PRESETS], state="readonly",
                          width=44)
        cb.grid(row=0, column=1, columnspan=2, sticky="ew", pady=(0, 8))
        cb.bind("<<ComboboxSelected>>", lambda e: self.load_preset())
        self.vars = {}
        for i, (key, label, hint) in enumerate(self.FIELDS, start=1):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=1)
            v = tk.StringVar(value=str(getattr(app.geo, key)))
            ttk.Entry(f, textvariable=v, width=10).grid(row=i, column=1, sticky="w", pady=1)
            ttk.Label(f, text=hint, foreground=INK2).grid(row=i, column=2, sticky="w", padx=8)
            self.vars[key] = v
        self.err = ttk.Label(f, text="", foreground="#eb6263", wraplength=520)
        self.err.grid(row=len(self.FIELDS) + 1, column=0, columnspan=3, sticky="w", pady=6)
        bar = ttk.Frame(f)
        bar.grid(row=len(self.FIELDS) + 2, column=0, columnspan=3, sticky="e")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right", padx=2)
        ttk.Button(bar, text="Apply (erases flash + formats)", style="Accent.TButton",
                   command=self.apply).pack(side="right", padx=2)
        ttk.Button(bar, text="Reset wear counters", command=self.reset_wear).pack(side="left", padx=2)

    def load_preset(self):
        geo = next(p[1] for p in DEVICE_PRESETS if p[0] == self.preset.get())
        for key, v in self.vars.items():
            v.set(str(getattr(geo, key)))

    def apply(self):
        try:
            vals = {k: int(v.get(), 0) for k, v in self.vars.items()}
        except ValueError:
            self.err.configure(text="All fields must be integers.")
            return
        geo = Geometry(**vals)
        problems = geo.validate()
        if problems:
            self.err.configure(text="\n".join(problems))
            return
        if self.app.busy:
            self.err.configure(text="Busy - wait for the current action to finish.")
            return
        self.destroy()
        self.app.log("info", f"device: {geo}")
        self.app.apply_geometry(geo)

    def reset_wear(self):
        self.app.fs.reset_wear()
        self.app.log("info", "wear counters reset")
        if self.app.cur:
            self.app.cur.counts_after = self.app.fs.erase_counts()
            self.app.set_position(self.app.pos)


# --------------------------------------------------------------------------
# style
# --------------------------------------------------------------------------

def setup_style(root):
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=SURFACE, foreground=INK, fieldbackground=SURFACE2, bordercolor=GRID,
                 lightcolor=SURFACE, darkcolor=SURFACE, troughcolor=BG, focuscolor=SELECT,
                 selectbackground=SELECT, selectforeground=INK, insertcolor=INK, font=UI_FONT,
                 arrowcolor=INK2)
    st.configure("TFrame", background=SURFACE)
    st.configure("Plane.TFrame", background=BG)
    st.configure("Bar.TFrame", background=BG)
    st.configure("Bar.TLabel", background=BG, foreground=INK2)
    st.configure("BarInfo.TLabel", background=BG, foreground=INK2)
    st.configure("TLabel", background=SURFACE, foreground=INK)
    st.configure("TButton", background=SURFACE3, foreground=INK, padding=(8, 3), bordercolor=GRID,
                 lightcolor=SURFACE3, darkcolor=SURFACE3)
    st.map("TButton", background=[("disabled", SURFACE2), ("pressed", "#3a3a3a"), ("active", "#353535")],
           foreground=[("disabled", INK3)])
    st.configure("Accent.TButton", background=SELECT, lightcolor=SELECT, darkcolor=SELECT)
    st.map("Accent.TButton", background=[("disabled", SURFACE2), ("pressed", "#1757ac"), ("active", "#2370cd")])
    st.configure("TEntry", fieldbackground=SURFACE2, foreground=INK, insertcolor=INK, bordercolor=GRID,
                 lightcolor=SURFACE2, darkcolor=SURFACE2)
    st.configure("TCombobox", fieldbackground=SURFACE2, background=SURFACE3, foreground=INK, bordercolor=GRID,
                 lightcolor=SURFACE2, darkcolor=SURFACE2, arrowcolor=INK2)
    st.map("TCombobox", fieldbackground=[("readonly", SURFACE2)], foreground=[("readonly", INK)],
           selectbackground=[("readonly", SURFACE2)], selectforeground=[("readonly", INK)])
    root.option_add("*TCombobox*Listbox.background", SURFACE2)
    root.option_add("*TCombobox*Listbox.foreground", INK)
    root.option_add("*TCombobox*Listbox.selectBackground", SELECT)
    root.option_add("*TCombobox*Listbox.font", UI_FONT)
    st.configure("TCheckbutton", background=SURFACE, foreground=INK, indicatorbackground=SURFACE2,
                 indicatorforeground=INK)
    st.map("TCheckbutton", background=[("active", SURFACE)], indicatorbackground=[("selected", SELECT)])
    st.configure("TRadiobutton", background=SURFACE, foreground=INK, indicatorbackground=SURFACE2)
    st.configure("Bar.TRadiobutton", background=BG, foreground=INK)
    st.map("Bar.TRadiobutton", background=[("active", BG)], indicatorbackground=[("selected", SELECT)])
    st.configure("TLabelframe", background=SURFACE, bordercolor=GRID, lightcolor=SURFACE, darkcolor=SURFACE)
    st.configure("TLabelframe.Label", background=SURFACE, foreground=INK2, font=UI_BOLD)
    st.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, foreground=INK, rowheight=px(19),
                 bordercolor=GRID, lightcolor=SURFACE, darkcolor=SURFACE)
    st.map("Treeview", background=[("selected", SELECT)], foreground=[("selected", "#ffffff")])
    st.configure("Treeview.Heading", background=SURFACE2, foreground=INK2, bordercolor=GRID, relief="flat",
                 lightcolor=SURFACE2, darkcolor=SURFACE2, font=UI_FONT)
    st.map("Treeview.Heading", background=[("active", SURFACE3)])
    st.configure("TNotebook", background=BG, bordercolor=GRID, lightcolor=BG, darkcolor=BG, tabmargins=(4, 4, 0, 0))
    st.configure("TNotebook.Tab", background=SURFACE2, foreground=INK2, padding=(12, 4), bordercolor=GRID,
                 lightcolor=SURFACE2, darkcolor=SURFACE2)
    st.map("TNotebook.Tab", background=[("selected", SURFACE)], foreground=[("selected", INK)],
           lightcolor=[("selected", SURFACE)])
    st.configure("TPanedwindow", background=BG)
    st.configure("Sash", sashthickness=5, background=BG, lightcolor=BG, darkcolor=BG, bordercolor=BG)
    st.configure("Vertical.TScrollbar", background=SURFACE3, troughcolor=SURFACE, bordercolor=SURFACE,
                 lightcolor=SURFACE3, darkcolor=SURFACE3, arrowcolor=INK2)
    st.configure("Horizontal.TScale", background=SURFACE3, troughcolor=BG, bordercolor=GRID,
                 lightcolor=SURFACE3, darkcolor=SURFACE3)
    st.configure("Horizontal.TProgressbar", background=SELECT, troughcolor=SURFACE2, bordercolor=GRID,
                 lightcolor=SELECT, darkcolor=SELECT)
    st.configure("TSeparator", background=GRID)


def main():
    if sys.platform == "win32":
        try:  # crisp rendering on scaled displays instead of bitmap-stretched blur
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
