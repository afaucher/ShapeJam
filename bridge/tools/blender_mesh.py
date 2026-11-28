"""Blender tool for the Plane Sketch bridge: a fixed set of mesh operations run by Blender in the background.

Claude picks the operations; it never sends Blender code, so nothing but these steps can run.
"""
import glob
import json
import os
import shutil
from pathlib import Path

OPS = ["remesh", "smooth", "decimate", "solidify", "subdivide", "union", "difference", "intersect", "mirror", "fill_holes"]

TOOL = {
    "name": "blender_mesh",
    "description": (
        "Edit a mesh with Blender on the user's PC by applying operations in order, and get a new mesh id back. "
        "Operations: remesh {voxel_size mm} makes a clean watertight surface (do this first on messy meshes such as "
        "image-to-3D results); smooth {iterations, factor 0-1}; decimate {ratio 0-1} lowers the triangle count; "
        "solidify {thickness mm} turns a surface into a wall; subdivide {levels 1-3} rounds it off; "
        "union / difference / intersect {mesh: another mesh id} are booleans; mirror {axis x|y|z}; fill_holes {}. "
        "The result keeps the input's position and scale."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "mesh": {"type": "string", "format": "mesh", "description": "id of the mesh to edit"},
            "operations": {
                "type": "array",
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "properties": {
                        "op": {"type": "string", "enum": OPS},
                        "voxel_size": {"type": "number", "minimum": 0.2, "maximum": 20}, "iterations": {"type": "integer", "minimum": 1, "maximum": 100},
                        "factor": {"type": "number", "minimum": 0, "maximum": 1}, "ratio": {"type": "number", "minimum": 0.01, "maximum": 1},
                        "thickness": {"type": "number", "minimum": 0.1, "maximum": 50}, "levels": {"type": "integer", "minimum": 1, "maximum": 3},
                        "mesh": {"type": "string", "description": "other mesh id for union / difference / intersect"}, "axis": {"type": "string", "enum": ["x", "y", "z"]},
                    },
                    "required": ["op"],
                },
            },
            "name": {"type": "string", "description": "short name for the result"},
        },
        "required": ["mesh", "operations"],
    },
}


def find(cfg):
    p = cfg.get("blender", "")
    if p and Path(p).exists():
        return p
    w = shutil.which("blender")
    if w:
        return w
    hits = []
    for pat in (r"C:\Program Files\Blender Foundation\Blender*\blender.exe",
                os.path.expandvars(r"%LOCALAPPDATA%\Programs\Blender Foundation\Blender*\blender.exe"),
                r"C:\Program Files (x86)\Steam\steamapps\common\Blender\blender.exe",
                "/Applications/Blender.app/Contents/MacOS/Blender"):
        hits += glob.glob(pat)
    return sorted(hits)[-1] if hits else ""


def available(cfg):
    return (True, "") if find(cfg) else (False, "Blender not found; install it or set \"blender\" in bridge.json")


SCRIPT = r'''
import bpy, json, sys
job = json.load(open(sys.argv[sys.argv.index("--") + 1]))

def load(path):
    bpy.ops.object.select_all(action="DESELECT")
    ext = path.lower().rsplit(".", 1)[-1]
    before = set(bpy.data.objects)
    if ext == "stl":
        (bpy.ops.wm.stl_import if hasattr(bpy.ops.wm, "stl_import") else bpy.ops.import_mesh.stl)(filepath=path)
    elif ext == "obj":
        (bpy.ops.wm.obj_import if hasattr(bpy.ops.wm, "obj_import") else bpy.ops.import_scene.obj)(filepath=path)
    elif ext in ("glb", "gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    else:
        raise SystemExit("can't read " + ext)
    objs = [o for o in bpy.data.objects if o not in before and o.type == "MESH"]
    bpy.ops.object.select_all(action="DESELECT")
    for o in objs:
        o.select_set(True)
    bpy.context.view_layer.objects.active = objs[0]
    if len(objs) > 1:
        bpy.ops.object.join()
    o = bpy.context.view_layer.objects.active
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    return o

bpy.ops.wm.read_factory_settings(use_empty=True)
obj = load(job["input"])

def apply(mod):
    bpy.context.view_layer.objects.active = obj
    bpy.ops.object.modifier_apply(modifier=mod.name)

for st in job["ops"]:
    op = st["op"]
    if op == "remesh":
        m = obj.modifiers.new("r", "REMESH"); m.mode = "VOXEL"; m.voxel_size = float(st.get("voxel_size", 0.5)); apply(m)
    elif op == "smooth":
        m = obj.modifiers.new("s", "SMOOTH"); m.iterations = int(st.get("iterations", 5)); m.factor = float(st.get("factor", 0.5)); apply(m)
    elif op == "decimate":
        m = obj.modifiers.new("d", "DECIMATE"); m.ratio = float(st.get("ratio", 0.5)); apply(m)
    elif op == "solidify":
        m = obj.modifiers.new("t", "SOLIDIFY"); m.thickness = float(st.get("thickness", 2)); m.offset = 0; apply(m)
    elif op == "subdivide":
        m = obj.modifiers.new("u", "SUBSURF"); m.levels = m.render_levels = int(st.get("levels", 1)); apply(m)
    elif op == "mirror":
        m = obj.modifiers.new("m", "MIRROR"); a = "xyz".index(st.get("axis", "x")); m.use_axis = [i == a for i in range(3)]; apply(m)
    elif op in ("union", "difference", "intersect"):
        other = load(st["path"])
        bpy.context.view_layer.objects.active = obj
        m = obj.modifiers.new("b", "BOOLEAN"); m.operation = op.upper(); m.object = other; m.solver = "EXACT"; apply(m)
        bpy.data.objects.remove(other)
    elif op == "fill_holes":
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.mode_set(mode="EDIT"); bpy.ops.mesh.select_all(action="SELECT"); bpy.ops.mesh.fill_holes(sides=0)
        bpy.ops.mesh.normals_make_consistent(inside=False); bpy.ops.object.mode_set(mode="OBJECT")

bpy.ops.object.select_all(action="DESELECT"); obj.select_set(True)
if hasattr(bpy.ops.wm, "stl_export"):
    bpy.ops.wm.stl_export(filepath=job["output"], export_selected_objects=True, ascii_format=False)
else:
    bpy.ops.export_mesh.stl(filepath=job["output"], use_selection=True)
print("PSB_TRIS", sum(len(p.vertices) - 2 for p in obj.data.polygons))
'''


def run(args, ctx):
    exe = find(ctx.config)
    w = ctx.workdir
    src = ctx.mesh_path(args["mesh"])
    ops = []
    for st in args.get("operations") or []:
        st = dict(st)
        if st.get("op") not in OPS:
            raise ValueError(f"unknown operation {st.get('op')}")
        if st["op"] in ("union", "difference", "intersect"):
            st["path"] = str(ctx.mesh_path(st["mesh"]))
        ops.append(st)
    if not ops:
        raise ValueError("no operations given")
    out = w / "result.stl"
    (w / "job.json").write_text(json.dumps({"input": str(src), "output": str(out), "ops": ops}), encoding="utf-8")
    (w / "run.py").write_text(SCRIPT, encoding="utf-8")
    ctx.progress("Blender is working on the mesh…")
    code, log = ctx.run([exe, "-b", "--factory-startup", "--python", "run.py", "--", "job.json"], timeout=900)
    if not out.exists() or out.stat().st_size < 100:
        raise RuntimeError("Blender failed:\n" + log[-2500:])
    m = ctx.add_mesh(out, args.get("name") or "Blender result", source=json.dumps(args["operations"]))
    return {"text": f"Blender applied {', '.join(o['op'] for o in ops)}; {m['triangles']} triangles."}
