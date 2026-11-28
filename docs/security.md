# How the ShapeJam connector is secured

The Plane Sketch page on claude.ai reaches your PC through a claude.ai custom connector. claude.ai calls connectors from Anthropic's servers, so the connector must be reachable from the internet. These are the layers that make that safe enough for a personal PC.

## What we chose

| Layer | Choice | Why |
| - | - | - |
| Way in | Tailscale Funnel to `127.0.0.1:8766` | Outbound-only: no router port forwarding. TLS ends on your PC, and Funnel's relays can't read the traffic. A stable `*.ts.net` address with no domain to buy. |
| Listener | The connector binds `127.0.0.1` only | Nothing on your Wi-Fi or the internet can reach it except through the tunnel you point at it. |
| Sign-in | OAuth 2.1 with PKCE, run by the bridge itself | claude.ai custom connectors sign in with OAuth. Static API-key headers are a beta limited to some organizations, and Anthropic's own MCP tunnels are an Enterprise-only research preview, so neither is available to a personal account. |
| Who can approve | An 8-digit code printed only in the bridge window | A stranger who finds the address can't get a token without being at your PC. 3 tries per request, 10 wrong codes per hour pauses approvals. |
| Who can sign in | Only `https://claude.ai/api/mcp/auth_callback` | Stops anyone using the bridge's sign-in to hand tokens to some other site. |
| Tokens | Access 1 hour, refresh 30 days and rotated, re-approve after 90 days | Stored only as SHA-256 hashes in `data/connector/oauth.json`. Reusing an old refresh token cuts off that whole connection (it means a token leaked). |
| Caller address | Optional allowlist of Anthropic's range `160.79.104.0/21` | Starts in `log` mode. After you confirm what address the tunnel reports, `enforce` refuses calls from anywhere else even with a valid token. |
| What it can do | 6 fixed operations: list tools, upload or download a mesh or picture, start / check / cancel a tool | No shell, no file paths, no Claude calls, no settings changes. |
| Inputs | Checked against each tool's input list before it runs | Unknown keys, wrong types, out-of-range numbers, long text and malformed ids are refused. Uploads are capped at 25 MB and must really be png/jpeg/webp or stl/obj/glb/3mf. |
| Programs | Run as argument lists, never through a shell, one at a time, with timeouts | Text passed to your own commands can't start with `-`, so it can't become an extra option. |
| OpenSCAD | `include`, `use`, `surface` and any `import` other than a mesh you passed in are refused | OpenSCAD can read any file on disk otherwise. |
| Blender | A fixed list of operations with clamped numbers | Claude never sends Blender code. |
| Load | 60 jobs an hour, 3 running at once | Limits damage from a runaway loop. |
| Record | `data/connector/audit.log`, echoed in the bridge window | One line per request: time, address, operation, result. Never tokens or file contents; OpenSCAD code is logged as a hash. |

## What's left, honestly

- **Anyone can see the address exists.** Funnel addresses are public. Without a token they get a 401 and nothing else.
- **Prompt injection.** Text inside an imported picture, mesh name or OpenSCAD file could try to steer Claude. The worst it can do is make Claude call the same six operations: burn CPU time, or make a wrong mesh. It can't read your files or run commands.
- **Bugs in the desktop programs.** A deliberately broken mesh could crash Blender or OpenSCAD. Keep them updated. For more isolation, run the bridge under a separate standard Windows account that can't see your documents.
- **Your claude.ai account is the key.** Anyone signed in to your claude.ai account can use the connector. Use two-step sign-in on that account.
- **The tunnel provider.** Tailscale handles the connection and sees its metadata (when, how much), not its contents.

## Off switches

- Close the bridge window, or Ctrl+C: nothing answers.
- `tailscale funnel reset`: the public address goes away.
- `py server.py --revoke`: every token stops working at once.
- `"enabled": false` under `connector` in `bridge.json`: the connector doesn't start.

## Alternatives we didn't pick

- **Cloudflare Tunnel** with a WAF rule allowing only Anthropic's range, and Cloudflare Access in front of the approval page. Strong edge filtering, but it needs a domain on Cloudflare, and Cloudflare decrypts the traffic at its edge.
- **ngrok** with its traffic policy for IP restrictions. Works, but the free tier's limits change often.
- **Local only** (the bridge serves the app on your Wi-Fi and Claude Code runs Claude). Nothing is exposed to the internet, but the claude.ai copy can't use your PC that way.

## Sources

- [Anthropic: authentication for connectors](https://claude.com/docs/connectors/building/authentication.md)
- [Anthropic: MCP tunnels](https://claude.com/docs/connectors/mcp-tunnels/overview.md)
- [Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel.md)
- [Cloudflare: secure MCP servers with Access](https://developers.cloudflare.com/cloudflare-one/access-controls/ai-controls/secure-mcp-servers/)
