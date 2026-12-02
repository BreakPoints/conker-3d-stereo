#!/usr/bin/env python3
"""decomp_all.py — auto-decompile the asm files that have no C yet (via m2c).

The Conker decompilation in conker/conker carries a hand-verified matching C
tree for ~1,900 functions (~24% of the game). Everything else lives as
disassembled GNU assembler inside conker/conker/asm/. This script runs m2c
(vendored in tools/m2c) over those .s files and writes one .c per .s into
tools/cleaned_src/, mirroring the asm layout.

Output is best-effort and NON-MATCHING: it is a machine-generated reference
for how the original machine code works, not a drop-in replacement for the
matching tree. tools/cleaned_src is for reading and change planning, not
for linking.

What is processed:
  - asm/*.s                     (top-level: init/game/debugger asm)
  - asm/libultra/**/*.s         (libultra hand-written asm)
  - asm/nonmatchings/**/*.s     (asm fragments inside partially-decompiled functions)

What is skipped:
  - asm/data/**                 (rodata/data, not code)
  - asm/header.s                (the 64-byte N64 header, not code)

Re-run with --force to regenerate files that already exist in the output
(default keeps existing output). Failures are recorded in MANIFEST.txt and
never stop the batch.
"""
import argparse
import gc
import glob
import io
import os
import re
import sys
import time

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
ASM_ROOT = os.path.join(REPO, "conker", "conker", "asm")
OUT_ROOT = os.path.join(REPO, "tools", "cleaned_src")

RENAME_MAP = [
    ("D_8008FDD4", "gGameState"),
    ("D_800CC2D0", "gObjects"),
]

HEADER = """/* ==================================================================================
 * Auto-decompiled from {asm_rel} by tools/decomp_all.py (m2c, mips-ido-c).
 *
 * NON-MATCHING. This is a machine-generated reconstruction of the original
 * machine code, not byte-identical to the ROM, not guaranteed to compile,
 * and not guaranteed correct. Use it to understand the code; make changes
 * based on it together with the hand-verified matching tree in
 * conker/conker/src and the original assembly in conker/conker/asm.
 * ================================================================================== */
"""


def build_jtbl_map():
    """Map every jtbl_* glabel in asm/data -> the rodata asm file that defines it."""
    jtbl_map = {}
    data_dir = os.path.join(ASM_ROOT, "data")
    for path in glob.glob(os.path.join(data_dir, "*.s")):
        txt = open(path, encoding="utf-8", errors="replace").read()
        for m in re.finditer(r"glabel\s+(jtbl_[0-9A-Za-z_]+)", txt):
            jtbl_map[m.group(1)] = path
    return jtbl_map


def jtbl_files_for(asm_path, jtbl_map):
    txt = open(asm_path, encoding="utf-8", errors="replace").read()
    refs = set(re.findall(r"\bjtbl_[0-9A-Za-z_]+", txt))
    files = set()
    for j in refs:
        path = jtbl_map.get(j)
        if path:
            files.add(path)
    return sorted(files)


def apply_renames(text):
    for old, new in RENAME_MAP:
        text = re.sub(r"\b" + re.escape(old) + r"\b", new, text)
    return text


def split_glabels(txt):
    return re.findall(r"glabel\s+(\S+)", txt)


def _is_definition(line):
    """Heuristic: a function definition line (not extern, not statement, not comment)."""
    s = line.strip()
    if not s.endswith("{"):
        return False
    head = s[:-1].rstrip()
    if not head.endswith(")"):
        return False
    if "(" not in head:
        return False
    if s.startswith(("if ", "for ", "while ", "else", "do ", "switch ", "case ", "default", "return", "}")):
        return False
    return True


def collect_work(include_nonmatchings=True):
    items = []
    for path in sorted(glob.glob(os.path.join(ASM_ROOT, "*.s"))):
        rel = os.path.relpath(path, ASM_ROOT)
        items.append({"asm": path, "rel": rel.replace(os.sep, "/"), "bucket": "top"})
    patterns = ["libultra/**/*.s"]
    if include_nonmatchings:
        patterns.append("nonmatchings/**/*.s")
    for pat in patterns:
        for path in sorted(glob.glob(os.path.join(ASM_ROOT, pat), recursive=True)):
            rel = os.path.relpath(path, ASM_ROOT)
            items.append({"asm": path, "rel": rel.replace(os.sep, "/"), "bucket": pat.split("/")[0]})
    return [it for it in items if os.path.basename(it["asm"]) != "header.s"]


def section_of(glabels):
    for g in glabels:
        m = re.fullmatch(r"func_([0-9A-Fa-f]+)", g)
        if not m:
            continue
        vram = int(m.group(1), 16)
        if vram < 0x10000000:
            return "init"
        if vram < 0x15000000:
            return "init_data"
        if vram < 0x16000000:
            return "game"
        return "debugger"
    return "unknown"


def run_m2c(asm_path, extra_files=()):
    old_path = sys.path[0] if sys.path else None
    sys.path.insert(0, os.path.join(REPO, "tools", "m2c"))
    import m2c.main as m2c_main
    try:
        argv = ["-t", "mips-ido-c", asm_path] + list(extra_files)
        options = m2c_main.parse_flags(argv)
        out = io.StringIO()
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        sys.stdout = out
        sys.stderr = out
        try:
            code = m2c_main.run(options)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr
        return code, out.getvalue()
    finally:
        if sys.path and sys.path[0] == os.path.join(REPO, "tools", "m2c"):
            sys.path.pop(0)


def out_rel_for(rel):
    return rel[:-2] + ".c"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="Regenerate existing output files")
    parser.add_argument("--only", metavar="REGEX", help="Only process asm rel paths matching REGEX")
    parser.add_argument("--skip-nonmatchings", action="store_true",
                        help="Only process top-level asm and libultra asm")
    parser.add_argument("--max-files", type=int, default=0, help="Stop after N files")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    sys.setrecursionlimit(2**31 - 1)
    os.chdir(REPO)

    jtbl_map = build_jtbl_map()

    items = collect_work(include_nonmatchings=not args.skip_nonmatchings)
    if args.only:
        rx = re.compile(args.only)
        items = [it for it in items if rx.search(it["rel"])]
    if args.max_files:
        items = items[: args.max_files]

    os.makedirs(OUT_ROOT, exist_ok=True)
    report = []
    n_ok = n_skip = n_fail = 0
    t0 = time.time()

    for i, item in enumerate(items):
        rel = item["rel"]
        out_rel = out_rel_for(rel)
        out_path = os.path.join(OUT_ROOT, out_rel)
        status = "OK"
        try:
            if os.path.exists(out_path) and not args.force:
                status = "SKIP-exists"
                n_skip += 1
                report.append((rel, status, 0))
                continue
            extra = jtbl_files_for(item["asm"], jtbl_map)
            code, out_text = run_m2c(item["asm"], extra)
            out_text = apply_renames(out_text)
            glabels = split_glabels(open(item["asm"], encoding="utf-8", errors="replace").read())

            # m2c keeps going past failing functions; output exists but may
            # contain decompilation-failure comments for some functions.
            n_failed = len(re.findall(r"Decompilation failure in function (\S+)", out_text))
            n_failed += len(re.findall(r"Internal error in function (\S+)", out_text))
            decls = sum(1 for line in out_text.splitlines() if _is_definition(line))

            if decls == 0:
                status = "FAIL"
                n_fail += 1
                if not args.quiet:
                    print(f"[{i+1}/{len(items)}] FAIL {rel} (0 decompiled functions)")
                report.append((rel, status, len(glabels)))
                continue

            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            header = HEADER.format(asm_rel=rel)
            n_extra = len(extra)
            if n_extra:
                header += ("/* Included {n} jump-table rodata file(s) from conker/conker/asm/data\n"
                           "   for the jr-through-table switch in this file; see INDEX.txt.\n"
                           "*/\n").format(n=n_extra)
            if n_failed:
                header += ("/* m2c could not decompile {n} of the functions in this file;\n"
                           "   see the failure comments in the output. The rest is written as-is.\n"
                           "*/\n").format(n=n_failed)
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(header + out_text)
            if n_failed:
                status = f"PARTIAL ({n_failed} failed)"
            else:
                status = "OK"
            n_ok += 1
            report.append((rel, status, len(glabels)))
        except Exception as e:
            status = "ERROR: " + str(e)[:120]
            n_fail += 1
            report.append((rel, status, 0))
            if not args.quiet:
                print(f"[{i+1}/{len(items)}] FAIL {rel}: {e}", file=sys.stderr)
            gc.collect()
            continue
        if not args.quiet and (i + 1) % 25 == 0:
            print(f"[{i+1}/{len(items)}] elapsed {time.time()-t0:.0f}s  ok={n_ok} skip={n_skip} fail={n_fail}")
        if (i + 1) % 25 == 0:
            gc.collect()

    with open(os.path.join(OUT_ROOT, "MANIFEST.txt"), "w", encoding="utf-8") as f:
        f.write("tools/cleaned_src — auto-decompiled C (m2c, NON-MATCHING)\n")
        f.write("=" * 80 + "\n")
        f.write(f"asm files processed: {len(items)}\n")
        f.write(f"  OK: {n_ok}\n")
        f.write(f"  skip (already present): {n_skip}\n")
        f.write(f"  FAILED: {n_fail}\n")
        f.write(f"  elapsed: {time.time()-t0:.0f}s\n\n")
        f.write("Per-file status (rel / status / glabels):\n")
        for rel, status, gl in report:
            f.write(f"  {rel}  |  {status}  |  {gl} glabels\n")

    with open(os.path.join(OUT_ROOT, "INDEX.txt"), "w", encoding="utf-8") as f:
        f.write("# Auto-decompiled C index (mirrored from conker/conker/asm)\n")
        f.write("#   [section] rel-asm-path -> first glabels\n\n")
        for rel, status, _ in sorted(report):
            si = os.path.join(ASM_ROOT, rel)
            try:
                txt = open(si, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            glabels = split_glabels(txt)
            section = section_of(glabels)
            first8 = ", ".join(glabels[:8])
            extra = f" (+{len(glabels)-8} more)" if len(glabels) > 8 else ""
            f.write(f"[{section:9s}] {rel:40s} -> {first8}{extra}\n")

    print()
    print("=" * 78)
    print(f"Done. OK={n_ok}  skip={n_skip}  FAIL={n_fail}  total={len(items)}")
    print(f"Output: {OUT_ROOT}")
    print("Check MANIFEST.txt / INDEX.txt there for details.")


if __name__ == "__main__":
    main()
