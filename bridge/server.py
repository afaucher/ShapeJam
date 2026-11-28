"""Plane Sketch desktop bridge (ShapeJam).

Runs on your PC and runs desktop tools (OpenSCAD, Blender, your own image
models) for the Plane Sketch app. Two ways in:

- The ShapeJam connector (connector.py): the copy of Plane Sketch on claude.ai
  calls these tools through a claude.ai custom connector, over a tunnel, with
  OAuth sign-in. Claude runs on claude.ai on your own plan.
- Local: this PC serves the app at http://127.0.0.1:8765 (or to your Wi-Fi if
  you set "host": "0.0.0.0"), and asks Claude Code on this PC to build.

Start it with:  py server.py      (Windows)   or   python3 server.py
Cut off every connector connection:  py server.py --revoke
"""
import base64
import glob
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "0.2.0"
HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
MESHES = DATA / "meshes"
IMAGES = DATA / "images"
JOBS = DATA / "jobs"
for d in (MESHES, IMAGES, JOBS):
    d.mkdir(parents=True, exist_ok=True)

DEFAULTS = {
    "host": "127.0.0.1",  # "0.0.0.0" serves the app to your Wi-Fi too
    "port": 8765,
    "anthropic_api_key": "",
    "claude": {
        "route": "auto",  # auto | api | cli
        "models": {"quick": "claude-haiku-5-5", "default": "claude-opus-5-5", "complex": "claude-opus-5-5"},
        "effort": {"quick": "low", "default": "medium", "complex": "high"},
        "max_tokens": 16000,
        "max_tool_rounds": 8,
        "cli_command": "claude",
    },
    "openscad": "",
    "blender": "",
    "command_tools": [],
    "connector": {},
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    p = HERE / "bridge.json"
    if not p.exists() and (HERE / "bridge.example.json").exists():
        shutil.copy(HERE / "bridge.example.json", p)  # first run: start from the example
    if p.exists():
        user = json.loads(p.read_text(encoding="utf-8"))
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


CFG = load_config()


def token():
    p = DATA / "token.txt"
    if not p.exists():
        p.write_text(secrets.token_urlsafe(18), encoding="utf-8")
    return p.read_text(encoding="utf-8").strip()


TOKEN = token()
HEAVY = threading.Semaphore(1)  # one desktop program at a time (GPU, RAM)


# ---------------------------------------------------------------- meshes and images

def bbox_stl(b):
    if len(b) >= 84 and 84 + 50 * struct.unpack_from("<I", b, 80)[0] == len(b):
        n = struct.unpack_from("<I", b, 80)[0]
        lo, hi = [1e30] * 3, [-1e30] * 3
        for i in range(n):
            o = 84 + 50 * i + 12
            for k in range(3):
                x, y, z = struct.unpack_from("<3f", b, o + 12 * k)
                for j, v in enumerate((x, y, z)):
                    lo[j] = min(lo[j], v)
                    hi[j] = max(hi[j], v)
        return (lo, hi, n) if n else None
    pts = re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", b)
    return _bb([tuple(map(float, p)) for p in pts], len(pts) // 3)


def bbox_obj(b):
    pts = [tuple(map(float, m.groups())) for m in re.finditer(rb"(?m)^v\s+(\S+)\s+(\S+)\s+(\S+)", b)]
    tris = sum(max(0, len(l.split()) - 3) for l in b.splitlines() if l.startswith(b"f "))
    return _bb(pts, tris)


def bbox_gltf(b, binary):
    try:
        if binary:
            ln = struct.unpack_from("<I", b, 12)[0]
            doc = json.loads(b[20:20 + ln])
        else:
            doc = json.loads(b)
        lo, hi, tris = [1e30] * 3, [-1e30] * 3, 0
        for m in doc.get("meshes", []):
            for pr in m.get("primitives", []):
                a = doc["accessors"][pr["attributes"]["POSITION"]]
                for j in range(3):
                    lo[j] = min(lo[j], a["min"][j])
                    hi[j] = max(hi[j], a["max"][j])
                if "indices" in pr:
                    tris += doc["accessors"][pr["indices"]]["count"] // 3
                else:
                    tris += a["count"] // 3
        if hi[0] < -1e29:
            return None
        # glTF is Y up; Plane Sketch (and Blender) are Z up: (x, y, z) -> (x, -z, y)
        return [lo[0], -hi[2], lo[1]], [hi[0], -lo[2], hi[1]], tris
    except Exception:
        return None


def _bb(pts, tris):
    if not pts:
        return None
    lo = [min(p[j] for p in pts) for j in range(3)]
    hi = [max(p[j] for p in pts) for j in range(3)]
    return lo, hi, tris


MESH_EXT = {".stl": "stl", ".obj": "obj", ".glb": "glb", ".gltf": "gltf", ".3mf": "3mf"}
IMG_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


def new_id(prefix):
    return prefix + uuid.uuid4().hex[:8]


def store_mesh(data_or_path, name, fmt=None, source=""):
    if isinstance(data_or_path, (str, Path)):
        p = Path(data_or_path)
        data = p.read_bytes()
        fmt = fmt or MESH_EXT.get(p.suffix.lower())
    else:
        data = data_or_path
    fmt = (fmt or "stl").lower()
    if fmt not in MESH_EXT.values():
        raise ValueError(f"unsupported mesh format {fmt}")
    mid = new_id("b")
    (MESHES / f"{mid}.{fmt}").write_bytes(data)
    bb = {"stl": bbox_stl, "obj": bbox_obj}.get(fmt)
    r = bb(data) if bb else bbox_gltf(data, fmt == "glb") if fmt in ("glb", "gltf") else None
    meta = {"id": mid, "name": name, "format": fmt, "source": source[:20000], "created": time.time(),
            "bbox": [[round(v, 3) for v in r[0]], [round(v, 3) for v in r[1]]] if r else None,
            "triangles": r[2] if r else None}
    (MESHES / f"{mid}.json").write_text(json.dumps(meta), encoding="utf-8")
    return meta


def mesh_meta(mid):
    if not re.fullmatch(r"b[0-9a-f]{8}", mid or ""):
        return None
    p = MESHES / f"{mid}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def mesh_path(mid):
    m = mesh_meta(mid)
    if not m:
        raise ValueError(f'no mesh "{mid}" on this PC')
    return MESHES / f"{mid}.{m['format']}"


def store_image(data_or_path, label="", mime=None):
    if isinstance(data_or_path, (str, Path)):
        p = Path(data_or_path)
        data = p.read_bytes()
        mime = mime or IMG_EXT.get(p.suffix.lower(), "image/png")
    else:
        data = data_or_path
    if not mime:
        mime = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
    ext = {v: k for k, v in IMG_EXT.items()}[mime] if mime != "image/jpeg" else ".jpg"
    iid = new_id("g")
    (IMAGES / f"{iid}{ext}").write_bytes(data)
    meta = {"id": iid, "label": label, "mime": mime, "file": f"{iid}{ext}", "created": time.time()}
    (IMAGES / f"{iid}.json").write_text(json.dumps(meta), encoding="utf-8")
    return meta


def image_meta(iid):
    if not re.fullmatch(r"g[0-9a-f]{8}", iid or ""):
        return None
    p = IMAGES / f"{iid}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def image_path(iid):
    m = image_meta(iid)
    if not m:
        raise ValueError(f'no image "{iid}" on this PC')
    return IMAGES / m["file"]


# ---------------------------------------------------------------- tools

class Cancelled(Exception):
    pass


class Ctx:
    """What a tool gets: a work folder, the config, and helpers to run programs and hand back results."""

    def __init__(self, job):
        self.job = job
        self.config = CFG
        self.workdir = Path(job.dir) / f"t{len(job.tool_log)}_{uuid.uuid4().hex[:4]}"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.meshes, self.images = [], []

    def progress(self, msg):
        self.job.progress = msg

    def check(self):
        if self.job.cancelled:
            raise Cancelled()

    def image_path(self, iid):
        return image_path(iid)

    def mesh_path(self, mid):
        return mesh_path(mid)

    def add_mesh(self, path, name, source=""):
        m = store_mesh(path, name, source=source)
        self.meshes.append(m)
        return m

    def add_image(self, path, label=""):
        m = store_image(path, label)
        self.images.append(m)
        return m

    def run(self, cmd, timeout=900, cwd=None):
        """Run a program (list of arguments, never through a shell). Returns (exit code, output text)."""
        cmd = [str(c) for c in cmd]
        with HEAVY:
            self.check()
            p = subprocess.Popen(cmd, cwd=str(cwd or self.workdir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, text=True, errors="replace")
            self.job.procs.append(p)
            out, t0 = [], time.time()
            reader = threading.Thread(target=lambda: out.extend(p.stdout), daemon=True)
            reader.start()
            while p.poll() is None:
                if self.job.cancelled or time.time() - t0 > timeout:
                    p.kill()
                    reader.join(2)
                    if self.job.cancelled:
                        raise Cancelled()
                    return -1, "".join(out)[-4000:] + f"\n(stopped after {timeout} s)"
                time.sleep(0.2)
            reader.join(2)
            self.job.procs.remove(p)
            self.check()
            return p.returncode, "".join(out)[-4000:]


def find_program(cfg_value, names, patterns):
    """Find a desktop program: the path in bridge.json, then PATH, then the usual install folders (newest wins)."""
    if cfg_value and Path(cfg_value).exists():
        return str(cfg_value)
    for n in names:
        w = shutil.which(n)
        if w:
            return w
    found = []
    for pat in patterns:
        found += glob.glob(os.path.expandvars(pat))
    return sorted(found)[-1] if found else ""


class CommandTool:
    """A tool declared in bridge.json that runs one of your own programs."""

    def __init__(self, spec):
        self.spec = spec
        props = {}
        for k, v in spec.get("inputs", {}).items():
            v = dict(v)
            if v.get("format") in ("image", "mesh"):
                v["type"] = "string"
                v["description"] = (v.get("description", "") + f" ({v['format']} id)").strip()
            props[k] = v
        self.TOOL = {"name": spec["name"], "description": spec.get("description", ""),
                     "input_schema": {"type": "object", "properties": props, "required": spec.get("required", [])}}

    def available(self, ctx_cfg):
        if not self.spec.get("enabled", True):
            return False, "turned off in bridge.json (set enabled to true once its command is filled in)"
        exe = self.spec.get("command", [""])[0]
        if not (Path(exe).exists() or shutil.which(exe)):
            return False, f"program not found: {exe}"
        return True, ""

    def run(self, args, ctx):
        s = self.spec
        out_dir = ctx.workdir / "out"
        out_dir.mkdir(exist_ok=True)
        ext = s.get("output_ext", ".png" if s.get("outputs", "").startswith("image") else ".glb")
        vals = {"workdir": ctx.workdir, "output_dir": out_dir, "output": out_dir / f"result{ext}"}
        for k, v in s.get("inputs", {}).items():
            a = args.get(k, v.get("default", ""))
            if v.get("format") == "image" and a:
                a = ctx.image_path(a)
            elif v.get("format") == "mesh" and a:
                a = ctx.mesh_path(a)
            vals[k] = a
        cmd = [re.sub(r"\{(\w+)\}", lambda m: str(vals.get(m.group(1), m.group(0))), c) for c in s["command"]]
        ctx.progress(f"Running {s['name']}…")
        code, log = ctx.run(cmd, timeout=s.get("timeout", 1800), cwd=s.get("cwd") or None)
        files = sorted(f for f in out_dir.rglob("*") if f.is_file())
        kind = s.get("outputs", "meshes")
        made = []
        for f in files:
            if kind.startswith("mesh") and f.suffix.lower() in MESH_EXT:
                made.append(ctx.add_mesh(f, f"{s['name']} {f.stem}", source=json.dumps(args)))
            elif kind.startswith("image") and f.suffix.lower() in IMG_EXT:
                made.append(ctx.add_image(f, f"{s['name']}: {args.get('prompt', '')}"[:200]))
        if not made:
            raise RuntimeError(f"{s['name']} made no {kind} (exit code {code}). Last output:\n{log[-1500:]}")
        return {"text": f"{s['name']} finished.", "log": log[-800:]}


def load_tools():
    tools = {}
    for f in sorted((HERE / "tools").glob("*.py")):
        if f.name.startswith("_"):
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"psb_tool_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            tools[mod.TOOL["name"]] = mod
        except Exception as e:
            print(f"! could not load tool {f.name}: {e}")
    for s in CFG.get("command_tools", []):
        try:
            tools[s["name"]] = CommandTool(s)
        except Exception as e:
            print(f"! could not load command tool {s.get('name')}: {e}")
    return tools


TOOLS = load_tools()


def tool_list():
    out = []
    for name, t in TOOLS.items():
        ok, why = True, ""
        if hasattr(t, "available"):
            try:
                ok, why = t.available(CFG)
            except Exception as e:
                ok, why = False, str(e)
        out.append({"name": name, "description": t.TOOL["description"], "input_schema": t.TOOL["input_schema"],
                    "available": ok, "why": why})
    return out


ID_RE = {"image": r"g[0-9a-f]{8}", "mesh": r"b[0-9a-f]{8}"}


def validate_args(schema, args, command=False, where="args"):
    """Check tool arguments against a tool's input list before anything runs.

    Unknown keys, wrong types, out-of-range numbers, over-long strings and bad ids are refused.
    For your own command tools (command=True) a text value may not start with "-", so it can't
    be read as an extra option by your program.
    """
    def chk(s, v, p, depth):
        if depth > 6:
            raise ValueError(f"{p} is nested too deeply")
        t = s.get("type")
        if "enum" in s and v not in s["enum"]:
            raise ValueError(f"{p} must be one of {s['enum']}")
        if t == "object" or (t is None and "properties" in s):
            if not isinstance(v, dict):
                raise ValueError(f"{p} must be an object")
            props = s.get("properties")
            for r in s.get("required", []):
                if r not in v:
                    raise ValueError(f"{p}.{r} is required")
            if props is not None:
                for k, x in v.items():
                    if k not in props:
                        if s.get("additionalProperties") is True:
                            continue
                        raise ValueError(f"{p} has an unknown input {k!r}")
                    chk(props[k], x, f"{p}.{k}", depth + 1)
            elif len(json.dumps(v)) > 400_000:
                raise ValueError(f"{p} is too large")
        elif t == "array":
            if not isinstance(v, list):
                raise ValueError(f"{p} must be a list")
            if len(v) > int(s.get("maxItems", 50)):
                raise ValueError(f"{p} has too many items")
            for i, x in enumerate(v):
                chk(s.get("items", {}), x, f"{p}[{i}]", depth + 1)
        elif t in ("number", "integer"):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or (t == "integer" and not float(v).is_integer()):
                raise ValueError(f"{p} must be {'a whole number' if t == 'integer' else 'a number'}")
            if v != v or v in (float("inf"), float("-inf")):
                raise ValueError(f"{p} must be a finite number")
            if "minimum" in s and v < s["minimum"]:
                raise ValueError(f"{p} must be at least {s['minimum']}")
            if "maximum" in s and v > s["maximum"]:
                raise ValueError(f"{p} must be at most {s['maximum']}")
        elif t == "boolean":
            if not isinstance(v, bool):
                raise ValueError(f"{p} must be true or false")
        elif t == "string" or s.get("format") in ID_RE:
            if not isinstance(v, str):
                raise ValueError(f"{p} must be text")
            fmt = s.get("format")
            if fmt in ID_RE:
                if not re.fullmatch(ID_RE[fmt], v):
                    raise ValueError(f"{p} must be a {fmt} id")
                return
            lim = int(s.get("maxLength", 200_000 if p.endswith(".code") else 4000))
            if len(v) > lim:
                raise ValueError(f"{p} is longer than {lim} characters")
            if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in v):
                raise ValueError(f"{p} contains control characters")
            if command and v.lstrip().startswith("-"):
                raise ValueError(f"{p} may not start with '-'")

    chk(schema or {}, args, where, 0)


def is_command_tool(name):
    return isinstance(TOOLS.get(name), CommandTool)


def run_tool(job, name, args):
    t = TOOLS.get(name)
    if not t:
        raise ValueError(f'no tool "{name}"')
    validate_args(t.TOOL["input_schema"], args or {}, command=isinstance(t, CommandTool))
    if hasattr(t, "available"):
        ok, why = t.available(CFG)
        if not ok:
            raise RuntimeError(f"{name} is not available: {why}")
    ctx = Ctx(job)
    t0 = time.time()
    res = t.run(args or {}, ctx) or {}
    res = dict(res)
    res["meshes"], res["images"] = ctx.meshes, ctx.images
    job.tool_log.append({"tool": name, "args": {k: (v if len(str(v)) < 300 else str(v)[:300] + "…") for k, v in (args or {}).items()},
                         "seconds": round(time.time() - t0, 1), "meshes": [m["id"] for m in ctx.meshes],
                         "images": [m["id"] for m in ctx.images]})
    return res


# ---------------------------------------------------------------- Claude

BRIDGE_NOTE = """You are running through the Plane Sketch desktop bridge on the user's own PC, so besides the built-in part types you can call desktop tools.
- A tool that makes a mesh returns its id (like "b1a2b3c4d") and bounding box in millimetres. Put it in the model with a mesh part: {"type":"mesh","mesh":"<id>","position":[0,0,0],"rotate":[0,0,0],"scale":1,"op":"add","id":"...","note":"..."}. Meshes from OpenSCAD and Blender are already in model coordinates (Z up); meshes from image models come back at their own scale and position, so scale and move them to fit the sketches.
- Prefer built-in parts whenever they can express the shape, because they follow the user's strokes exactly and stay editable. Use OpenSCAD for precise mechanical detail (threads, chamfers, fillets, patterns, text), Blender to smooth, remesh, thicken or simplify a mesh, and image tools when the user asks for them or a sketch only becomes clear as a picture.
- If you rebuild the whole model as one mesh from a tool, replace the parts it covers rather than stacking duplicates.
- Desktop programs are slow (image-to-3D can take minutes), so call a tool only when it clearly helps, and never call the same thing twice to compare.
- To put a picture a tool made onto a layer so the user can trace or align to it, add "layer_images":[{"layer":"L1","image":"<image id>","opacity":0.6}] to your JSON reply.
"""


def extract_json(text):
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", t, re.S)
    if m:
        t = m.group(1)
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b < a:
        raise ValueError("no JSON in Claude's answer")
    return json.loads(t[a:b + 1])


def api_key():
    return os.environ.get("ANTHROPIC_API_KEY") or CFG.get("anthropic_api_key") or ""


def claude_route():
    r = CFG["claude"].get("route", "auto")
    has_sdk = importlib.util.find_spec("anthropic") is not None
    cli = shutil.which(CFG["claude"].get("cli_command", "claude"))
    if r in ("auto", "cli") and cli:
        return "cli", ""  # Claude Code on this PC: uses your Claude plan
    if r == "cli":
        return None, "Claude Code (the claude command) was not found on this PC"
    if r == "api" and api_key() and has_sdk:
        return "api", ""  # billed to your Anthropic API account
    if r == "api":
        return None, ("set ANTHROPIC_API_KEY or anthropic_api_key in bridge.json" if not api_key()
                      else "install the Anthropic package: py -m pip install anthropic")
    return None, "Claude Code (the claude command) was not found on this PC"


def api_schema(sch):
    """Copy of a tool's input schema without the page-only "format": "image"/"mesh" hints."""
    if isinstance(sch, dict):
        return {k: api_schema(v) for k, v in sch.items() if not (k == "format" and v in ("image", "mesh"))}
    if isinstance(sch, list):
        return [api_schema(v) for v in sch]
    return sch


def claude_api(job, req):
    import anthropic

    tier = req.get("tier") if req.get("tier") in ("quick", "default", "complex") else "default"
    model = CFG["claude"]["models"][tier]
    effort = CFG["claude"]["effort"].get(tier)
    client = anthropic.Anthropic(api_key=api_key(), timeout=900, max_retries=3)

    content, labels = [], []
    for i, im in enumerate(req.get("images", [])[:6]):
        data = base64.b64decode(im["data"])
        meta = store_image(data, im.get("label", ""))
        labels.append(f'{meta["id"]} = {im.get("label") or "picture " + str(i + 1)}')
        content.append({"type": "image", "source": {"type": "base64", "media_type": meta["mime"],
                                                    "data": base64.b64encode(data).decode()}})
    content.append({"type": "text", "text": req["prompt"]})

    avail = [t for t in tool_list() if t["available"]]
    tools = [{"name": t["name"], "description": t["description"], "input_schema": api_schema(t["input_schema"])} for t in avail]
    system = BRIDGE_NOTE
    system += "\nPICTURES you can pass to tools (the images in this message, in order): " + ("; ".join(labels) or "none")
    if req.get("model_mesh") and mesh_meta(req["model_mesh"]):
        mm = mesh_meta(req["model_mesh"])
        system += f'\nTHE CURRENT MODEL as one mesh, for tools that edit a mesh: {mm["id"]} (bbox {mm["bbox"]}).'
    if not tools:
        system += "\nNo desktop tools are switched on right now, so build with the built-in part types only."

    messages = [{"role": "user", "content": content}]
    rounds, max_rounds = 0, int(CFG["claude"].get("max_tool_rounds", 8))
    made_meshes, made_images = [], []
    while True:
        if job.cancelled:
            raise Cancelled()
        job.progress = "Claude is thinking…" if rounds == 0 else f"Claude is using the results (step {rounds + 1})…"
        kw = dict(model=model, max_tokens=int(CFG["claude"].get("max_tokens", 16000)), system=system, messages=messages)
        if tools:
            kw["tools"] = tools
        if effort:
            kw["output_config"] = {"effort": effort}
        if "haiku" not in model:
            kw["betas"] = ["server-side-fallback-2026-07-01"]
            kw["fallbacks"] = "default"
        resp = client.beta.messages.create(**kw)
        if resp.stop_reason == "refusal":
            raise RuntimeError("refused")
        if resp.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": resp.content})
            continue
        uses = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason == "tool_use" and uses:
            messages.append({"role": "assistant", "content": resp.content})
            results = []
            for u in uses:
                job.progress = f"Running {u.name} on your PC…"
                try:
                    r = run_tool(job, u.name, u.input)
                    made_meshes += r["meshes"]
                    made_images += r["images"]
                    summary = {"text": r.get("text", "done"),
                               "meshes": [{"id": m["id"], "name": m["name"], "bbox": m["bbox"], "triangles": m["triangles"]} for m in r["meshes"]],
                               "images": [{"id": m["id"], "label": m["label"]} for m in r["images"]]}
                    if r.get("log"):
                        summary["log"] = r["log"]
                    block = [{"type": "text", "text": json.dumps(summary)}]
                    for im in r["images"][:3]:
                        block.append({"type": "image", "source": {"type": "base64", "media_type": im["mime"],
                                                                  "data": base64.b64encode(image_path(im["id"]).read_bytes()).decode()}})
                    results.append({"type": "tool_result", "tool_use_id": u.id, "content": block})
                except Cancelled:
                    raise
                except Exception as e:
                    job.tool_log.append({"tool": u.name, "error": str(e)[:600]})
                    results.append({"type": "tool_result", "tool_use_id": u.id, "is_error": True, "content": str(e)[:3000]})
            rounds += 1
            if rounds >= max_rounds:
                results.append({"type": "text", "text": "That was the last tool step. Reply with the final JSON now, without calling tools."})
            messages.append({"role": "user", "content": results})
            if rounds > max_rounds:
                raise RuntimeError("Claude kept calling tools without finishing")
            continue
        if resp.stop_reason == "max_tokens":
            raise RuntimeError("Claude's answer was cut off; try the Normal setting or a smaller request")
        text = "".join(b.text for b in resp.content if b.type == "text")
        return text, made_meshes, made_images, resp.model


def claude_cli(job, req):
    d = Path(job.dir)
    paths = []
    for i, im in enumerate(req.get("images", [])[:6]):
        p = d / f"picture_{i + 1}.jpg"
        p.write_bytes(base64.b64decode(im["data"]))
        paths.append(f"{p.name}: {im.get('label', '')}")
    prompt = req["prompt"]
    if paths:
        prompt = ("The pictures mentioned below are files in the current folder; look at each with the Read tool before answering:\n"
                  + "\n".join(paths) + "\n\n" + prompt)
    cmd = [shutil.which(CFG["claude"].get("cli_command", "claude")), "-p", "--output-format", "json", "--allowedTools", "Read"]
    job.progress = "Claude Code is thinking…"
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)  # keep Claude Code on your Claude plan rather than API billing
    with HEAVY:
        p = subprocess.Popen(cmd, cwd=str(d), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace", env=env)
        job.procs.append(p)
        try:
            out, err = p.communicate(prompt, timeout=900)
        except subprocess.TimeoutExpired:
            p.kill()
            raise RuntimeError("Claude Code took longer than 15 minutes")
        finally:
            if p in job.procs:
                job.procs.remove(p)
    if job.cancelled:
        raise Cancelled()
    try:
        res = json.loads(out)
    except Exception:
        raise RuntimeError("Claude Code failed: " + (err or out)[-600:])
    if res.get("is_error"):
        raise RuntimeError("Claude Code: " + str(res.get("result"))[:600])
    return res.get("result", ""), [], [], "claude-code"


def claude_job(job, req):
    route, why = claude_route()
    if not route:
        raise RuntimeError(why)
    text, meshes, images, model = (claude_api if route == "api" else claude_cli)(job, req)
    try:
        res = extract_json(text)
    except Exception:
        raise RuntimeError("invalid_json")
    if not isinstance(res.get("parts"), list):
        raise RuntimeError("invalid_json")
    res["created_meshes"] = meshes
    res["created_images"] = images
    res["tool_log"] = job.tool_log
    res["route"], res["model"] = route, model
    return res


# ---------------------------------------------------------------- jobs

class Job:
    def __init__(self, kind):
        self.id = new_id("j")
        self.kind = kind
        self.dir = JOBS / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.status, self.progress, self.result, self.error = "running", "Starting…", None, None
        self.cancelled, self.procs, self.tool_log, self.started = False, [], [], time.time()

    def view(self):
        return {"id": self.id, "kind": self.kind, "status": self.status, "progress": self.progress,
                "result": self.result, "error": self.error, "seconds": round(time.time() - self.started)}


JOB_TABLE = {}


def cancel_job(job):
    job.cancelled = True
    for p in list(job.procs):
        try:
            p.kill()
        except Exception:
            pass


def start_job(req):
    kind = req.get("kind")
    if kind not in ("claude", "tool"):
        raise ValueError("kind must be claude or tool")
    job = Job(kind)
    JOB_TABLE[job.id] = job

    def work():
        try:
            if kind == "claude":
                job.result = claude_job(job, req)
            else:
                job.result = run_tool(job, req.get("tool"), req.get("args") or {})
            job.status, job.progress = "done", "Done"
        except Cancelled:
            job.status, job.progress = "cancelled", "Stopped"
        except Exception as e:
            if job.cancelled:
                job.status, job.progress = "cancelled", "Stopped"
                return
            job.status, job.error = "error", str(e)[:3000]
            traceback.print_exc()

    threading.Thread(target=work, daemon=True).start()
    return job


# ---------------------------------------------------------------- web server

def app_file():
    for p in (HERE / "app.html", HERE.parent / "app" / "plane-sketch.html", HERE.parent / "plane-sketch.html", HERE.parent / "index.html"):
        if p.exists():
            return p
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "PlaneSketchBridge/" + VERSION

    def log_message(self, fmt, *a):
        if "/api/jobs/" in (a[0] if a else ""):
            return
        sys.stderr.write("%s  %s\n" % (time.strftime("%H:%M:%S"), fmt % a))

    def send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def err(self, code, msg):
        self.send(code, {"error": msg})

    def authed(self):
        k = self.headers.get("X-Bridge-Key", "")
        return bool(k) and secrets.compare_digest(k, TOKEN)

    def body(self, limit=300 * 1024 * 1024):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("too large")
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            f = app_file()
            return self.send(200, f.read_bytes(), "text/html; charset=utf-8") if f else self.err(404, "the app file is missing: put app.html next to server.py, or keep the repo's app folder")
        if path == "/api/status":
            route, why = claude_route()
            return self.send(200, {"app": "plane-sketch-bridge", "version": VERSION, "authorized": self.authed(),
                                   "claude": {"ok": bool(route), "route": route, "why": why} if self.authed() else None})
        if not path.startswith("/api/"):
            return self.err(404, "not found")
        if not self.authed():
            return self.err(401, "pairing key missing or wrong")
        try:
            if path == "/api/tools":
                return self.send(200, {"tools": tool_list()})
            m = re.fullmatch(r"/api/jobs/(j[0-9a-f]{8})", path)
            if m:
                job = JOB_TABLE.get(m.group(1))
                return self.send(200, job.view()) if job else self.err(404, "no such job")
            m = re.fullmatch(r"/api/meshes/(b[0-9a-f]{8})(/meta)?", path)
            if m:
                meta = mesh_meta(m.group(1))
                if not meta:
                    return self.err(404, "no such mesh")
                if m.group(2):
                    return self.send(200, meta)
                return self.send(200, mesh_path(meta["id"]).read_bytes(), "application/octet-stream")
            m = re.fullmatch(r"/api/images/(g[0-9a-f]{8})", path)
            if m:
                meta = image_meta(m.group(1))
                return self.send(200, image_path(meta["id"]).read_bytes(), meta["mime"]) if meta else self.err(404, "no such image")
            return self.err(404, "not found")
        except Exception as e:
            traceback.print_exc()
            return self.err(500, str(e))

    def do_POST(self):
        path = self.path.split("?")[0]
        if not self.authed():
            return self.err(401, "pairing key missing or wrong")
        try:
            if path == "/api/meshes":
                fmt = (self.headers.get("X-Format") or "stl").lower()
                return self.send(200, store_mesh(self.body(), self.headers.get("X-Name", "mesh")[:120], fmt, "uploaded from the tablet"))
            if path == "/api/images":
                return self.send(200, store_image(self.body(), self.headers.get("X-Name", "")[:200]))
            if path == "/api/jobs":
                req = json.loads(self.body(64 * 1024 * 1024) or b"{}")
                return self.send(200, {"job": start_job(req).id})
            m = re.fullmatch(r"/api/jobs/(j[0-9a-f]{8})/cancel", path)
            if m:
                job = JOB_TABLE.get(m.group(1))
                if job:
                    cancel_job(job)
                return self.send(200, {"ok": True})
            return self.err(404, "not found")
        except Exception as e:
            traceback.print_exc()
            return self.err(400, str(e))


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent; this only picks the outgoing network card
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    import types
    import connector
    api = types.SimpleNamespace(DATA=DATA, VERSION=VERSION, tool_list=tool_list, validate_args=validate_args,
                                is_command_tool=is_command_tool, start_job=start_job, cancel_job=cancel_job, JOB_TABLE=JOB_TABLE,
                                store_mesh=store_mesh, store_image=store_image, mesh_meta=mesh_meta, image_meta=image_meta,
                                mesh_path=mesh_path, image_path=image_path)
    if "--revoke" in sys.argv:
        connector.revoke(api)
        return
    host, port = CFG.get("host", "127.0.0.1"), int(CFG.get("port", 8765))
    srv = ThreadingHTTPServer((host, port), Handler)
    route, why = claude_route()
    print(f"Plane Sketch bridge {VERSION}")
    print(f"  Claude for the local copy: {('via ' + ('your API key (billed to your API account)' if route == 'api' else 'Claude Code (your Claude plan)')) if route else 'not set up (' + why + ')'}")
    for t in tool_list():
        print(f"  {'+' if t['available'] else '-'} {t['name']}" + ("" if t["available"] else f"  ({t['why']})"))
    ccfg = CFG.get("connector") or {}
    if ccfg.get("enabled"):
        connector.start(api, ccfg)
    else:
        print("  Connector: off (set connector.enabled in bridge.json to use this PC from claude.ai)")
    if host in ("127.0.0.1", "localhost"):
        print(f"\nLocal copy of the app on this PC: http://127.0.0.1:{port}/#k={TOKEN}")
    else:
        print(f"\nOpen this on your tablet (same Wi-Fi), and bookmark it:\n  http://{lan_ip()}:{port}/#k={TOKEN}")
    print("\nKeep this window open while you use the app. Ctrl+C stops everything.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
