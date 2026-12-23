"""
Pure-Python decoder for the littlefs v2 on-disk format (disk version 2.0/2.1).

It works on a raw flash image, so it can explain *any* moment in time,
including half-finished operations that the GUI reconstructs from the op log.
The parsing mirrors lfs_dir_fetchmatch() in external/littlefs/lfs.c:

  metadata block = [rev:le32] then a log of commits; each commit is a run of
  tags, XOR-chained with the previous tag and stored big-endian, closed by a
  CCRC tag whose CRC covers everything since the previous commit.

  tag (32 bit) = [valid:1][type:11][id:10][length:10]

Files <= inline_max live inside the metadata log (INLINESTRUCT); larger files
are stored in a CTZ skip-list of blocks (CTZSTRUCT -> head block + size).
"""
from __future__ import annotations

import struct
import zlib
from bisect import bisect_right
from dataclasses import dataclass, field

M32 = 0xFFFFFFFF
BLOCK_NULL = 0xFFFFFFFF
BLOCK_INLINE = 0xFFFFFFFE

# ---- byte region kinds (drive colors in the GUI) ---------------------------
(K_ERASED, K_STALE, K_REV, K_TAG, K_NAME, K_STRUCT, K_INLINE, K_SUPER, K_TAIL,
 K_CRC, K_PAD, K_OLD, K_TORN, K_CTZ_PTR, K_CTZ_DATA, K_ATTR, K_SPLICE,
 K_GSTATE) = range(18)

KIND_NAMES = {
    K_ERASED: "erased (0xFF)",
    K_STALE: "stale / unreferenced data",
    K_REV: "revision count",
    K_TAG: "tag header",
    K_NAME: "name",
    K_STRUCT: "dir / CTZ pointer struct",
    K_INLINE: "inline file data",
    K_SUPER: "superblock entry",
    K_TAIL: "tail pointer",
    K_CRC: "commit CRC",
    K_PAD: "padding",
    K_OLD: "superseded (garbage until compaction)",
    K_TORN: "uncommitted / torn write",
    K_CTZ_PTR: "skip-list pointer",
    K_CTZ_DATA: "file data",
    K_ATTR: "user attribute",
    K_SPLICE: "create / delete",
    K_GSTATE: "global state delta",
}

# byte value -> kind for areas outside any structure
FREE_TABLE = bytes([K_STALE] * 255 + [K_ERASED])

TYPE_NAMES = {
    0x001: "REG", 0x002: "DIR", 0x0FF: "SUPERBLOCK",
    0x200: "DIRSTRUCT", 0x201: "INLINESTRUCT", 0x202: "CTZSTRUCT",
    0x401: "CREATE", 0x4FF: "DELETE",
    0x600: "SOFTTAIL", 0x601: "HARDTAIL",
    0x7FF: "MOVESTATE", 0x5FF: "FCRC",
}


def lfs_crc(crc: int, data) -> int:
    """littlefs' CRC-32 (poly 0x04c11db7 reflected, no final xor)."""
    return (~zlib.crc32(data, (~crc) & M32)) & M32


def le32(buf, off: int) -> int:
    return int.from_bytes(buf[off:off + 4], "little")


def scmp(a: int, b: int) -> int:
    d = (a - b) & M32
    return d - (1 << 32) if d & 0x80000000 else d


def popc(x: int) -> int:
    return bin(x).count("1")


def ctz(x: int) -> int:
    return (x & -x).bit_length() - 1


def ctz_index(block_size: int, off: int) -> tuple[int, int]:
    """lfs_ctz_index: which CTZ block holds file byte `off`, and where in it."""
    b = block_size - 2 * 4
    i = off // b
    if i == 0:
        return 0, off
    i = (off - 4 * (popc(i - 1) + 2)) // b
    return i, off - b * i - 4 * popc(i)


def ctz_pointer_count(index: int) -> int:
    return ctz(index) + 1 if index else 0


def fmt_pair(p) -> str:
    return "{%d, %d}" % (p[0], p[1]) if p else "{null}"


def printable(data: bytes, limit: int = 24) -> str:
    s = data[:limit]
    if s and all(32 <= c < 127 for c in s):
        txt = '"' + s.decode("ascii") + '"'
    else:
        txt = s.hex(" ")
    return txt + ("…" if len(data) > limit else "")


# --------------------------------------------------------------------------
# metadata logs
# --------------------------------------------------------------------------

@dataclass(slots=True)
class Tag:
    off: int            # offset of the 4-byte tag header in the block
    tag: int            # decoded tag (after the XOR chain)
    commit: int         # index of the commit this tag belongs to
    committed: bool = False
    live: bool = False  # still current after replaying the log
    crc_ok: bool | None = None
    crc_calc: int = 0
    crc_stored: int = 0

    @property
    def type1(self) -> int:
        return (self.tag & 0x70000000) >> 20

    @property
    def type3(self) -> int:
        return (self.tag & 0x7FF00000) >> 20

    @property
    def chunk(self) -> int:
        return (self.tag & 0x0FF00000) >> 20

    @property
    def id(self) -> int:
        return (self.tag & 0x000FFC00) >> 10

    @property
    def size(self) -> int:
        return self.tag & 0x3FF

    @property
    def is_delete(self) -> bool:
        return (self.tag & 0x3FF) == 0x3FF

    @property
    def dsize(self) -> int:
        return tag_dsize(self.tag)

    @property
    def data_start(self) -> int:
        return self.off + 4

    @property
    def data_end(self) -> int:
        return self.off + self.dsize

    @property
    def is_crc(self) -> bool:
        return self.type1 == 0x500

    @property
    def name(self) -> str:
        t3 = self.type3
        if t3 in TYPE_NAMES:
            return TYPE_NAMES[t3]
        t1 = self.type1
        if t1 == 0x500:
            return "CCRC"
        if t1 == 0x300:
            return f"USERATTR 0x{t3 & 0xFF:02x}"
        return {0x000: "NAME", 0x100: "FROM", 0x200: "STRUCT", 0x400: "SPLICE",
                0x600: "TAIL", 0x700: "GSTATE"}.get(t1, f"0x{t3:03x}")


def tag_dsize(tag: int) -> int:
    isdel = (tag & 0x3FF) == 0x3FF
    return 4 + ((tag + isdel) & 0x3FF)


@dataclass
class Commit:
    index: int
    start: int
    end: int
    crc_ok: bool
    tags: list


@dataclass
class MetaLog:
    block: int
    rev: int
    tags: list
    commits: list
    end: int            # offset just past the last valid commit (0 = none)
    stop_off: int       # where parsing stopped
    stop_reason: str

    @property
    def valid(self) -> bool:
        return self.end > 0


def parse_metalog(buf, block: int, block_size: int) -> MetaLog:
    """Walk a metadata block's commit log the same way lfs_dir_fetchmatch does."""
    rev = le32(buf, 0)
    crc = lfs_crc(0xFFFFFFFF, buf[0:4])
    off = 0
    ptag = 0xFFFFFFFF
    tags: list[Tag] = []
    pending: list[Tag] = []
    commits: list[Commit] = []
    end = 0
    commit_start = 0
    reason = "end of block"

    while True:
        off += tag_dsize(ptag)
        if off + 4 > block_size:
            reason = "end of block"
            break
        raw = buf[off:off + 4]
        crc = lfs_crc(crc, raw)
        tag = int.from_bytes(raw, "big") ^ ptag
        if tag & 0x80000000:
            reason = "erased / invalid tag (next commit not yet programmed)"
            break
        if off + tag_dsize(tag) > block_size:
            reason = "tag runs past end of block"
            break
        ptag = tag
        t = Tag(off, tag, len(commits))
        pending.append(t)

        if (tag & 0x78000000) >> 20 == 0x500:  # CCRC
            dcrc = le32(buf, off + 4)
            t.crc_calc, t.crc_stored = crc, dcrc
            t.crc_ok = crc == dcrc
            if not t.crc_ok:
                reason = "CRC mismatch (torn or interrupted commit)"
                break
            ptag ^= (((tag & 0x0FF00000) >> 20) & 1) << 31
            for p in pending:
                p.committed = True
            tags.extend(pending)
            end = off + tag_dsize(tag)
            commits.append(Commit(len(commits), commit_start, end, True, pending))
            pending = []
            commit_start = end
            crc = 0xFFFFFFFF
            continue

        crc = lfs_crc(crc, buf[off + 4:off + tag_dsize(tag)])

    if pending:
        tags.extend(pending)
        commits.append(Commit(len(commits), commit_start, pending[-1].data_end, False, pending))
    return MetaLog(block, rev, tags, commits, end, off, reason)


@dataclass
class Mdir:
    pair: tuple                 # pair as referenced
    active: int | None          # block holding the current revision
    inactive: int
    log: MetaLog | None
    other: MetaLog | None       # parse of the inactive block (for display)
    entries: list = field(default_factory=list)   # id -> {key: Tag}
    tail: tuple | None = None
    split: bool = False
    gdelta: bytes | None = None
    path: str | None = None     # directory this mdir belongs to
    has_superblock: bool = False

    @property
    def blocks(self) -> tuple:
        return (self.active, self.inactive) if self.active is not None else self.pair


def replay(log: MetaLog, buf) -> tuple[list, Tag | None, Tag | None]:
    """Forward-replay committed tags into per-id attributes; mark live tags."""
    entries: list[dict] = []
    tail_tag = None
    gtag = None
    for t in log.tags:
        if not t.committed:
            break
        t1 = t.type1
        if t1 == 0x500:
            continue
        if t1 == 0x400:
            if t.type3 == 0x401:      # CREATE: insert a new id, shifting the rest up
                while len(entries) < t.id:
                    entries.append({})
                entries.insert(t.id, {})
            elif t.type3 == 0x4FF:    # DELETE: remove the id, shifting the rest down
                if t.id < len(entries):
                    del entries[t.id]
            continue
        if t1 == 0x600:
            tail_tag = t
            continue
        if t1 == 0x700:
            gtag = t
            continue
        if t.id == 0x3FF:
            continue
        while len(entries) <= t.id:
            entries.append({})
        # names are matched with mask 0x780, structs with 0x700, attrs exactly
        key = (t.type3 & 0x780) if t1 == 0x000 else (0x200 if t1 == 0x200 else t.type3)
        if t.is_delete:
            entries[t.id].pop(key, None)
        else:
            entries[t.id][key] = t

    for e in entries:
        for t in e.values():
            t.live = True
    for t in (tail_tag, gtag):
        if t is not None:
            t.live = True
    return entries, tail_tag, gtag


# --------------------------------------------------------------------------
# filesystem view
# --------------------------------------------------------------------------

@dataclass
class Entry:
    name: str
    type3: int                  # 0x001 file, 0x002 dir
    id: int
    mdir: Mdir
    tags: list                  # live tags of this entry
    path: str = ""
    struct: str | None = None   # 'inline' | 'ctz' | 'dir'
    size: int = 0
    ctz_head: int | None = None
    dir_pair: tuple | None = None
    inline_range: tuple | None = None
    ctz_blocks: list = field(default_factory=list)  # [(block, index, file_off, data_start, data_end)]
    moving: bool = False

    @property
    def is_dir(self) -> bool:
        return self.type3 == 0x002


@dataclass
class DirNode:
    path: str
    entry: Entry | None
    mdirs: list = field(default_factory=list)
    children: list = field(default_factory=list)   # Entry or DirNode


@dataclass
class BlockInfo:
    block: int
    role: str = "free"          # 'super' | 'meta' | 'data' | 'free'
    sub: str = ""               # meta: 'active'/'inactive'; free: 'erased'/'stale'
    owner: str = ""
    mdir: Mdir | None = None
    entry: Entry | None = None
    ctz: tuple | None = None    # (block, index, file_off, data_start, data_end)
    conflicts: list = field(default_factory=list)


@dataclass
class FsView:
    block_size: int
    block_count: int
    superblock: dict | None
    mdirs: list
    root: DirNode | None
    entries: list
    blocks: list
    gstate: tuple
    errors: list

    def entry_by_path(self, path: str) -> Entry | None:
        for e in self.entries:
            if e.path == path:
                return e
        return None


class Decoder:
    """Decodes flash images for one geometry; caches per-block parses."""

    def __init__(self, block_size: int, block_count: int):
        self.bs = block_size
        self.bc = block_count
        self._cache: dict[tuple, MetaLog] = {}

    def block(self, img, b: int):
        return img[b * self.bs:(b + 1) * self.bs]

    def metalog(self, img, b: int) -> MetaLog:
        data = bytes(self.block(img, b))
        key = (b, data)
        log = self._cache.get(key)
        if log is None:
            if len(self._cache) > 4096:
                self._cache.clear()
            log = parse_metalog(data, b, self.bs)
            # live flags are recomputed by replay(); a cached log is replayed again
            self._cache[key] = log
        return log

    def fetch(self, img, pair) -> Mdir:
        bs, bc = self.bs, self.bc
        if pair[0] >= bc or pair[1] >= bc:
            return Mdir(tuple(pair), None, pair[1], None, None)
        revs = [le32(img, pair[0] * bs), le32(img, pair[1] * bs)]
        r = 0
        for i in (0, 1):
            if scmp(revs[i], revs[(i + 1) % 2]) > 0:
                r = i
        order = (pair[r], pair[1 - r])
        for k in (0, 1):
            log = self.metalog(img, order[k])
            if log.valid:
                other_blk = order[1 - k]
                other = self.metalog(img, other_blk)
                for t in other.tags:
                    t.live = False
                replay(other, self.block(img, other_blk))
                for t in log.tags:
                    t.live = False
                entries, tail_tag, gtag = replay(log, self.block(img, order[k]))
                md = Mdir(tuple(pair), order[k], other_blk, log, other, entries)
                buf = self.block(img, order[k])
                if tail_tag is not None:
                    md.tail = (le32(buf, tail_tag.data_start), le32(buf, tail_tag.data_start + 4))
                    md.split = bool(tail_tag.chunk & 1)
                    if md.tail == (BLOCK_NULL, BLOCK_NULL):
                        md.tail = None
                if gtag is not None:
                    md.gdelta = bytes(buf[gtag.data_start:gtag.data_start + 12])
                sb = entries[0].get(0x080) if entries else None
                md.has_superblock = sb is not None and sb.type3 == 0x0FF
                return md
        return Mdir(tuple(pair), None, pair[1], None, None)

    # ------------------------------------------------------------------

    def decode(self, img) -> FsView:
        bs, bc = self.bs, self.bc
        errors: list[str] = []

        # 1) walk the threaded list of all metadata pairs (like lfs_mount)
        mdirs: list[Mdir] = []
        by_pair: dict[tuple, Mdir] = {}
        seen: set[tuple] = set()
        tail = (0, 1)
        root_pair = None
        superblock = None
        while tail is not None:
            key = tuple(sorted(tail))
            if key in seen:
                errors.append(f"metadata tail cycle at {fmt_pair(tail)}")
                break
            seen.add(key)
            md = self.fetch(img, tail)
            mdirs.append(md)
            by_pair[key] = md
            if md.log is None:
                errors.append(f"corrupted metadata pair {fmt_pair(tail)}")
                break
            if md.has_superblock:
                root_pair = md.pair
                superblock = self._superblock(img, md)
            tail = md.tail

        if root_pair is None:
            blocks = [self._free_info(img, b) for b in range(bc)]
            if mdirs and mdirs[0].log is not None:
                errors.append("no superblock entry found")
            return FsView(bs, bc, None, mdirs, None, [], blocks, (0, (0, 0)), errors or ["not formatted"])

        # 2) global state: xor of every mdir's latest delta
        g = bytes(12)
        for md in mdirs:
            if md.gdelta:
                g = bytes(a ^ b for a, b in zip(g, md.gdelta))
        gtag, gp0, gp1 = struct.unpack("<III", g)
        gstate = (gtag, (gp0, gp1))
        has_move = ((gtag & 0x70000000) >> 20) != 0
        move_id = (gtag & 0x000FFC00) >> 10

        # 3) directory tree from the root (dirs continue through hard tails)
        entries: list[Entry] = []
        visited: set[tuple] = set()

        def read_dir(pair, path, entry) -> DirNode:
            node = DirNode(path, entry)
            cur = pair
            while cur is not None:
                key = tuple(sorted(cur))
                if key in visited:
                    errors.append(f"directory {path} revisits pair {fmt_pair(cur)}")
                    break
                visited.add(key)
                md = by_pair.get(key) or self.fetch(img, cur)
                md.path = path
                node.mdirs.append(md)
                if md.log is None:
                    errors.append(f"directory {path}: corrupted pair {fmt_pair(cur)}")
                    break
                buf = self.block(img, md.active)
                moving_here = has_move and (set(md.pair) & {gp0, gp1})
                for idx, attrs in enumerate(md.entries):
                    nt = attrs.get(0x000)
                    if nt is None:
                        continue
                    name = bytes(buf[nt.data_start:nt.data_end]).decode("utf-8", "replace")
                    ent = Entry(name, nt.type3, idx, md, list(attrs.values()))
                    ent.path = (path.rstrip("/") + "/" + name) if path != "/" else "/" + name
                    ent.moving = bool(moving_here and idx == move_id)
                    st = attrs.get(0x200)
                    if st is not None:
                        d = buf[st.data_start:st.data_end]
                        if st.type3 == 0x200 and len(d) >= 8:
                            ent.struct, ent.dir_pair = "dir", (le32(d, 0), le32(d, 4))
                        elif st.type3 == 0x202 and len(d) >= 8:
                            ent.struct, ent.ctz_head, ent.size = "ctz", le32(d, 0), le32(d, 4)
                        elif st.type3 == 0x201:
                            ent.struct, ent.size = "inline", st.size
                            ent.inline_range = (st.data_start, st.data_end)
                    entries.append(ent)
                    if ent.moving:
                        continue
                    if ent.is_dir and ent.dir_pair:
                        node.children.append(read_dir(ent.dir_pair, ent.path, ent))
                    else:
                        node.children.append(ent)
                cur = md.tail if md.split else None
            return node

        root = read_dir(root_pair, "/", None)

        # 4) per-block roles
        blocks = [BlockInfo(b) for b in range(bc)]

        def claim(b, **kw):
            if b >= bc:
                errors.append(f"reference to block {b} beyond block_count")
                return
            bi = blocks[b]
            if bi.role != "free":
                bi.conflicts.append(kw.get("owner", "?"))
                errors.append(f"block {b} referenced twice ({bi.owner} / {kw.get('owner')})")
                return
            for k, v in kw.items():
                setattr(bi, k, v)

        for md in mdirs:
            role = "super" if md.has_superblock else "meta"
            owner = md.path or "(orphaned directory)"
            if md.active is None:
                for b in md.pair:
                    claim(b, role="meta", sub="corrupt", owner=owner, mdir=md)
                continue
            claim(md.active, role=role, sub="active", owner=owner, mdir=md)
            claim(md.inactive, role=role, sub="inactive", owner=owner, mdir=md)

        for ent in entries:
            if ent.struct == "ctz" and ent.size > 0 and not ent.moving:
                ent.ctz_blocks = self.ctz_walk(img, ent.ctz_head, ent.size, errors, ent.path)
                for cb in ent.ctz_blocks:
                    claim(cb[0], role="data", owner=ent.path, entry=ent, ctz=cb)

        for bi in blocks:
            if bi.role == "free":
                data = self.block(img, bi.block)
                bi.sub = "erased" if data.count(0xFF) == bs else "stale"

        return FsView(bs, bc, superblock, mdirs, root, entries, blocks, gstate, errors)

    def _free_info(self, img, b) -> BlockInfo:
        data = self.block(img, b)
        return BlockInfo(b, "free", "erased" if data.count(0xFF) == self.bs else "stale")

    def _superblock(self, img, md: Mdir) -> dict | None:
        buf = self.block(img, md.active)
        st = md.entries[0].get(0x200)
        if st is None or st.size < 24:
            return None
        v, bsz, bcnt, nmax, fmax, amax = struct.unpack("<6I", bytes(buf[st.data_start:st.data_start + 24]))
        return {"version": f"{v >> 16}.{v & 0xffff}", "block_size": bsz, "block_count": bcnt,
                "name_max": nmax, "file_max": fmax, "attr_max": amax, "pair": md.pair}

    def ctz_walk(self, img, head: int, size: int, errors=None, path="") -> list:
        """Follow a CTZ skip-list from its head back to block index 0."""
        bs, bc = self.bs, self.bc
        idx, last_off = ctz_index(bs, size - 1)
        chain = []
        cur = head
        steps = 0
        while True:
            if cur >= bc or steps > bc:
                if errors is not None:
                    errors.append(f"{path}: broken CTZ chain at block {cur}")
                break
            chain.append((cur, idx))
            if idx == 0:
                break
            cur = le32(img, cur * bs)
            idx -= 1
            steps += 1
        chain.reverse()
        out = []
        pos = 0
        for blk, i in chain:
            start = 4 * ctz_pointer_count(i)
            end = (last_off + 1) if blk == head and i == chain[-1][1] else bs
            out.append((blk, i, pos, start, end))
            pos += end - start
        return out

    # ------------------------------------------------------------------
    # byte-level annotation of one block
    # ------------------------------------------------------------------

    def regions(self, img, view: FsView, b: int) -> list:
        """[(start, end, kind, label)] for the structured parts of block b."""
        bi = view.blocks[b]
        buf = self.block(img, b)
        if bi.role in ("super", "meta") and bi.mdir is not None and bi.mdir.active is not None:
            log = bi.mdir.log if bi.sub == "active" else bi.mdir.other
            if log is None:
                log = self.metalog(img, b)
            return self.meta_regions(buf, log, bi.mdir)
        if bi.role == "data" and bi.ctz is not None:
            return self.ctz_regions(buf, bi)
        return []

    def meta_regions(self, buf, log: MetaLog, md: Mdir) -> list:
        regs = [(0, 4, K_REV, f"revision count = {log.rev}")]
        commit_ok = {c.index: c.crc_ok for c in log.commits}
        for t in log.tags:
            hs, ds, de = t.off, t.data_start, t.data_end
            desc = self.describe_tag(buf, t)
            if not t.committed:
                state = "UNCOMMITTED (no valid CRC yet) - " if commit_ok.get(t.commit) is False else ""
                regs.append((hs, de, K_TORN, state + desc))
                continue
            t1 = t.type1
            if t1 == 0x500:
                if t.type3 == 0x5FF:
                    regs.append((hs, de, K_CRC, desc))
                else:
                    regs.append((hs, min(ds + 4, de), K_CRC, desc))
                    if de > ds + 4:
                        regs.append((ds + 4, de, K_PAD, f"padding to prog_size boundary ({de - ds - 4} bytes, not CRC'd)"))
                continue
            if t1 == 0x400:
                regs.append((hs, de, K_SPLICE, desc))
                continue
            if not t.live:
                regs.append((hs, de, K_OLD, "superseded: " + desc))
                continue
            if t1 == 0x000:
                kind = K_SUPER if t.type3 == 0x0FF else K_NAME
            elif t1 == 0x200:
                if t.id == 0 and md.has_superblock and md.entries and md.entries[0].get(0x080):
                    kind = K_SUPER
                else:
                    kind = K_INLINE if t.type3 == 0x201 else K_STRUCT
            elif t1 == 0x300:
                kind = K_ATTR
            elif t1 == 0x600:
                kind = K_TAIL
            elif t1 == 0x700:
                kind = K_GSTATE
            else:
                kind = K_STALE
            regs.append((hs, ds, K_SUPER if kind == K_SUPER else K_TAG, "tag header: " + desc))
            if de > ds:
                regs.append((ds, de, kind, desc))
        return regs

    def ctz_regions(self, buf, bi: BlockInfo) -> list:
        blk, idx, pos, start, end = bi.ctz
        regs = []
        for k in range(ctz_pointer_count(idx)):
            p = le32(buf, 4 * k)
            regs.append((4 * k, 4 * k + 4, K_CTZ_PTR,
                         f"skip pointer [{k}] -> block {p} (CTZ index {idx - (1 << k)})"))
        regs.append((start, end, K_CTZ_DATA,
                     f"{bi.owner}: file bytes {pos}..{pos + end - start - 1} (CTZ index {idx})"))
        return regs

    def describe_tag(self, buf, t: Tag) -> str:
        t1, t3 = t.type1, t.type3
        d = bytes(buf[t.data_start:t.data_end])
        idtxt = f" id {t.id}" if t.id != 0x3FF else ""
        name = t.name
        if t1 == 0x500:
            if t3 == 0x5FF and len(d) >= 8:
                return f"FCRC: next {le32(d, 0)} bytes should have crc 0x{le32(d, 4):08x} (erased check)"
            ok = {True: "OK", False: "MISMATCH", None: "?"}[t.crc_ok]
            return f"CCRC: commit #{t.commit} crc 0x{t.crc_stored:08x} {ok}"
        if t3 == 0x401:
            return f"CREATE{idtxt} (insert entry)"
        if t3 == 0x4FF:
            return f"DELETE{idtxt} (remove entry)"
        if t3 == 0x0FF:
            return f"SUPERBLOCK{idtxt} magic {printable(d)}"
        if t1 == 0x000:
            kind = {0x001: "file", 0x002: "dir"}.get(t3, name)
            return f"NAME {name}{idtxt}: {kind} {printable(d, 40)}"
        if t3 == 0x200 and len(d) >= 8:
            return f"DIRSTRUCT{idtxt} -> metadata pair {fmt_pair((le32(d, 0), le32(d, 4)))}"
        if t3 == 0x202 and len(d) >= 8:
            return f"CTZSTRUCT{idtxt} -> head block {le32(d, 0)}, size {le32(d, 4)} bytes"
        if t3 == 0x201:
            if t.id == 0 and len(d) >= 24:
                v, bsz, bcnt, nmax, fmax, amax = struct.unpack("<6I", d[:24])
                return (f"INLINESTRUCT{idtxt}: superblock v{v >> 16}.{v & 0xffff} "
                        f"block_size={bsz} block_count={bcnt} name_max={nmax}")
            return f"INLINESTRUCT{idtxt}: {len(d)} bytes inline {printable(d)}"
        if t1 == 0x600 and len(d) >= 8:
            kind = "HARDTAIL (dir continues)" if t.chunk & 1 else "SOFTTAIL (next dir)"
            return f"{kind} -> {fmt_pair((le32(d, 0), le32(d, 4)))}"
        if t1 == 0x700 and len(d) >= 12:
            gt, p0, p1 = struct.unpack("<III", d[:12])
            return f"MOVESTATE delta tag=0x{gt:08x} pair={fmt_pair((p0, p1))}"
        if t1 == 0x300:
            return f"{name}{idtxt}: {printable(d)}"
        return f"{name}{idtxt} len {t.size}"

    def kind_map(self, img, view: FsView, b: int, regs: list | None = None) -> bytearray:
        """One kind code per byte of block b (for the pixel renderer)."""
        buf = bytes(self.block(img, b))
        km = bytearray(buf.translate(FREE_TABLE))
        if regs is None:
            regs = self.regions(img, view, b)
        for s, e, k, _ in regs:
            if e > s:
                km[s:e] = bytes((k,)) * (e - s)
        return km


def region_at(regs: list, off: int):
    """Find the region containing `off` (regs sorted by start)."""
    starts = [r[0] for r in regs]
    i = bisect_right(starts, off) - 1
    while i >= 0:
        s, e, k, label = regs[i]
        if s <= off < e:
            return regs[i]
        if e <= off:
            break
        i -= 1
    return None


def detect_geometry(img: bytes) -> tuple[int, int] | None:
    """Guess (block_size, block_count) from a raw dump by reading the superblock."""
    for bs in (512, 1024, 2048, 4096, 8192, 16384, 32768, 65536, 128, 256):
        if len(img) < 2 * bs or len(img) % bs:
            continue
        for b in (0, 1):
            log = parse_metalog(img[b * bs:(b + 1) * bs], b, bs)
            if not log.valid:
                continue
            entries, _, _ = replay(log, img[b * bs:(b + 1) * bs])
            if not entries:
                continue
            name = entries[0].get(0x080)
            st = entries[0].get(0x200)
            if name is None or st is None or st.size < 24:
                continue
            base = b * bs
            if img[base + name.data_start:base + name.data_end] != b"littlefs":
                continue
            _, bsz, bcnt = struct.unpack("<3I", img[base + st.data_start:base + st.data_start + 12])
            if bsz == bs and bsz * bcnt <= len(img):
                return bsz, bcnt
    return None
