"""A tiny stand-in for the rclone CLI used by the tests.

``remote:path`` maps to ``<root>/<remote>/<path>`` on local disk; every call is appended to
``<root>/calls.log`` so tests can assert e.g. ``--drive-use-trash=false``. The root is given
by the generated wrapper script (see conftest.make_fake_rclone).
"""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import sys


def main(root: str, args: list[str]) -> int:
    with open(os.path.join(root, "calls.log"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\n")

    def p(x: str) -> str:
        if ":" in x and not x.startswith("/"):
            remote, rest = x.split(":", 1)
            return os.path.join(root, remote, rest.lstrip("/"))
        return x

    def flags(name: str) -> list[str]:
        return [args[i + 1] for i, a in enumerate(args) if a == name and i + 1 < len(args)]

    def fail(msg: str, code: int) -> int:
        print(f"ERROR : {msg}", file=sys.stderr)
        return code

    cmd = args[0]
    takes_value = ("--max-depth", "--exclude", "--files-from")
    pos = [a for i, a in enumerate(args) if i > 0 and not a.startswith("-") and args[i - 1] not in takes_value]
    if os.environ.get("FAKE_RCLONE_FAIL") == cmd:
        return fail("simulated failure", 3)

    def copy_tree(src: str, dst: str) -> None:
        ex = flags("--exclude")
        listing = flags("--files-from")
        if listing:
            with open(listing[0], encoding="utf-8") as fh:
                selected = set(fh.read().splitlines())
        for d, _, files in os.walk(src):
            for f in files:
                full = os.path.join(d, f)
                rel = os.path.relpath(full, src)
                if listing and rel not in selected:
                    continue
                if any(fnmatch.fnmatch(rel, e) for e in ex):
                    continue
                os.makedirs(os.path.dirname(os.path.join(dst, rel)), exist_ok=True)
                shutil.copy2(full, os.path.join(dst, rel))

    if cmd == "deletefile":
        t = p(pos[0])
        if not os.path.isfile(t):
            return fail("object not found", 4)
        os.remove(t)
    elif cmd == "copyto":
        s, d = p(pos[0]), p(pos[1])
        if not os.path.isfile(s):
            return fail("object not found", 4)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.copy2(s, d)
    elif cmd in ("copy", "sync"):
        s, d = p(pos[0]), p(pos[1])
        if not os.path.isdir(s):
            return fail("directory not found", 3)
        if cmd == "sync" and os.path.isdir(d):
            shutil.rmtree(d)
        os.makedirs(d, exist_ok=True)
        copy_tree(s, d)
    elif cmd == "move":
        s, d = p(pos[0]), p(pos[1])
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.move(s, d)
    elif cmd == "delete":
        base = p(pos[0])
        with open(flags("--files-from")[0], encoding="utf-8") as fh:
            for rel in fh.read().split():
                f = os.path.join(base, rel)
                if os.path.isfile(f):
                    os.remove(f)
    elif cmd == "lsjson":
        t = p(pos[0])
        if not os.path.isdir(t):
            return fail("directory not found", 3)
        rec = "-R" in args
        depth = int(flags("--max-depth")[0]) if flags("--max-depth") else (99 if rec else 1)
        out = []
        for d, dirs, files in os.walk(t):
            rel_d = os.path.relpath(d, t)
            level = 0 if rel_d == "." else rel_d.count(os.sep) + 1
            if level + 1 >= depth:
                dirs[:] = []
            for f in files:
                rel = f if rel_d == "." else os.path.join(rel_d, f)
                out.append({"Path": rel.replace(os.sep, "/"), "Name": f, "IsDir": False,
                            "Size": os.path.getsize(os.path.join(d, f))})
            if not rec:
                dirs[:] = []
        print(json.dumps(out))
    else:
        return fail(f"unsupported {cmd}", 9)
    return 0
