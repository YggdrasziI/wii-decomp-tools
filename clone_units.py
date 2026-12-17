#!/usr/bin/env python3
"""Find the functions still in assembly that repeat a function already in C.

A function is a clone of another when its instructions are the same apart from the
symbols they use (callees, data) and its address, and the symbols of both pair one
to one: the source of the first, with other names, gives the second. Functions are
compared as in ref_match.py, inside this project.

Commands:
  list      unsplit functions that are clones of a function at 100 % (default).
            --constants also takes those whose integer immediates differ, when each
            differing value maps to one value and is a literal of the template's
            source file: kind `const`, a guess that is wrong more often than `same`.
            --out DIR also writes a draft source for each unsplit game unit
            (unit_candidates.py) whose whole sequence of functions repeats a
            finished unit. A unit that repeats only a part of one is not written.
  families  unsplit game functions that repeat each other and no function at
            100 %, by bytes a first one would give: what to write first. Symbols are
            not paired here, so a family may need more than one source.

A clone is a candidate, not a result: the function still has to be split, compiled
and compared. A draft renames the classes the template unit defines, the generic
names (fn_, lbl_) and the unit, drops the template's comments and puts its class
headers in the file; its header comment lists the symbols to rename in symbols.txt and what is left to do by
hand. The data of the unit (vtables, constants, .bss) is not compared.

Usage:
  python tools/wii/clone_units.py [list] [--min-size N] [--constants] [--out DIR]
  python tools/wii/clone_units.py families [--min-size N] [-n N]
"""

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ref_match  # noqa: E402
import unit_candidates  # noqa: E402
import wii_config  # noqa: E402

ROOT = wii_config.ROOT
# An immediate of a normalised instruction (not part of a register, symbol or label)
# and an integer literal of a source file (not part of a name or a float).
ASM_NUM = re.compile(r"(?<![\w.+])-?(?:0x[0-9A-Fa-f]+|\d+)\b")
C_NUM = re.compile(r"(?<![\w.])(0[xX][0-9A-Fa-f]+|\d+)([uUlL]*)(?![\w.])")
GENERIC = re.compile(r"(?:fn|lbl)_([0-9A-F]{8})$")
# A comment, or a string (kept: it may hold a comment mark).
COMMENT = re.compile(r'''("(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')|//[^\n]*|/\*.*?\*/''', re.S)
INCLUDE = re.compile(r'^#include "([^"]+)"[^\n]*\n', re.M)


def read_source(path):
    """Text of a source file without its comments: they state facts about the
    template (addresses, RTTI names) that are not true of a clone."""
    text = COMMENT.sub(lambda m: m.group(1) or "", path.read_text(encoding="utf-8"))
    text = re.sub(r"[ \t]+$", "", text, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n") + "\n"


class Function:
    """Instructions of one function, with the symbols and immediates taken out."""

    def __init__(self, addr, name, ops):
        self.addr, self.name, self.size = addr, name.strip('"'), 4 * len(ops)
        self.symbols, self.numbers, exact = [], [], []
        for op in ops:
            branch = ref_match.BRANCH_RE.match(op)
            self.symbols += [branch.group(2).strip('"')] if branch else [
                s[:s.rindex("@")].strip('"') for s in ref_match.SYM_RE.findall(op)]
            op = ref_match.normalize(op, addr)
            exact.append(op)
            self.numbers += [int(n, 0) for n in ASM_NUM.findall(op)]
        self.exact = "\n".join(exact)
        self.loose = ASM_NUM.sub("#", self.exact)


def literal(token):
    return int(token, 16 if token[:2] in ("0x", "0X") else 10)


def one_to_one(pairs):
    """{a: b} of the pairs, or None if some a or b has two partners."""
    forward, back = {}, {}
    for a, b in pairs:
        if forward.setdefault(a, b) != b or back.setdefault(b, a) != a:
            return None
    return forward


def pair(templates, clones, source=None):
    """({symbol: symbol}, {value: value}) that turn the template functions into the
    clones, or None. Differing immediates are accepted only with the text of the
    template's source, which must hold them."""
    if len(templates) != len(clones):
        return None
    if any(t.exact != c.exact for t, c in zip(templates, clones)) and (
            source is None or any(t.loose != c.loose for t, c in zip(templates, clones))):
        return None
    symbols = one_to_one(p for t, c in zip(templates, clones)
                         for p in [(t.name, c.name), *zip(t.symbols, c.symbols)])
    if symbols is None:
        return None
    if all(t.exact == c.exact for t, c in zip(templates, clones)):
        return symbols, {}
    # By magnitude: the source writes -5 as a minus sign and the literal 5.
    numbers = [p for t, c in zip(templates, clones) for p in zip(t.numbers, c.numbers)]
    values = one_to_one((abs(t), abs(c)) for t, c in numbers)
    if values is None or any(t != c and (t < 0) != (c < 0) for t, c in numbers):
        return None
    values = {t: c for t, c in values.items() if t != c}
    if not values.keys() <= {literal(n) for n, _ in C_NUM.findall(source)}:
        return None
    return symbols, values


class Project:
    """Functions of this project: the templates (at 100 %, with a source) and the
    ones still to split."""

    def __init__(self, version):
        path = wii_config.decomp_config.report(version)
        if not path.is_file():
            sys.exit(f"{path} not found: run ninja first")
        units = json.loads(path.read_text(encoding="utf-8"))["units"]
        # Report names are <module>/<unit>; only the units of the current split are read.
        functions = {a: Function(a, n, ops) for a, (n, ops) in ref_match.read_functions(
            str(ROOT / "build" / version / "asm"),
            {u["name"].split("/", 1)[-1] for u in units}).items()}
        self.templates, self.unsplit, self.units = [], [], []
        self.sources = {}  # template address: source path
        for unit in units:
            meta = unit.get("metadata", {})
            funcs = [(functions.get(int(f["metadata"]["virtual_address"])),
                      f.get("fuzzy_match_percent", 0)) for f in unit.get("functions", [])]
            if meta.get("auto_generated"):
                self.unsplit += [f for f, _ in funcs if f]
                continue
            source = ROOT / meta.get("source_path", "")
            if not source.is_file():
                continue
            done = [f for f, score in funcs if f and score >= 100]
            self.templates += done
            self.sources.update((f.addr, source) for f in done)
            if done and meta.get("complete") and len(done) == len(funcs):
                self.units.append((source, sorted(done, key=lambda f: f.addr)))
        self.unsplit.sort(key=lambda f: f.addr)
        # Game code first: a clone in the game is more likely to come from it.
        start, end = wii_config.game_text(version)
        self.templates.sort(key=lambda f: (not start <= f.addr < end, f.addr))
        self.texts = {}

    def text(self, path):
        if path not in self.texts:
            self.texts[path] = read_source(path)
        return self.texts[path]


def find_clones(project, min_size, constants):
    """([(clone, template, differing values)], functions with the same instructions
    as a template but symbols that do not pair)."""
    exact, loose = defaultdict(list), defaultdict(list)
    for t in project.templates:
        exact[t.exact].append(t)
        loose[t.loose].append(t)
    clones, unpaired = [], 0
    for f in project.unsplit:
        if f.size < min_size:
            continue
        hit = next((t for t in exact[f.exact] if pair([t], [f])), None)
        values = {}
        if hit is None:
            unpaired += bool(exact[f.exact])
            for t in loose[f.loose] if constants else ():
                found = pair([t], [f], project.text(project.sources[t.addr]))
                if found:
                    hit, values = t, found[1]
                    break
        if hit:
            clones.append((f, hit, values))
    return clones, unpaired


def rename(text, names):
    if not names:
        return text
    words = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    return re.sub(rf"\b(?:{words})\b", lambda m: names[m.group(0)], text)


def put_values(text, values):
    def sub(m):
        token, suffix = m.groups()
        value = literal(token)
        if value not in values:
            return m.group(0)
        is_hex = token[:2] in ("0x", "0X")
        return (f"{values[value]:#x}" if is_hex else str(values[value])) + suffix

    return C_NUM.sub(sub, text)


def class_of(symbol):
    """Class of a mangled method, vtable or RTTI name (not nested), or None."""
    m = re.match(r"\w+?__(\d+)([A-Za-z_]\w*)", symbol)
    if m and len(m.group(2)) >= int(m.group(1)):
        return m.group(2)[:int(m.group(1))]
    return None


def mangled(symbol, classes):
    """The mangled name with the classes renamed, their length included."""
    if not classes:
        return symbol
    names = {f"{len(old)}{old}": f"{len(new)}{new}" for old, new in classes.items()}
    words = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    # A length follows a letter, or the Q<count> of a nested name.
    return re.sub(rf"(?:(?<!\d)|(?<=Q\d))(?:{words})", lambda m: names[m.group(0)], symbol)


def draft(source, text, templates, clones, symbols, values):
    """Source of the unit made of `clones`, from the source text of its template."""
    start, end = clones[0].addr, clones[-1].addr + clones[-1].size
    unit = f"unit_{start:08X}"
    classes = {}
    methods = [(class_of(f.name), symbols[f.name]) for f in templates if symbols[f.name] != f.name]
    for name, symbol in methods:  # a class name already known in the clone
        if name and class_of(symbol):
            classes.setdefault(name, class_of(symbol))
    for name, symbol in methods:
        address = GENERIC.match(symbol)
        if name and address:
            classes.setdefault(name, f"Unk{address.group(1)}")

    def declares(body, name):
        return re.search(rf"^[ \t]*(?:typedef\s+)?(?:class|struct)\s+{name}\b[^;{{]*\{{", body, re.M)

    # Headers that declare a renamed class: put in the file, the unit has no header yet.
    inlined = set()

    def inline(m):
        header = ROOT / "include" / m.group(1)
        if header in inlined:
            return ""
        if not header.is_file():
            return m.group(0)
        body = read_source(header)
        if not any(declares(body, c) for c in classes):
            return m.group(0)
        inlined.add(header)
        body = re.sub(r"^#(?:ifndef|define) \w+_H_?\n", "", body, flags=re.M)
        body = re.sub(r"\n#endif[^\n]*\s*\Z", "\n", body)
        return INCLUDE.sub(inline, body.strip("\n") + "\n")

    text = INCLUDE.sub(inline, text)
    words = {t: c for t, c in symbols.items() if t != c and GENERIC.match(t)}
    names = {**words, **classes}
    if re.fullmatch(r"unit_[0-9A-F]{8}", source.stem):
        names[source.stem] = unit
    undeclared = [c for c in classes if not declares(text, c)]
    # Values first: the new names hold addresses, never whole literals. The headers
    # left as includes keep their names.
    text = "".join(line if line.startswith("#include") else rename(put_values(line, values), names)
                   for line in text.splitlines(keepends=True))

    to_rename, by_hand = [], []
    for t, c in symbols.items():
        if t == c or t in words:
            continue
        new = mangled(t, classes)
        if t.startswith(("@", "__sinit_")):
            to_rename.append(f"{c}: compiler generated ({t} in the template)")
        elif new != t:
            if new != c:  # else it already has this name
                to_rename.append(f"{c} = {new}")
        else:
            by_hand.append(f"{t} is {c} here")
    by_hand += [f"constant {t:#x} is {c:#x} here, every {t:#x} of the source was replaced"
                for t, c in values.items()]
    by_hand += [f"class {classes[c]} ({c} in the template) is not declared here" for c in undeclared]
    lines = [f"Unit 0x{start:08X}-0x{end:08X} (.text). Draft from {source.relative_to(ROOT).as_posix()}:",
             "same instructions with other " + ("symbols and constants." if values else "symbols."),
             "Hypothesis: bounds, data and class layout are to be checked.",
             "Flags: those of the template's entry in configure.py, its extra_cflags included."]
    lines += ["symbols.txt:"] + ["  " + x for x in to_rename] if to_rename else []
    lines += ["By hand:"] + ["  " + x for x in by_hand] if by_hand else []
    # A trailing backslash would continue the comment on the next line.
    return "".join(f"// {line}".rstrip("\\") + "\n" for line in lines) + "\n" + text


def write_drafts(project, version, out, constants):
    count = 0
    for start, end in unit_candidates.unsplit_units(version)[0]:
        clones = [f for f in project.unsplit if start <= f.addr < end]
        for source, templates in project.units:
            text = project.text(source)
            found = pair(templates, clones, text if constants else None) if clones else None
            if not found:
                continue
            path = out / f"unit_{start:08X}" / f"unit_{start:08X}{source.suffix}"
            if path.exists():
                print(f"kept  {path.as_posix()}: already there, delete it to write it again")
                break
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(draft(source, text, templates, clones, *found),
                            encoding="utf-8", newline="\n")
            print(f"draft {path.as_posix()} <- {source.relative_to(ROOT).as_posix()}"
                  f" {'const' if found[1] else 'same'}")
            count += 1
            break
    print(f"{count} drafts written")


def show_families(project, version, min_size, limit):
    start, end = wii_config.game_text(version)
    done = {t.exact for t in project.templates}
    families = defaultdict(list)
    for f in project.unsplit:
        if start <= f.addr < end and f.size >= min_size:
            families[f.exact].append(f)
    families = [v for v in families.values() if len(v) > 1]
    todo = [v for v in families if v[0].exact not in done]

    def saved(v):
        return v[0].size * (len(v) - 1)

    todo.sort(key=lambda v: (-saved(v), v[0].addr))
    print("   saved  funcs   size  first functions")
    for v in todo[:limit]:
        print(f"{saved(v):8d}  {len(v):5d}  {v[0].size:5d}  {' '.join(f.name for f in v[:4])}")
    print(f"{len(todo)} families, {sum(map(len, todo))} functions, {sum(map(saved, todo))} bytes "
          f"saved by one source each; {len(families) - len(todo)} more families "
          f"({sum(saved(v) for v in families) - sum(map(saved, todo))} bytes) repeat a function at 100 %")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", nargs="?", choices=["list", "families"], default="list")
    parser.add_argument("--version", default=wii_config.DEFAULT_VERSION, type=str.upper,
                        choices=wii_config.VERSIONS, help="game version (default: %(default)s)")
    parser.add_argument("--min-size", type=lambda v: int(v, 0), default=0x20,
                        help="smallest function size listed (default: 0x20)")
    parser.add_argument("-n", type=int, default=40, help="number of families to show")
    parser.add_argument("--constants", action="store_true",
                        help="list: also clones whose immediates differ")
    parser.add_argument("--out", type=Path, help="list: folder of the drafts, outside the repository")
    args = parser.parse_args()
    if args.command == "families" and (args.constants or args.out):
        parser.error("--constants and --out go with list")
    if args.out:
        args.out = args.out.resolve()
        if args.out == ROOT or ROOT in args.out.parents:
            parser.error(f"{args.out} is inside the repository: drafts go outside it")

    project = Project(args.version)
    if args.command == "families":
        show_families(project, args.version, args.min_size, args.n)
        return
    clones, unpaired = find_clones(project, args.min_size, args.constants)
    for f, t, values in clones:
        unit = project.sources[t.addr].relative_to(ROOT).as_posix()
        print(f"0x{f.addr:08X}  {f.size:5d}  {'const' if values else 'same '}  {f.name} <- {t.name} ({unit})")
    const = sum(1 for c in clones if c[2])
    print(f"{len(clones)} clones ({const} with other constants), {sum(c[0].size for c in clones)} bytes, "
          f"{len(project.templates)} templates; {unpaired} more functions have the instructions of a "
          "template but symbols that do not pair")
    if args.out:
        write_drafts(project, args.version, args.out, args.constants)


if __name__ == "__main__":
    main()
