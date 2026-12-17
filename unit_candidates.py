#!/usr/bin/env python3
"""List game units not split yet, smallest first.

Each static initializer in .ctors marks a unit. Only units with static objects have
one, so a candidate may cover several units.

A unit ends with its __sinit, unless the game has debug information on (`-sym on` in
`[compiler] flags` of decomp.toml): mwcceppc then puts the inline functions of the
headers after it. In that case the functions that follow a __sinit go to its unit as
long as the unit reaches them (calls, addresses, vtables) and they share no data with
the code after them only. A unit that calls the first functions of the next one looks
the same, so check that the functions counted in these columns are inline functions:
  prev    functions after the previous __sinit, left to the unit before
  after   functions of the candidate after its own __sinit

Check the bounds as described in the project notes before splitting.

Usage:
  python tools/wii/unit_candidates.py           # 40 smallest candidates
  python tools/wii/unit_candidates.py -n 100    # more
  python tools/wii/unit_candidates.py --version <ID>   # another game version

The game code of each version is `[wii.game_text]` of decomp.toml (wii_config.py);
units are `game/unit_<start>` blocks of splits.txt. The assembly and the report of the
last build are read: run `ninja` first.
"""

import argparse
import bisect
import json
import os
import re
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ref_match  # noqa: E402
import wii_config  # noqa: E402

ROOT = str(wii_config.ROOT)
DEFAULT_VERSION = wii_config.DEFAULT_VERSION
FLOAT_PREFIXES = ("f", "lfs", "lfd", "stfs", "stfd", "psq")
# Header of a symbol in the dtk assembly, its first line, a pointer in data
ADDRESS_RE = re.compile(r"# \.\S+:0x[0-9A-F]+ \| 0x([0-9A-F]{8}) ")
START_RE = re.compile(r"\.(fn|obj) (.+), \w+$")
POINTER_RE = re.compile(r'\t\.4byte ("[^"]+"|[A-Za-z_.$@?][^\s+]*)')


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


class Code:
    """Functions and data objects of the last build, and what refers to what."""

    def __init__(self, version):
        report = wii_config.decomp_config.report(version)
        if not report.is_file():
            sys.exit(f"{report} not found: run ninja first")
        self.opcodes = {}  # address: mnemonic
        self.functions = set()
        files, addresses = [], {}
        # Only the units of the current split: dtk leaves the files of earlier ones.
        for unit in json.loads(report.read_text(encoding="utf-8"))["units"]:
            path = os.path.join(ROOT, "build", version, "asm", unit["name"].split("/", 1)[-1] + ".s")
            if os.path.isfile(path):
                files.append(self.read(path))
                for name, address in files[-1][0].items():
                    addresses.setdefault(name, address)
        self.uses, self.users = {}, {}  # address: {address}
        for local, symbols in files:
            for address, names in symbols:
                found = {local.get(n, addresses.get(n)) for n in names} - {None, address}
                self.uses[address] = found
                for target in found:
                    self.users.setdefault(target, set()).add(address)
        self.starts = sorted(self.functions)

    def read(self, path):
        """({name: address}, [(address, [names it refers to])]) of an assembly file."""
        local, symbols, address = {}, [], None
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if m := ADDRESS_RE.match(line):
                    address = int(m.group(1), 16)
                elif m := START_RE.match(line):
                    if m.group(1) == "fn":
                        self.functions.add(address)
                    local[m.group(2).strip('"')] = address
                    symbols.append((address, []))
                elif m := ref_match.INSN_RE.match(line):
                    op = m.group(2).strip()
                    self.opcodes[int(m.group(1), 16)] = op.split(None, 1)[0]
                    branch = ref_match.BRANCH_RE.match(op)
                    names = [branch.group(2)] if branch else [
                        n[:n.rindex("@")] for n in ref_match.SYM_RE.findall(op)]
                    if symbols:
                        symbols[-1][1].extend(n.strip('"') for n in names)
                elif symbols and (m := POINTER_RE.match(line)):
                    symbols[-1][1].append(m.group(1).strip('"'))
        return local, symbols

    def between(self, start, end):
        return self.starts[bisect.bisect_left(self.starts, start):bisect.bisect_left(self.starts, end)]

    def unit_end(self, start, sinit, limit):
        """End of the unit that starts at `start` and has its __sinit at `sinit`; the
        next __sinit is at `limit`."""
        todo = self.between(start, sinit + 1)
        reached = set(todo)
        while todo:
            for target in self.uses.get(todo.pop(), ()):
                # Through the data anywhere, through the code after the __sinit only.
                if target not in reached and (target not in self.functions or sinit < target < limit):
                    reached.add(target)
                    todo.append(target)
        # The next __sinit is not reached: it ends the search.
        after = self.between(sinit + 1, limit + 1)
        end = next((i for i, a in enumerate(after) if a not in reached), len(after))

        def shared(function, end):
            """The function uses data that only the code after the __sinit uses, some of
            it past the end: both are in the next unit."""
            for data in self.uses.get(function, set()) - self.functions:
                users = self.users[data]
                if all(sinit < u <= limit for u in users) and any(u >= end for u in users):
                    return True
            return False

        while end < len(after):
            cut = next((i for i in range(end) if shared(after[i], after[end])), None)
            if cut is None:
                break
            end = cut
        return after[end] if end < len(after) else limit


def unsplit_units(version, code=None):
    """([(start, end)] of the unsplit game units in address order,
    {address: (name, size)} of the functions of symbols.txt)."""
    units, funcs = find_units(version, code or Code(version))
    return [unit[:2] for unit in units], funcs


def find_units(version, code):
    """The same, each unit as (start, end, end of the previous __sinit or split unit,
    end of its own __sinit)."""
    text_start, game_end = wii_config.game_text(version)
    config = os.path.join(ROOT, "config", version)
    symbols = open(os.path.join(config, "symbols.txt"), encoding="utf-8").read()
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

    splits = [(a, b) for a, b, unit in ref_match.unit_ranges(os.path.join(config, "splits.txt"))
              if unit.startswith("game/unit_")]

    sinits = sorted(v for v in entries if v < game_end)
    inline_after = re.search(r"-sym\s+on\b", wii_config.CONFIG.get("compiler", {}).get("flags", ""))
    units = []
    start = previous = text_start
    for sinit, limit in zip(sinits, sinits[1:] + [game_end]):
        split_end = next((b for a, b in splits if a <= sinit < b), None)
        if split_end:
            start = previous = split_end
            continue
        own_end = end = sinit + funcs.get(sinit, ("", 0))[1]
        if inline_after:
            end = code.unit_end(start, sinit, limit)
            # A split unit is known: one that holds the next __sinit sets the end, any
            # other one only limits it.
            for a, b in splits:
                if sinit < a <= limit:
                    end = a if limit < b else min(end, a)
                    break
        if not any(a < end and start < b for a, b in splits):
            units.append((start, end, previous, own_end))
        start, previous = end, own_end
    return units, funcs


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-n", type=int, default=40, help="number of candidates to show")
    parser.add_argument("--version", default=DEFAULT_VERSION, type=str.upper,
                        choices=wii_config.VERSIONS, help="game version (default: %(default)s)")
    args = parser.parse_args()
    code = Code(args.version)
    units, funcs = find_units(args.version, code)

    rows = []
    for start, end, previous, own_end in units:
        ops = [code.opcodes.get(a, "") for a in range(start, end, 4)]
        count = max(len(ops), 1)
        floats = sum(1 for op in ops if op.startswith(FLOAT_PREFIXES))
        calls = sum(1 for op in ops if op == "bl")
        nfuncs = sum(1 for a in funcs if start <= a < end)
        before = sum(1 for a in funcs if previous <= a < start)
        after = sum(1 for a in funcs if own_end <= a < end)
        rows.append((end - start, start, nfuncs, 100 * floats // count, calls, before, after))

    rows.sort()
    print("start       size    funcs  float%  calls  prev  after")
    for size, begin, nfuncs, fpct, calls, before, after in rows[:args.n]:
        print(f"0x{begin:08X}  0x{size:05X}  {nfuncs:5d}  {fpct:5d}%  {calls:5d}  {before:4d}  {after:5d}")
    print(f"{len(rows)} unsplit game units, {sum(1 for r in rows if r[5] or r[6])} to check (prev, after)")


if __name__ == "__main__":
    main()
