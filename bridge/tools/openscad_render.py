"""OpenSCAD tool for the Plane Sketch bridge.

A tool file is a Python file in this folder with:
  TOOL = {"name", "description", "input_schema"}   what Claude sees
  available(config) -> (ok, reason)                optional
  run(args, ctx) -> {"text": ...}                  does the work; ctx.add_mesh / ctx.add_image hand results back
Drop a new file in here, restart the bridge, and Claude can use it.
"""
import glob
import os
import re
import shutil
from pathlib import Path

TOOL = {
    "name": "openscad_render",
    "description": (
        "Render OpenSCAD code into a mesh on the user's PC. Units are millimetres, Z up, same axes as the sketch, "
        "so the result needs no moving. Good for exact mechanical detail: fillets and chamfers via minkowski or hull, "
        "threads, hole patterns, text, shells. You can import existing meshes: list their ids in import_meshes and "
        'use import("<id>.stl") in the code (it can read no other files) (the current model is available this way too). Returns a mesh id.'
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "code": {"type": "string", "maxLength": 200000, "description": "complete OpenSCAD program in one piece (no include or use); set $fn for smooth curves (e.g. $fn=96)"},
            "name": {"type": "string", "description": "short name for the result"},
            "import_meshes": {"type": "array", "maxItems": 10, "items": {"type": "string", "format": "mesh"}, "description": "mesh ids the code imports as <id>.stl"},
        },
        "required": ["code"],
    },
}


def find(cfg):
    p = cfg.get("openscad", "")
    if p and Path(p).exists():
        return p
    for n in ("openscad", "openscad.com"):
        w = shutil.which(n)
        if w:
            return w
    hits = []
    for pat in (r"C:\Program Files\OpenSCAD*\openscad.com", r"C:\Program Files\OpenSCAD*\openscad.exe",
                os.path.expandvars(r"%LOCALAPPDATA%\Programs\OpenSCAD*\openscad.exe"),
                "/Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD"):
        hits += glob.glob(pat)
    return sorted(hits)[0] if hits else ""


def available(cfg):
    return (True, "") if find(cfg) else (False, "OpenSCAD not found; install it or set \"openscad\" in bridge.json")


SAFE_FILE = re.compile(r"[bg][0-9a-f]{8}\.(stl|obj|3mf)")


def strip_comments(code):
    """The code with comments removed and every string literal kept, read the way OpenSCAD reads it."""
    out, i, n = [], 0, len(code)
    while i < n:
        c = code[i]
        if c == '"':
            j = i + 1
            while j < n and code[j] != '"':
                j += 2 if code[j] == "\\" else 1
            out.append(code[i:j + 1])
            i = j + 1
        elif code.startswith("//", i):
            j = code.find("\n", i)
            i = n if j < 0 else j
        elif code.startswith("/*", i):
            j = code.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        else:
            out.append(c)
            i += 1
    return "".join(out)


def check_files(code, allowed):
    """Refuse code that reads any file except the meshes copied into this job's folder."""
    c = strip_comments(code)
    if re.search(r"(^|[;{}\s])(include|use)\s*<", c):
        raise ValueError("include and use are not allowed here; put everything in one program")
    for m in re.finditer(r"\b(import|surface)\s*\(", c):
        rest = c[m.end():]
        lit = re.match(r'\s*(?:file\s*=\s*)?"([^"\\]*)"\s*[,)]', rest)
        if m.group(1) == "surface" or not lit or not SAFE_FILE.fullmatch(lit.group(1)) or lit.group(1) not in allowed:
            raise ValueError('import() may only name a mesh listed in import_meshes, written as a plain "<id>.stl" string')


def run(args, ctx):
    exe = find(ctx.config)
    w = ctx.workdir
    allowed = set()
    for mid in args.get("import_meshes") or []:
        allowed.add(f"{mid}{ctx.mesh_path(mid).suffix.lower()}")
    check_files(args["code"], allowed)
    for mid in args.get("import_meshes") or []:
        src = ctx.mesh_path(mid)
        if src.suffix.lower() not in (".stl", ".obj", ".3mf"):
            raise ValueError(f"OpenSCAD can't import {src.suffix} meshes ({mid})")
        shutil.copy(src, w / f"{mid}{src.suffix.lower()}")
    (w / "model.scad").write_text(args["code"], encoding="utf-8")
    ctx.progress("OpenSCAD is rendering…")
    code, log = ctx.run([exe, "-o", "model.stl", "--export-format", "binstl", "model.scad"], timeout=600)
    out = w / "model.stl"
    if code != 0 or not out.exists() or out.stat().st_size < 100:
        raise RuntimeError("OpenSCAD failed:\n" + log[-2500:])
    m = ctx.add_mesh(out, args.get("name") or "OpenSCAD part", source=args["code"])
    warn = [l for l in log.splitlines() if "WARNING" in l][:8]
    return {"text": f"Rendered {m['triangles']} triangles.", "log": "\n".join(warn)}
