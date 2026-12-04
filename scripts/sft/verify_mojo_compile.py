#!/usr/bin/env python3
"""Check that every Mojo output of a SFT dataset compiles with `mojo build`, and keep the rows that do.

Each row's `output` is read as a Markdown fenced block when it has one (```mojo ... ```),
otherwise as plain code. A row without `def main` gets an empty `def main() raises` appended,
so that `mojo build` can link it. A row that fails only because it is a fragment (statements at
file scope, as in documentation examples) is tried again with those statements moved into
`main()`; imports, functions and structs stay at the top. Each distinct output is compiled once.
Compile only: behaviour is not checked.

Usage (Linux or WSL, where Mojo runs):
    MOJO_CMD="pixi run --manifest-path <repo with Mojo>/pixi.toml mojo" \\
        python scripts/sft/verify_mojo_compile.py train.jsonl results.jsonl [--keep verified.jsonl]

`MOJO_CMD` defaults to `$MOJO_HOME/bin/mojo` (`MOJO_HOME` defaults to /root/epm/.pixi/envs/default).
Input may be JSONL or a JSON list (`mojo_acquisition.json`); `--keep` writes the passing rows in the
same format, line endings included. Results: one line per row, `{"row", "status", "error"}`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MOJO_HOME = Path(os.environ.get("MOJO_HOME", "/root/epm/.pixi/envs/default"))
if os.environ.get("MOJO_CMD"):
    MOJO = shlex.split(os.environ["MOJO_CMD"])
    ENV = dict(os.environ)
else:
    MOJO = [str(MOJO_HOME / "bin" / "mojo")]
    ENV = dict(os.environ, MODULAR_HOME=str(MOJO_HOME / "share" / "max"),
               PATH=f"/usr/bin:/bin:{MOJO_HOME / 'bin'}")
STUB = "\n\ndef main() raises:\n    pass\n"
FENCE = re.compile(r"```[a-zA-Z]*\n(.*?)\n```", re.S)
FRAGMENT = ("file scope", "global variables", "must be contained in a function",
            "not supported within packages")
TOP = re.compile(r"(from |import )")
DECL = re.compile(r"(@|def |fn |struct |trait )")
WORKERS = int(os.environ.get("WORKERS", "8"))


def code_of(output: str) -> str:
    m = FENCE.search(output)
    return m.group(1) if m else output


def as_main(code: str) -> str:
    """Moves file-scope statements into `def main() raises:`; imports and declarations stay on top."""
    head, body, in_decl = [], [], False
    for line in code.split("\n"):
        if TOP.match(line):
            head.append(line)
            in_decl = False
        elif DECL.match(line):
            head.append(line)
            in_decl = True
        elif in_decl and (line.startswith((" ", "\t")) or not line.strip()):
            head.append(line)
        else:
            in_decl = False
            body.append("    " + line)
    return "\n".join(head) + "\n\ndef main() raises:\n" + "\n".join(body) + "\n    pass\n"


def build(code: str) -> tuple[str, str]:
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "m.mojo"
        src.write_text(code, encoding="utf-8")
        try:
            r = subprocess.run([*MOJO, "build", str(src), "-o", str(Path(td) / "m.bin")],
                               capture_output=True, text=True, timeout=240, env=ENV, cwd=td)
        except subprocess.TimeoutExpired:
            return "timeout", ""
    return ("pass", "") if r.returncode == 0 else ("fail", (r.stderr or r.stdout)[-1200:])


def check(code: str) -> tuple[str, str]:
    full = code if "def main" in code else code + STUB
    status, err = build(full)
    if status == "fail" and any(k in err for k in FRAGMENT):
        status2, err2 = build(as_main(code))
        if status2 == "pass":
            return "pass", ""
        err = err2 or err
    return status, err


def read_rows(path: Path) -> tuple[list[dict], bool, str]:
    raw = path.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    if path.suffix == ".json":
        return json.loads(raw), True, nl
    return [json.loads(line) for line in raw.splitlines() if line.strip()], False, nl


def write_rows(path: Path, rows: list[dict], is_list: bool, nl: str) -> None:
    if is_list:
        text = json.dumps(rows, ensure_ascii=False, indent=1).replace("\n", nl)
    else:
        text = nl.join(json.dumps(r, ensure_ascii=False) for r in rows) + nl
    path.write_bytes(text.encode("utf-8"))


def main() -> None:
    args = sys.argv[1:]
    keep = None
    if "--keep" in args:
        i = args.index("--keep")
        keep = Path(args[i + 1])
        del args[i:i + 2]
    src, out = Path(args[0]), Path(args[1])
    rows, is_list, nl = read_rows(src)
    codes = [code_of(r["output"]) for r in rows]
    unique = {hashlib.sha1(c.encode()).hexdigest(): c for c in codes}
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        by_hash = dict(zip(unique, ex.map(check, unique.values())))
    results = []
    for idx, c in enumerate(codes):
        status, err = by_hash[hashlib.sha1(c.encode()).hexdigest()]
        results.append({"row": idx, "status": status, "error": err})
    with out.open("w", encoding="utf-8") as fh:
        for r in results:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"{src.name}: {len(rows)} rows, {len(unique)} distinct outputs;",
          dict(Counter(r["status"] for r in results)))
    if keep:
        kept = [row for row, r in zip(rows, results) if r["status"] == "pass"]
        write_rows(keep, kept, is_list, nl)
        print(f"kept {len(kept)} rows in {keep}")


if __name__ == "__main__":
    main()
