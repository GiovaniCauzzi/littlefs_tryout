# littlefs_tryout

A small demo project for evaluating and experimenting with the `littlefs` embedded filesystem implementation.

## Contents

- `main.c` — example application entry point.
- `build.bat` — build wrapper for the project.
- `external/littlefs/` — upstream LittleFS source, tests, and utilities.
- `viz/` — interactive flash visualizer (Python GUI), see below.

## Build

From the repository root on Windows:

```powershell
./build.bat
```

## Purpose

This repository is intended for:

- learning how `littlefs` integrates into a C project
- trying filesystem operations on emulated block devices
- inspecting LittleFS internals and test cases

## Flash visualizer

An interactive GUI that runs the real littlefs from `external/littlefs` on an
emulated NOR flash (same semantics and default geometry as `main.c`: 4 KiB × 128
blocks, prog/read 1, cache 64) and shows, byte by byte, what each call does.

![Boot counter scenario: flash map, timeline and the root pair decoded in the inspector](viz/screenshots/overview.png)

*The `basic` boot counter from `main.c` after 120 runs, stepped back to the last
`lfs_file_close()`. The 28-byte commit it programs is highlighted in the hex
view. The inspector lists every commit in the root pair's log, and most of them
are already superseded.*

```powershell
python viz/lfs_viz.py
```

Needs Python 3.10+ (tkinter is included) and the same `gcc` that `build.bat`
uses: on first start it compiles `viz/lfs_shim.c` + littlefs into
`viz/build/lfs_shim.dll`. No pip packages.

What you can do:

- **Map**: one tile per erase block, one pixel per byte. The frame color is the
  block's role (superblock, directory metadata pair, CTZ file data, free). The
  pixel color is what the byte is (revision count, tag header, name, inline
  data, CRC, superseded log entries, skip-list pointers, erased…). Hover for a
  description of any byte; click a tile to open it in the inspector. The *Wear*
  view shows erase counts per block.
- **Inspector**: the selected block decoded commit by commit, plus a colored
  hex dump. Click a row or a byte to highlight it on the map.
- **File operations**: write / append / overwrite / read / delete / mkdir /
  rename / truncate, with text, hex, fill or random data.
- **Scenarios**: the tests from `main.c` (boot counter, many files, large
  file, config struct, folders), plus an append log.
- **Timeline**: every read/prog/erase/sync littlefs issued, grouped by API call.
  Step or play through them and the map and file tree show the flash at that
  moment. *Cut power here* (optionally tearing the next prog) loads that image
  and remounts it, to show what littlefs recovers.
- **Device…**: change the geometry, `block_cycles` (set it low to watch wear
  leveling relocate metadata pairs), `inline_max`, etc. **Open .bin** loads
  dumps such as `flash_dump.bin` / `folders.bin` written by `main.c`; the
  geometry is read from the superblock.

`python viz/selftest.py` cross-checks the Python on-disk decoder
(`viz/lfs_disk.py`) against littlefs itself: directory tree, file placement,
in-use blocks, op replay, and remounts after power cuts.

### Screenshots

![Power cut with a torn write: the last commit has no valid CRC](viz/screenshots/power_cut.png)

*Power cut while `lfs_file_close()` writes the contents of `/file39.txt`, with
that prog torn halfway. The half-written commit has no valid CRC, so on remount
littlefs ignores it and keeps the last committed state.*

![A CTZ skip-list block of a 64 KiB file](viz/screenshots/ctz_file.png)

*`/config/config.bin` (64 KiB, from `explore_folders`) is stored as a CTZ
skip-list. This block starts with two back-pointers to earlier blocks of the
file (light gray), followed by file data (orange).*

![Wear view after 400 boot-counter updates on a small device](viz/screenshots/wear_leveling.png)

*Wear view on the "Wear-leveling demo" device (512 B × 32, `block_cycles` = 4)
after 400 boot-counter updates. littlefs has moved the root directory to
{30, 29}; the pair {0, 1} is now only a superblock anchor that points to it.*

## Notes

- The project uses the upstream LittleFS source tree from `external/littlefs`
- `build.bat` should compile the demo application and any required dependencies

Later, folks!