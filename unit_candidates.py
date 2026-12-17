#!/usr/bin/env python3
"""List game units not split yet, smallest first.

Unit ends come from the static initializers in .ctors. Only units with static objects
have one, so a candidate may cover several units, and bounds are approximate: inline
functions emitted after a unit's __sinit belong to that unit, not to the next one. Check the bounds as
described in the project notes before splitting.

Usage:
  python tools/wii/unit_candidates.py           # 40 smallest candidates
  python tools/wii/unit_candidates.py -n 100    # more
  python tools/wii/unit_candidates.py --version <ID>   # another game version

The game code of each version is `[wii.game_text]` of decomp.toml (wii_config.py);
units are `game/unit_<start>` blocks of splits.txt.
"""

import argparse
import glob
import os
import re
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wii_config  # noqa: E402

ROOT = str(wii_config.ROOT)
DEFAULT_VERSION = wii_config.DEFAULT_VERSION
FLOAT_PREFIXES = ("f", "lfs", "lfd", "stfs", "stfd", "psq")


def read_dol(path):
    data = open(path, "rb").read()
    offsets = struct.unpack(">18I", data[0:72])
    addrs = struct.unpack(">18I", data[72:144])
    sizes = struct.unpack(">18I", data[144:216])

    def read_word(addr):
        for off, start, size in zip(offsets, addrs, sizes):
            if start <= addr < start + size:
                return struct.unpack(">I", data[off + addr - start:off + addr - start + 4])[0]
        return None

    return read_word


def unsplit_units(version):
    """([(start, end)] of the unsplit game units in address order,
    {address: (name, size)} of the functions of symbols.txt)."""
    text_start, game_end = wii_config.game_text(version)
    config = os.path.join(ROOT, "config", version)
    symbols = open(os.path.join(config, "symbols.txt"), encoding="utf-8").read()
    splits = open(os.path.join(config, "splits.txt"), encoding="utf-8").read()
    read_word = read_dol(os.path.join(ROOT, "orig", version, "sys", "main.dol"))

    funcs = {}
    for m in re.finditer(r"^(\S+) = \.text:(0x[0-9A-F]+); // type:function size:(0x[0-9A-F]+)",
                         symbols, re.M):
        funcs[int(m.group(2), 16)] = (m.group(1), int(m.group(3), 16))

    # Walk .ctors from its start label.
    addr = int(re.search(r"^_ctors = \.ctors:(0x[0-9A-F]+);", symbols, re.M).group(1), 16)
    entries = []
    while True:
        value = read_word(addr)
        if not value:
            break
        entries.append(value)
        addr += 4

    split_starts = {int(x, 16) for x in re.findall(r"^game/unit_([0-9A-F]+)", splits, re.M)}
    split_ranges = [(int(a, 16), int(b, 16)) for a, b in
                    re.findall(r"^game/unit_[0-9A-F]+\.cpp:\n\t\.text\s+start:(0x[0-9A-F]+) end:(0x[0-9A-F]+)",
                               splits, re.M)]

    ends = sorted(v + funcs.get(v, ("", 0))[1] for v in entries if v < game_end)
    units = []
    start = text_start
    for end in ends:
        unit = (start, end)
        start = end
        if unit[0] in split_starts or any(a < unit[1] and unit[0] < b for a, b in split_ranges):
            continue
        units.append(unit)
    return units, funcs


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-n", type=int, default=40, help="number of candidates to show")
    parser.add_argument("--version", default=DEFAULT_VERSION, type=str.upper,
                        choices=wii_config.VERSIONS, help="game version (default: %(default)s)")
    args = parser.parse_args()
    units, funcs = unsplit_units(args.version)

    opcodes = {}
    for path in glob.glob(os.path.join(ROOT, "build", args.version, "asm", "**", "*.s"), recursive=True):
        for m in re.finditer(r"^/\* ([0-9A-F]{8}) [0-9A-F]+  [0-9A-F ]+ \*/\t(\S+)",
                             open(path, encoding="utf-8").read(), re.M):
            opcodes[int(m.group(1), 16)] = m.group(2)

    rows = []
    for unit in units:
        ops = [opcodes.get(a, "") for a in range(unit[0], unit[1], 4)]
        count = max(len(ops), 1)
        floats = sum(1 for op in ops if op.startswith(FLOAT_PREFIXES))
        calls = sum(1 for op in ops if op == "bl")
        nfuncs = sum(1 for a in funcs if unit[0] <= a < unit[1])
        rows.append((unit[1] - unit[0], unit[0], nfuncs, 100 * floats // count, calls))

    rows.sort()
    print("start       size    funcs  float%  calls")
    for size, begin, nfuncs, fpct, calls in rows[:args.n]:
        print(f"0x{begin:08X}  0x{size:05X}  {nfuncs:5d}  {fpct:5d}%  {calls:5d}")
    print(f"{len(rows)} unsplit game units")


if __name__ == "__main__":
    main()
