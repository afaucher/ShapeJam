# Setup prompt for Claude Code

Open Claude Code on the PC that will run the tools, and paste everything below the line.

---

Help me set up the ShapeJam desktop bridge on this Windows PC. It lets the Plane Sketch page on claude.ai run OpenSCAD, Blender and my own image models through a claude.ai custom connector named "ShapeJam". The code is in the public repo https://github.com/afaucher/ShapeJam.

Rules for this whole session:

- Ask me before you install anything, change a system setting (firewall, services, startup items, Tailscale settings), create an account or turn on Tailscale Funnel. Say what and why in one line, then wait for my yes.
- Private values stay on this PC: `bridge/bridge.json`, `bridge/data/` and environment variables. Never put them in the repo, a commit, a branch, an issue, a pull request or your setup report. That includes my tunnel address, tailnet name, tokens, approval codes, my user name and my local folder paths.
- Don't weaken the bridge's security to make something work. Don't skip the approval code, widen the redirect list, bind the connector to anything but 127.0.0.1, forward ports on my router, or turn the address check off once it's enforced. If something is in the way, stop and tell me.
- Before any commit, run `git status` and `git diff --cached` and check that no private file or value is included.

Steps:

1. Ask me which folder to use, clone the repo there, and read `README.md`, `CLAUDE.md`, `bridge/README.md` and `docs/security.md`.
2. Check what's installed: Python 3.11 or newer, OpenSCAD, Blender, Tailscale. List what's missing with the winget commands from `bridge/README.md`, and install only what I say yes to.
3. Create `bridge/bridge.json` from `bridge.example.json`. Fill in OpenSCAD and Blender only if they aren't found automatically.
4. Ask me about my image-to-3D and image-to-image models: where they live and how I run them. Fill in `command_tools`, run each command once by hand with a sample picture to prove it works, then set `enabled` to true.
5. Tunnel: once I say yes, set up Tailscale Funnel to `127.0.0.1:8766` (`tailscale funnel --bg 8766`). Put the https address it gives in `connector.public_url` (no trailing slash), set `connector.enabled` to true, and keep `ip_check` at `"log"`.
6. Start `py server.py` in its own window and check its startup lines. Then check from this PC that `https://<address>/.well-known/oauth-protected-resource` returns JSON and that a POST to `https://<address>/mcp` with no token gets 401.
7. Walk me through adding the connector in claude.ai: Settings, Connectors, Add custom connector, name exactly `ShapeJam`, URL `https://<address>/mcp`, OAuth fields left empty. When I press Connect, a page asks me for the 8-digit approval code that the bridge window shows; tell me to type it there. Don't read the code out to me in chat or save it anywhere.
8. Have me open Plane Sketch on claude.ai, go to Tools, Your PC, press Connect to your PC, then run the OpenSCAD form with `cube(10);`. Ask me what I see.
9. Read `bridge/data/connector/audit.log`. If the `mcp` lines show addresses inside `160.79.104.0/21`, set `ip_check` to `"enforce"`, restart the bridge, and have me repeat step 8. If they show something else (127.0.0.1, a 100.x address, or nothing), leave it at `"log"` and tell me which header or address you saw, without any other private detail.
10. Ask whether I want the bridge to start when I sign in to Windows. Do nothing there unless I say yes.
11. Finish with a setup report that I'll paste back to Claude on claude.ai. Include: versions of Python, OpenSCAD, Blender and Tailscale; each tool and whether it's available; whether the address check is enforced; what worked in steps 6 to 9; and any problem with the exact error text. Leave out addresses, tailnet names, tokens, codes, user names and file paths.

If you need to change any code in the repo to make this work, make a branch, commit only the code change, push it, open a pull request against main with a short description, and give me its link. Never commit `bridge.json` or anything in `bridge/data/`.

To turn everything off later: close the bridge window, run `tailscale funnel reset`, and run `py server.py --revoke` to cut off every connection.
