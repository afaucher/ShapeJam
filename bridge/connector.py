"""ShapeJam connector: lets the Plane Sketch page on claude.ai use this PC's tools.

claude.ai calls custom connectors from Anthropic's servers, so this endpoint has
to be reachable from the internet. It is built to be safe to expose:

- It listens on 127.0.0.1 only. The only way in from outside is the tunnel you
  point at it (Tailscale Funnel, Cloudflare Tunnel or similar).
- Every MCP call needs an OAuth access token. Getting one requires typing a
  one-time approval code that only this PC's console shows, so nobody can
  connect without being at your PC.
- Only claude.ai's own sign-in callback is accepted as a redirect.
- It offers a fixed set of operations: list tools, upload or download a mesh or
  picture, start / watch / cancel a desktop tool. No shell, no file paths, no
  Claude calls (Claude runs in the claude.ai page, on your own plan).
- Tool arguments are checked against each tool's input list before anything
  runs; uploads are size-capped and type-checked; jobs are rate-limited.
- Every request is written to data/connector/audit.log (never tokens or file
  contents).
- Off switches: set "enabled": false under "connector" in bridge.json, run
  `py server.py --revoke` to cut off every connection, stop the tunnel, or
  press Ctrl+C.

Nothing in this file is private. Your public address, tokens and settings live
in bridge.json and data/, which git ignores.
"""
import base64
import hashlib
import html
import ipaddress
import json
import secrets
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULTS = {
    "enabled": False,
    "port": 8766,
    "public_url": "",  # e.g. https://my-pc.example-tailnet.ts.net  (no trailing slash)
    "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
    "ip_check": "log",  # off | log | enforce
    "client_ip_header": "X-Forwarded-For",  # header the tunnel sets with the caller's address (rightmost entry is used)
    "allow_ips": ["160.79.104.0/21"],  # Anthropic's published outbound range
    "access_token_minutes": 60,
    "refresh_token_days": 30,
    "max_grant_days": 90,
    "max_upload_mb": 25,
    "max_jobs_per_hour": 60,
    "max_queued_jobs": 3,
}

PROTOCOLS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
CHUNK_IN = 700 * 1024  # base64 characters per put_file call (claude.ai limits a call's input to 1 MiB)
CHUNK_OUT = 512 * 1024  # bytes per get_file call
LOCK = threading.Lock()


def now():
    return time.time()


def h(s):
    return hashlib.sha256(s.encode()).hexdigest()


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Store:
    """OAuth clients and grants, kept as hashes in data/connector/oauth.json."""

    def __init__(self, folder):
        self.folder = folder
        self.path = folder / "oauth.json"
        folder.mkdir(parents=True, exist_ok=True)
        self.data = {"clients": {}, "grants": {}}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                print("! data/connector/oauth.json was unreadable; every connection must be approved again")

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data), encoding="utf-8")
        tmp.replace(self.path)

    def revoke_all(self):
        self.data = {"clients": {}, "grants": {}}
        self.save()


class Connector:
    def __init__(self, api, cfg):
        self.api = api  # functions from server.py
        c = dict(DEFAULTS)
        c.update(cfg or {})
        self.cfg = c
        self.base = (c.get("public_url") or "").rstrip("/")
        self.folder = api.DATA / "connector"
        self.store = Store(self.folder)
        self.audit_path = self.folder / "audit.log"
        self.pending = {}  # authorize request id -> details (memory only)
        self.codes = {}  # auth code hash -> details (memory only, 60 s)
        self.failed = []  # times of wrong approval codes
        self.job_times = []
        self.uploads = {}  # upload id -> {kind, name, fmt, parts:[bytes], size, t}
        self.my_jobs = set()
        self.nets = [ipaddress.ip_network(n) for n in c.get("allow_ips") or []]

    # ---------------------------------------------------------- helpers

    def audit(self, ip, what, ok, detail=""):
        line = json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "ip": ip, "what": what, "ok": ok, "detail": str(detail)[:300]})
        with LOCK:
            with open(self.audit_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            # the same record in the bridge window, so you can watch connections and requests as they happen
            print(f"  {time.strftime('%H:%M:%S')}  {'ok  ' if ok else 'FAIL'}  {what:<14} {str(ip):<15} {str(detail)[:120]}".rstrip(), flush=True)

    def resource(self):
        return self.base + "/mcp"

    def ip_ok(self, ip):
        mode = self.cfg.get("ip_check", "log")
        if mode == "off" or not self.nets:
            return True
        try:
            inside = any(ipaddress.ip_address(ip) in n for n in self.nets)
        except ValueError:
            inside = False
        return inside or mode != "enforce"

    def new_approval(self):
        a = f"{secrets.randbelow(10 ** 8):08d}"
        return a

    # ---------------------------------------------------------- OAuth

    def metadata_resource(self):
        return {"resource": self.resource(), "authorization_servers": [self.base], "scopes_supported": ["shapejam"],
                "bearer_methods_supported": ["header"], "resource_name": "ShapeJam desktop bridge"}

    def metadata_as(self):
        return {"issuer": self.base, "authorization_endpoint": self.base + "/authorize", "token_endpoint": self.base + "/token",
                "registration_endpoint": self.base + "/register", "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"], "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": ["shapejam"]}

    def register(self, body):
        uris = body.get("redirect_uris") or []
        if not isinstance(uris, list) or not uris or any(u not in self.cfg["redirect_uris"] for u in uris):
            raise ValueError("invalid_redirect_uri")
        with LOCK:
            clients = self.store.data["clients"]
            if len(clients) >= 20:  # drop the oldest that has no live grant
                live = {g["client"] for g in self.store.data["grants"].values()}
                for cid in sorted(clients, key=lambda k: clients[k]["t"]):
                    if cid not in live:
                        del clients[cid]
                        break
                if len(clients) >= 20:
                    raise ValueError("too many clients; run py server.py --revoke")
            cid = "sj_" + secrets.token_urlsafe(16)
            clients[cid] = {"redirect_uris": uris, "name": str(body.get("client_name", ""))[:80], "t": now()}
            self.store.save()
        return {"client_id": cid, "client_id_issued_at": int(now()), "redirect_uris": uris, "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}

    def check_authorize(self, q):
        cid = q.get("client_id", "")
        client = self.store.data["clients"].get(cid)
        ru = q.get("redirect_uri", "")
        if not client or ru not in client["redirect_uris"] or ru not in self.cfg["redirect_uris"]:
            return None, "This sign-in request isn't from a known claude.ai connection. Remove the connector in claude.ai and add it again."
        if q.get("response_type") != "code" or q.get("code_challenge_method") != "S256" or len(q.get("code_challenge", "")) < 43:
            return None, "This sign-in request is missing required security settings."
        res = q.get("resource")
        if res and res.rstrip("/") != self.resource():
            return None, "This sign-in request is for a different address than this bridge's public_url."
        return {"client": cid, "redirect_uri": ru, "challenge": q["code_challenge"], "state": q.get("state", ""),
                "scope": "shapejam"}, ""

    def locked(self):
        t = now()
        self.failed = [x for x in self.failed if t - x < 3600]
        return len(self.failed) >= 10

    def start_pending(self, req):
        with LOCK:
            for k in [k for k, v in self.pending.items() if now() - v["t"] > 300]:
                del self.pending[k]
            rid = secrets.token_urlsafe(18)
            code = self.new_approval()
            self.pending[rid] = dict(req, t=now(), code=code, tries=0)
        print("\n" + "=" * 60)
        print("  A device is asking to connect ShapeJam to this PC.")
        print(f"  If that's you, type this approval code there:  {code[:4]} {code[4:]}")
        print("  It works once and expires in 5 minutes. If it isn't you, ignore it.")
        print("=" * 60 + "\n")
        return rid

    def finish_pending(self, rid, typed, deny):
        with LOCK:
            p = self.pending.get(rid)
            if not p or now() - p["t"] > 300:
                self.pending.pop(rid, None)
                return None, "expired"
            if deny:
                del self.pending[rid]
                return p, "denied"
            typed = "".join(ch for ch in typed if ch.isdigit())
            if not secrets.compare_digest(typed, p["code"]):
                p["tries"] += 1
                self.failed.append(now())
                if p["tries"] >= 3:
                    del self.pending[rid]
                    return None, "too_many"
                return None, "wrong"
            del self.pending[rid]
            code = secrets.token_urlsafe(32)
            self.codes[h(code)] = {"client": p["client"], "redirect_uri": p["redirect_uri"], "challenge": p["challenge"],
                                   "scope": p["scope"], "t": now()}
            return dict(p, auth_code=code), "ok"

    def issue(self, client, scope, family=None, started=None):
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        t = now()
        g = self.store.data["grants"]
        fam = family or secrets.token_hex(8)
        for k in [k for k, v in g.items() if v.get("family") == fam]:
            g[k]["rotated"] = True  # older refresh tokens of this connection stop working
        g[h(refresh)] = {"client": client, "scope": scope, "family": fam, "access": h(access),
                         "access_exp": t + 60 * int(self.cfg["access_token_minutes"]),
                         "refresh_exp": t + 86400 * int(self.cfg["refresh_token_days"]),
                         "started": started or t, "rotated": False}
        for k in [k for k, v in g.items() if v["refresh_exp"] < t or (v["rotated"] and t - v.get("started", t) > 86400 * 100)]:
            del g[k]
        self.store.save()
        return {"access_token": access, "token_type": "Bearer", "expires_in": 60 * int(self.cfg["access_token_minutes"]),
                "refresh_token": refresh, "scope": scope}

    def token(self, form):
        gt = form.get("grant_type")
        with LOCK:
            if gt == "authorization_code":
                c = self.codes.pop(h(form.get("code", "")), None)
                for k in [k for k, v in self.codes.items() if now() - v["t"] > 60]:
                    del self.codes[k]
                if not c or now() - c["t"] > 60:
                    raise PermissionError("invalid_grant")
                if form.get("client_id") != c["client"] or form.get("redirect_uri") != c["redirect_uri"]:
                    raise PermissionError("invalid_grant")
                ver = form.get("code_verifier", "")
                if not (43 <= len(ver) <= 128) or not secrets.compare_digest(b64url(hashlib.sha256(ver.encode()).digest()), c["challenge"]):
                    raise PermissionError("invalid_grant")
                return self.issue(c["client"], c["scope"])
            if gt == "refresh_token":
                g = self.store.data["grants"]
                rec = g.get(h(form.get("refresh_token", "")))
                if not rec or rec["refresh_exp"] < now() or form.get("client_id") != rec["client"]:
                    raise PermissionError("invalid_grant")
                if rec["rotated"]:  # an old refresh token came back: assume it leaked, cut off the whole connection
                    for k in [k for k, v in g.items() if v.get("family") == rec["family"]]:
                        del g[k]
                    self.store.save()
                    print("! An old ShapeJam refresh token was reused, so that connection was cut off. Reconnect in claude.ai if it was you.")
                    raise PermissionError("invalid_grant")
                if now() - rec["started"] > 86400 * int(self.cfg["max_grant_days"]):
                    raise PermissionError("invalid_grant")
                return self.issue(rec["client"], rec["scope"], rec["family"], rec["started"])
        raise ValueError("unsupported_grant_type")

    def bearer_ok(self, header):
        if not header.startswith("Bearer "):
            return False
        ah = h(header[7:].strip())
        t = now()
        for v in self.store.data["grants"].values():
            if not v["rotated"] and secrets.compare_digest(v["access"], ah) and v["access_exp"] > t:
                return True
        return False

    # ---------------------------------------------------------- MCP tools

    def tool_defs(self):
        ro = {"readOnlyHint": True, "openWorldHint": False}
        return [
            {"name": "bridge_info", "annotations": dict(ro, title="List desktop tools"),
             "description": "List the desktop tools on the user's PC (OpenSCAD, Blender, image models), with their inputs and whether each is available, plus this bridge's limits.",
             "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
            {"name": "put_file", "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False, "title": "Upload a mesh or picture"},
             "description": "Upload a mesh (stl, obj, glb, 3mf) or a picture (png, jpeg, webp) to the PC in base64 chunks of at most 700 KB. "
                            "Send the first chunk without upload_id, then pass the returned upload_id with each next chunk; set last=true on the final one. Returns the new id.",
             "inputSchema": {"type": "object", "additionalProperties": False, "required": ["kind", "data"],
                             "properties": {"kind": {"type": "string", "enum": ["mesh", "image"]},
                                            "name": {"type": "string", "maxLength": 120},
                                            "format": {"type": "string", "enum": ["stl", "obj", "glb", "3mf"]},
                                            "data": {"type": "string", "maxLength": CHUNK_IN},
                                            "upload_id": {"type": "string", "maxLength": 40},
                                            "last": {"type": "boolean"}}}},
            {"name": "start_tool", "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False, "title": "Start a desktop tool"},
             "description": "Start one desktop tool with arguments that follow its input list from bridge_info. Mesh and picture inputs take ids from put_file or from earlier results. Returns a job id; follow it with job_status.",
             "inputSchema": {"type": "object", "additionalProperties": False, "required": ["tool", "args"],
                             "properties": {"tool": {"type": "string", "maxLength": 64}, "args": {"type": "object"}}}},
            {"name": "job_status", "annotations": dict(ro, title="Check a desktop job"),
             "description": "Status of a job from start_tool. Waits up to wait_seconds (max 25) for it to finish. When done, lists the meshes and pictures it made.",
             "inputSchema": {"type": "object", "additionalProperties": False, "required": ["job"],
                             "properties": {"job": {"type": "string", "maxLength": 20}, "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 25}}}},
            {"name": "cancel_job", "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False, "title": "Stop a desktop job"},
             "description": "Stop a running job from start_tool.",
             "inputSchema": {"type": "object", "additionalProperties": False, "required": ["job"], "properties": {"job": {"type": "string", "maxLength": 20}}}},
            {"name": "get_file", "annotations": dict(ro, title="Download a mesh or picture"),
             "description": "Download a mesh or picture made on the PC, in base64 chunks of 512 KB. Call with offset 0, then with next_offset until done is true.",
             "inputSchema": {"type": "object", "additionalProperties": False, "required": ["kind", "id"],
                             "properties": {"kind": {"type": "string", "enum": ["mesh", "image"]}, "id": {"type": "string", "maxLength": 20},
                                            "offset": {"type": "integer", "minimum": 0}}}},
        ]

    def call(self, name, a, ip):
        api = self.api
        if name == "bridge_info":
            return {"version": api.VERSION, "tools": [{k: t[k] for k in ("name", "description", "input_schema", "available", "why")} for t in api.tool_list()],
                    "limits": {"chunk_in": CHUNK_IN, "chunk_out": CHUNK_OUT, "max_upload_mb": self.cfg["max_upload_mb"],
                               "max_jobs_per_hour": self.cfg["max_jobs_per_hour"]}}
        if name == "put_file":
            return self.put_file(a)
        if name == "start_tool":
            tool = a.get("tool")
            t = now()
            with LOCK:
                self.job_times = [x for x in self.job_times if t - x < 3600]
                if len(self.job_times) >= int(self.cfg["max_jobs_per_hour"]):
                    raise RuntimeError("too many desktop jobs this hour; try again later")
                running = [j for j in self.my_jobs if api.JOB_TABLE.get(j) and api.JOB_TABLE[j].status == "running"]
                if len(running) >= int(self.cfg["max_queued_jobs"]):
                    raise RuntimeError("the PC is still busy with earlier jobs; wait for them or cancel one")
                self.job_times.append(t)
            info = {x["name"]: x for x in api.tool_list()}.get(tool)
            if not info:
                raise ValueError(f'no tool "{tool}"')
            if not info["available"]:
                raise RuntimeError(f"{tool} is not available: {info['why']}")
            api.validate_args(info["input_schema"], a.get("args") or {}, command=api.is_command_tool(tool))
            job = api.start_job({"kind": "tool", "tool": tool, "args": a.get("args") or {}})
            self.my_jobs.add(job.id)
            detail = tool
            code = (a.get("args") or {}).get("code")
            if isinstance(code, str):
                detail += f" code sha256={h(code)[:16]} len={len(code)}"
            self.audit(ip, "start_tool", True, detail + " job=" + job.id)
            return {"job": job.id}
        if name in ("job_status", "cancel_job"):
            jid = a.get("job", "")
            job = api.JOB_TABLE.get(jid) if jid in self.my_jobs else None
            if not job:
                raise ValueError("no such job")
            if name == "cancel_job":
                api.cancel_job(job)
                return {"ok": True}
            end = now() + min(25, max(0, int(a.get("wait_seconds") or 0)))
            while job.status == "running" and now() < end:
                time.sleep(0.5)
            v = {"job": job.id, "status": job.status, "progress": job.progress, "seconds": round(now() - job.started)}
            if job.status == "done":
                r = job.result or {}
                v["text"] = r.get("text", "")
                if r.get("log"):
                    v["log"] = str(r["log"])[-1500:]
                v["meshes"] = [{k: m.get(k) for k in ("id", "name", "format", "bbox", "triangles")} for m in r.get("meshes", [])]
                v["images"] = [{k: m.get(k) for k in ("id", "label", "mime")} for m in r.get("images", [])]
            if job.status == "error":
                v["error"] = str(job.error)[-2000:]
            return v
        if name == "get_file":
            kind, fid = a.get("kind"), a.get("id", "")
            meta = api.mesh_meta(fid) if kind == "mesh" else api.image_meta(fid)
            if not meta:
                raise ValueError("no such file")
            p = api.mesh_path(fid) if kind == "mesh" else api.image_path(fid)
            total = p.stat().st_size
            off = max(0, int(a.get("offset") or 0))
            with open(p, "rb") as f:
                f.seek(off)
                chunk = f.read(CHUNK_OUT)
            end = off + len(chunk)
            out = {"id": fid, "offset": off, "next_offset": end, "total": total, "done": end >= total,
                   "data": base64.b64encode(chunk).decode()}
            if off == 0:
                out["meta"] = {k: meta.get(k) for k in ("name", "label", "format", "mime", "bbox", "triangles", "source")}
                if out["meta"].get("source"):
                    out["meta"]["source"] = out["meta"]["source"][:4000]
            return out
        raise ValueError(f"unknown tool {name}")

    def put_file(self, a):
        kind = a.get("kind")
        try:
            raw = base64.b64decode(a.get("data", ""), validate=True)
        except Exception:
            raise ValueError("data is not valid base64")
        cap = int(self.cfg["max_upload_mb"]) * 1024 * 1024
        with LOCK:
            for k in [k for k, v in self.uploads.items() if now() - v["t"] > 600]:
                del self.uploads[k]
            uid = a.get("upload_id")
            if uid:
                u = self.uploads.get(uid)
                if not u or u["kind"] != kind:
                    raise ValueError("unknown upload_id; start the upload again")
            else:
                if len(self.uploads) >= 8:
                    raise RuntimeError("too many uploads in progress")
                uid = secrets.token_urlsafe(12)
                u = self.uploads[uid] = {"kind": kind, "name": str(a.get("name") or kind)[:120], "fmt": a.get("format"), "parts": [], "size": 0, "t": now()}
            u["parts"].append(raw)
            u["size"] += len(raw)
            u["t"] = now()
            if u["size"] > cap:
                del self.uploads[uid]
                raise ValueError(f"file is larger than {self.cfg['max_upload_mb']} MB")
            if not a.get("last"):
                return {"upload_id": uid, "received": u["size"]}
            del self.uploads[uid]
        data = b"".join(u["parts"])
        if kind == "image":
            mime = sniff_image(data)
            if not mime:
                raise ValueError("not a png, jpeg or webp picture")
            meta = self.api.store_image(data, u["name"], mime)
            return {"id": meta["id"], "kind": "image"}
        fmt = (u["fmt"] or "stl").lower()
        if not sniff_mesh(data, fmt):
            raise ValueError(f"that doesn't look like a {fmt} file")
        meta = self.api.store_mesh(data, u["name"], fmt, "uploaded from claude.ai")
        return {"id": meta["id"], "kind": "mesh", "bbox": meta.get("bbox"), "triangles": meta.get("triangles")}

    # ---------------------------------------------------------- JSON-RPC

    def rpc(self, msg, ip):
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if mid is None:
            return None  # notification
        if method == "initialize":
            want = params.get("protocolVersion")
            res = {"protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0], "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "shapejam-bridge", "title": "ShapeJam desktop bridge", "version": self.api.VERSION},
                   "instructions": "Tools on the user's own PC for the Plane Sketch app. Results are meshes and pictures by id."}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": self.tool_defs()}
        elif method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            t0 = now()
            try:
                if not isinstance(args, dict):
                    raise ValueError("arguments must be an object")
                schema = {d["name"]: d["inputSchema"] for d in self.tool_defs()}.get(name)
                if schema is None:
                    raise ValueError(f"unknown tool {name}")
                self.api.validate_args(schema, args)
                out = self.call(name, args, ip)
                if name != "start_tool":
                    self.audit(ip, name, True, f"{round((now() - t0) * 1000)} ms")
                res = {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out}
            except Exception as e:
                self.audit(ip, name, False, e)
                res = {"content": [{"type": "text", "text": str(e)[:2000]}], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}
        return {"jsonrpc": "2.0", "id": mid, "result": res}


def sniff_image(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return None


def sniff_mesh(b, fmt):
    if fmt == "stl":
        if len(b) >= 84:
            n = int.from_bytes(b[80:84], "little")
            if len(b) == 84 + 50 * n:
                return True
        return b[:5].lower() == b"solid"
    if fmt == "obj":
        head = b[:4096]
        return b"\x00" not in head and (b"\nv " in b"\n" + head or b"\nf " in b"\n" + head)
    if fmt == "glb":
        return b[:4] == b"glTF"
    if fmt == "3mf":
        return b[:2] == b"PK"
    return False


PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect ShapeJam</title><style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:30rem;margin:3rem auto;padding:0 1rem;color:#222;background:#fafafa}}
h1{{font-size:1.3rem}} input{{font:1.6rem monospace;letter-spacing:.2em;width:11ch;padding:.3rem .5rem}}
button{{font:inherit;padding:.5rem 1rem;margin:.8rem .5rem 0 0}} .msg{{color:#a33}} .host{{font-family:monospace;background:#eee;padding:0 .3rem}}
</style></head><body>{body}</body></html>"""


def page(body):
    return PAGE.format(body=body).encode()


class Handler(BaseHTTPRequestHandler):
    server_version = "ShapeJam"
    sys_version = ""
    C = None  # Connector, set by start()

    def log_message(self, fmt, *a):
        pass  # everything worth keeping goes to the audit log

    def client_ip(self):
        hdr = self.C.cfg.get("client_ip_header") or ""
        v = self.headers.get(hdr, "") if hdr else ""
        if v:
            return v.split(",")[-1].strip()  # the tunnel appends the real caller last; earlier entries can be forged
        return self.client_address[0]

    def send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://claude.ai; frame-ancestors 'none'; base-uri 'none'")
            self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("request too large")
        return self.rfile.read(n) if n else b""

    def unauthorized(self):
        md = self.C.base + "/.well-known/oauth-protected-resource"
        self.send(401, {"error": "invalid_token"}, extra={"WWW-Authenticate": f'Bearer resource_metadata="{md}", scope="shapejam"'})

    def gate(self, what):
        ip = self.client_ip()
        if not self.C.ip_ok(ip):
            self.C.audit(ip, what, False, "address not allowed")
            self.send(403, {"error": "forbidden"})
            return None
        return ip

    def do_GET(self):
        C = self.C
        u = urllib.parse.urlsplit(self.path)
        path = u.path
        try:
            if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
                return self.send(200, C.metadata_resource())
            if path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
                return self.send(200, C.metadata_as())
            if path == "/authorize":
                ip = self.client_ip()
                if C.locked():
                    C.audit(ip, "authorize", False, "locked")
                    return self.send(429, page("<h1>Too many wrong codes</h1><p>Approvals are paused for an hour. Restart the bridge on your PC to reset.</p>"), "text/html; charset=utf-8")
                q = dict(urllib.parse.parse_qsl(u.query))
                req, why = C.check_authorize(q)
                if not req:
                    C.audit(ip, "authorize", False, why)
                    return self.send(400, page(f"<h1>Can't connect</h1><p>{html.escape(why)}</p>"), "text/html; charset=utf-8")
                rid = C.start_pending(req)
                C.audit(ip, "authorize", True, "approval code shown on console")
                host = urllib.parse.urlsplit(req["redirect_uri"]).hostname
                return self.send(200, page(
                    "<h1>Connect ShapeJam to your PC</h1>"
                    f"<p>This lets <span class=\"host\">{html.escape(host)}</span> run OpenSCAD, Blender and your image tools on your PC.</p>"
                    "<p>Type the approval code that just appeared in the bridge window on your PC. If no code appeared, don't continue.</p>"
                    f"<form method=\"post\" action=\"/authorize\"><input type=\"hidden\" name=\"rid\" value=\"{rid}\">"
                    "<input name=\"code\" inputmode=\"numeric\" autocomplete=\"one-time-code\" maxlength=\"9\" required autofocus>"
                    "<br><button name=\"go\" value=\"allow\">Connect</button><button name=\"go\" value=\"deny\" formnovalidate>Cancel</button></form>"), "text/html; charset=utf-8")
            if path == "/mcp":
                return self.send(405, b"", extra={"Allow": "POST"})
            if path == "/":
                return self.send(200, page("<h1>ShapeJam desktop bridge</h1><p>This address is for the ShapeJam connector in claude.ai.</p>"), "text/html; charset=utf-8")
            return self.send(404, {"error": "not found"})
        except Exception:
            traceback.print_exc()
            return self.send(500, {"error": "server_error"})

    def do_POST(self):
        C = self.C
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path == "/register":
                ip = self.gate("register")
                if not ip:
                    return
                try:
                    out = C.register(json.loads(self.body(16 * 1024) or b"{}"))
                    C.audit(ip, "register", True)
                    return self.send(201, out)
                except ValueError as e:
                    C.audit(ip, "register", False, e)
                    return self.send(400, {"error": "invalid_redirect_uri" if "redirect" in str(e) else "invalid_client_metadata", "error_description": str(e)})
            if path == "/authorize":
                ip = self.client_ip()
                form = dict(urllib.parse.parse_qsl(self.body(4096).decode("utf-8", "replace")))
                p, status = C.finish_pending(form.get("rid", ""), form.get("code", ""), form.get("go") == "deny")
                C.audit(ip, "approve", status == "ok", status)
                if status in ("ok", "denied"):
                    q = {"state": p["state"], "iss": C.base}
                    if status == "ok":
                        q["code"] = p["auth_code"]
                    else:
                        q["error"] = "access_denied"
                    loc = p["redirect_uri"] + ("&" if "?" in p["redirect_uri"] else "?") + urllib.parse.urlencode(q)
                    if status == "ok":
                        print("  Approved: a new ShapeJam connection can use this PC now.")
                    return self.send(302, b"", "text/plain", {"Location": loc})
                msg = {"wrong": "That code doesn't match. Check the bridge window and try again.",
                       "too_many": "Too many wrong tries. Start connecting again from claude.ai.",
                       "expired": "This request expired. Start connecting again from claude.ai."}[status]
                again = "" if status != "wrong" else (
                    f"<form method=\"post\" action=\"/authorize\"><input type=\"hidden\" name=\"rid\" value=\"{html.escape(form.get('rid', ''))}\">"
                    "<input name=\"code\" inputmode=\"numeric\" autocomplete=\"one-time-code\" maxlength=\"9\" required autofocus>"
                    "<br><button name=\"go\" value=\"allow\">Connect</button></form>")
                return self.send(400 if status != "wrong" else 200, page(f"<h1>Connect ShapeJam</h1><p class=\"msg\">{msg}</p>{again}"), "text/html; charset=utf-8")
            if path == "/token":
                ip = self.gate("token")
                if not ip:
                    return
                form = dict(urllib.parse.parse_qsl(self.body(8192).decode("utf-8", "replace")))
                try:
                    out = C.token(form)
                    C.audit(ip, "token", True, form.get("grant_type"))
                    return self.send(200, out)
                except PermissionError as e:
                    C.audit(ip, "token", False, f"{form.get('grant_type')} {e}")
                    return self.send(400, {"error": str(e)})
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
            if path == "/mcp":
                ip = self.gate("mcp")
                if not ip:
                    return
                origin = self.headers.get("Origin")
                if origin and origin not in ("https://claude.ai", "https://claude.com", "https://www.claude.ai"):
                    C.audit(ip, "mcp", False, "origin " + origin[:60])
                    return self.send(403, {"error": "forbidden origin"})
                if not C.bearer_ok(self.headers.get("Authorization", "")):
                    C.audit(ip, "mcp", False, "no or bad token")
                    return self.unauthorized()
                raw = self.body(2 * 1024 * 1024)
                try:
                    msg = json.loads(raw)
                except Exception:
                    return self.send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                if not isinstance(msg, dict):
                    return self.send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "send one message per request"}})
                out = C.rpc(msg, ip)
                if out is None:
                    return self.send(202, b"")
                return self.send(200, out)
            return self.send(404, {"error": "not found"})
        except Exception:
            traceback.print_exc()
            return self.send(500, {"error": "server_error"})

    def do_DELETE(self):
        self.send(405, b"")


def start(api, cfg):
    """Start the connector in a background thread. Returns the Connector, or None with a printed reason."""
    c = Connector(api, cfg)
    if not c.base.startswith("https://"):
        print("  Connector: off. Set connector.public_url in bridge.json to your tunnel's https address (see README).")
        return None
    Handler.C = c
    srv = ThreadingHTTPServer(("127.0.0.1", int(c.cfg["port"])), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    live = sum(1 for g in c.store.data["grants"].values() if not g["rotated"])
    print(f"  Connector: on at {c.base}/mcp  (local port {c.cfg['port']}, {live} approved connection{'s' if live != 1 else ''}, address check: {c.cfg['ip_check']})")
    return c


def revoke(api):
    s = Store(api.DATA / "connector")
    n = len(s.data["grants"])
    s.revoke_all()
    print(f"Removed every ShapeJam connection ({n} token record{'s' if n != 1 else ''}). claude.ai must be approved again to use this PC.")
