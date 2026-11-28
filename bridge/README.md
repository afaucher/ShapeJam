# ShapeJam desktop bridge

A small Python program for your PC. It runs desktop tools for Plane Sketch: OpenSCAD, Blender, and your own image-to-3D and image-to-image models.

The main way to use it is the **ShapeJam connector**. The copy of Plane Sketch on claude.ai keeps using Claude on your own claude.ai plan, and calls your PC's tools through a claude.ai custom connector. No API key is involved.

```
tablet: Plane Sketch on claude.ai ──> claude.ai (Claude, your plan)
                                          │  custom connector "ShapeJam", OAuth
                                          ▼
                     tunnel (Tailscale Funnel) ──> your PC: 127.0.0.1:8766 connector.py
                                                               └──> OpenSCAD, Blender, your image models
```

claude.ai calls connectors from Anthropic's servers, so the connector has to be reachable from the internet. See [../docs/security.md](../docs/security.md) for how it's locked down. In short: it listens on 127.0.0.1 only, a tunnel is the only way in, every call needs a token, and getting a token needs an approval code that only your PC's bridge window shows.

The easiest setup is to hand [../docs/claude-code-setup-prompt.md](../docs/claude-code-setup-prompt.md) to Claude Code on your PC. The steps below are the same thing by hand.

## 1. Install (Windows, one time)

```
winget install Python.Python.3.12
winget install OpenSCAD.OpenSCAD
winget install BlenderFoundation.Blender
winget install Tailscale.Tailscale
```

The bridge needs only Python's standard library.

## 2. Settings

Copy `bridge.example.json` to `bridge.json` (the first run does this for you). `bridge.json` and the `data` folder are private and git ignores them: never commit or share them.

- `openscad`, `blender`: leave empty to find them automatically, or give the full path to the program.
- `command_tools`: your own image models (step 5).
- `connector`: step 3.

## 3. The connector and its tunnel

1. Sign in to Tailscale on the PC. Turn on Funnel for this PC when Tailscale asks (it's a setting in your tailnet's admin page).
2. Forward a public https address to the connector: `tailscale funnel --bg 8766`. It prints an address like `https://your-pc.your-tailnet.ts.net`.
3. In `bridge.json`, under `connector`: set `public_url` to that address (no slash at the end) and `enabled` to `true`.
4. Start the bridge: `py server.py`. It should print `Connector: on at https://…/mcp`.
5. In claude.ai: Settings, Connectors, Add custom connector. Name it exactly **ShapeJam**, URL `https://your-pc.your-tailnet.ts.net/mcp`, and leave the OAuth fields empty. Press Connect.
6. A page asks for an approval code. The bridge window shows an 8-digit code at the same moment; type it in. The code works once, for 5 minutes. If a code ever appears that you didn't ask for, ignore it.
7. Open Plane Sketch on claude.ai, go to Tools, Your PC, and press Connect to your PC.

After you've connected once, look at `data/connector/audit.log`. The `mcp` lines should show addresses starting with `160.79.10` (Anthropic's range, 160.79.104.0/21). If they do, set `"ip_check": "enforce"` and restart, so calls from anywhere else are refused even with a valid token.

## 4. Using it

- **Build with Claude** in Plane Sketch offers Claude your desktop tools while it builds. The status line says which ones it used.
- **Run a desktop tool yourself** (Tools panel) has a form for each tool. Pictures can come from the current view, a layer's picture, or a layer seen straight on; meshes from the current model or any imported mesh. New meshes are added as parts; new pictures go on the active layer.
- Slow tools (image-to-3D can take minutes) work best from the form, which waits as long as needed. When Claude calls one, it waits about two minutes per step.

## 5. Connect your image models

Under `command_tools` in `bridge.json` there are two entries, `image_to_3d` and `image_to_image`, switched off. For each one you use:

1. Set `command` to the command line that runs your model, one argument per string. Use the placeholders `{image}` (path to the input picture), `{output_dir}` (folder to write results into), `{output}` (one output file), `{workdir}`, and any input name such as `{prompt}`, `{variants}` or `{strength}`.
2. Set `cwd` to the folder the command runs in.
3. `outputs` is `"meshes"` (every .stl/.obj/.glb/.gltf/.ply written to `{output_dir}` comes back) or `"images"` (every .png/.jpg/.webp, or the single `{output}` file).
4. Set `enabled` to `true` and restart.

Edit `description` so Claude knows when the tool helps; that text is all it sees. Each value is passed as its own argument, never through a shell, and text values can't start with `-`.

## 6. Adding more tools

- **A command:** another entry in `command_tools`, as in step 5.
- **A Python file:** drop a `.py` file into `tools/` with `TOOL = {"name", "description", "input_schema"}`, an optional `available(config)` and `run(args, ctx)`. See `tools/openscad_render.py`. `ctx.add_mesh()` and `ctx.add_image()` hand results back; `ctx.run()` runs a program with cancel and timeout handled.

An input marked `"format": "image"` or `"format": "mesh"` gets a picker in the app and arrives as a file path. Give numbers a `minimum` and `maximum` and text a `maxLength`: the bridge refuses anything outside the input list before a tool runs.

## 7. Turning it off

- **For a while:** close the bridge window (or Ctrl+C), and run `tailscale funnel reset` to take the public address down.
- **Cut off every connection:** `py server.py --revoke`. claude.ai then needs a new approval code.
- **For good:** set `connector.enabled` to `false`, remove the connector in claude.ai, and turn Funnel off.

## Without the connector (this PC or your Wi-Fi only)

The bridge also serves Plane Sketch itself at `http://127.0.0.1:8765` (it prints the full address with its pairing key). In that copy, Claude runs through Claude Code on this PC, on your Claude plan; make sure `ANTHROPIC_API_KEY` isn't set if you don't want API billing, or set `claude.route` to `"api"` to use a key on purpose. To use that copy from the tablet over Wi-Fi, set `"host": "0.0.0.0"` and allow Python on **Private** networks only. Projects saved in one copy don't appear in the other; move them with a project file.
