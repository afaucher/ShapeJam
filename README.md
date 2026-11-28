# ShapeJam

Sketch on flat layers placed in 3D with a tablet pen, mark spots, talk, and let Claude build a printable model that matches every layer.

Two parts:

- **[app/plane-sketch.html](app/plane-sketch.html)**: Plane Sketch, a single-file web app (three.js). It's published as a claude.ai artifact, where Claude runs on your own claude.ai plan. It also works opened from the desktop bridge.
- **[bridge/](bridge/)**: a small Python program for your PC that runs OpenSCAD, Blender and your own image models. The claude.ai copy of the app reaches it through a claude.ai custom connector named **ShapeJam**.

## Getting started

1. Open Plane Sketch on claude.ai (link from whoever shared it with you), or open `app/plane-sketch.html` through the bridge.
2. To use your PC's tools, set up the bridge. The easiest way is to paste [docs/claude-code-setup-prompt.md](docs/claude-code-setup-prompt.md) into Claude Code on that PC. [bridge/README.md](bridge/README.md) has the same steps by hand.
3. Read [docs/security.md](docs/security.md) before exposing the connector: it explains what's reachable and how to turn it off.

## Private settings

Nothing private belongs in this repo. Your tunnel address, tokens and local paths live in `bridge/bridge.json` and `bridge/data/`, which git ignores. Start from `bridge/bridge.example.json`.
