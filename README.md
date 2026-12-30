# wechat-archive

Let your AI agent read your own WeChat history on your Mac, quickly, locally, and read-only.

```bash
wx with 张伟                     # your conversation with someone
wx said alex --since 7d          # what someone said this week, in every chat
wx search "中国银行"              # full-text search
wx inbox --kind link             # links you sent to yourself
```

## Setup

You need a Mac with Apple Silicon, [Homebrew](https://brew.sh), and WeChat for Mac 4.x.

```bash
git clone https://github.com/jetsonearth/wechat-archive.git && cd wechat-archive
./install.sh
```

Then open your agent (Claude Code, Codex, …) and say *"set up this skill"* (or *"帮我设置这个 skill"*). The installer has already added the skill, so the agent runs `wx doctor` and walks you through the rest. You can also do the steps yourself:

1. **Log in to WeChat for Mac.**
2. **Capture the database keys once.** Quit WeChat, then run `wx setup --capture`. A temporary copy of WeChat opens; click Enter Weixin. Your real WeChat is never modified and no `sudo` is needed.
3. **Bring your phone's history to the Mac.** WeChat for Mac only has what arrived after you logged in, and wx can only read what's on the Mac. On your phone, go to Me → Settings → General → Manage Chat History → Migrate → Migrate to computer, and choose all chats. Keep both devices on the same Wi-Fi.
4. **Check it.** Run `wx doctor`. It shows how far back your history goes and how much of your media is stored at full size.

Keep WeChat for Mac logged in afterwards, so new messages keep arriving.

## How it works

WeChat for Mac stores messages in encrypted SQLite databases. `wx` keeps the keys in `~/.wechat-archive`, opens WeChat's live databases read-only, and maintains a single local index there. Before each query it syncs only what's new, usually in well under a second. No database is ever copied, and the index is about 0.75 KB per message.

## Privacy

Everything stays on your Mac. The keys and the index are readable only by you (`chmod 600`). `wx` cannot send messages or change anything in WeChat. It is meant for your own account on your own Mac.

## Remote MCP connector

`wx_mcp` wraps the installed local `wx` with the official Python MCP SDK's Streamable HTTP transport. The server listens only on `127.0.0.1:8765`; a Cloudflare Quick Tunnel forwards HTTPS requests to `/mcp`. Both the local and public endpoints require the same bearer token. This connector gives the remote client access to your WeChat history and permitted attachments: use it only with a service you trust. The token is a password; anyone holding it can query the archive while the tunnel is running.

The tools are `search`, `with`, `said`, `inbox`, `who`, `chats`, `read`, `status`, and `get_file`. The first eight map to the corresponding `wx` commands and their supported options, including `no_sync`. `get_file` returns a base64 MCP embedded resource, limited to 10 MiB. It accepts only files in the current account's `msg/file`, `msg/attach`, or `msg/video` directories whose paths have already appeared in an MCP `wx` result during this server process. Request `media: true` first; after a server restart, query again. Symlink escapes are rejected.

`wx` syncs its local index before a query unless `no_sync` is set. The connector has no message-sending or WeChat-modifying tools. It does not change `wx` behavior; as with `wx`, the actual supported behavior of each option is determined by the installed `wx` version.

### Install and start on macOS

Requires Homebrew, `uv`, a working `~/.local/bin/wx`, and Python 3.10 or newer. Run from this checkout:

```bash
brew install cloudflared
uv sync --extra mcp --python 3.13
./scripts/wx-mcp-install
wx-mcp-url
```

The install script creates a random token at `~/.config/wx-mcp/token` if one does not exist (directory mode 700, file mode 600), installs two per-user launchd agents, and starts them. Existing tokens are preserved. The agents start at user login and restart after a crash. The checkout and its `.venv` must stay in place.

Quick Tunnel URLs change when the tunnel process restarts, including after a reboot. Run `wx-mcp-url` again and update the connector's Server URL. Quick Tunnels are for temporary use and have no uptime guarantee. Only run one tunnel agent for this setup.

### Add to Grok Bot

Create a custom connector with:

- Name: `WeChat` (or any name)
- Type: `Remote HTTPS`
- Server URL: the complete output of `wx-mcp-url`, ending in `/mcp`
- Header key: `Authorization`
- Header value: `Bearer ` followed by the contents of `~/.config/wx-mcp/token`

To copy the complete header value without printing the token, run:

```bash
{ printf 'Bearer '; tr -d '\n' < "$HOME/.config/wx-mcp/token"; } | pbcopy
```

Paste it into the header value field and clear the clipboard when finished, for example with `pbcopy </dev/null`. Keep the file and value private.

### Operations

```bash
# Restart the server or tunnel. Restarting the tunnel changes its URL.
launchctl kickstart -k "gui/$(id -u)/com.jetson.wx-mcp"
launchctl kickstart -k "gui/$(id -u)/com.jetson.wx-mcp-tunnel"

# View the current public endpoint and logs.
wx-mcp-url
tail -f "$HOME/Library/Logs/wx-mcp/server.err.log"
tail -f "$HOME/Library/Logs/wx-mcp/tunnel-current.log"

# Rotate the token immediately; update the connector header afterwards.
./scripts/wx-mcp-rotate-token

# Synthetic tests and local/public end-to-end checks (no chat content printed).
bash tests/run.sh
.venv/bin/python tests/mcp_unit.py
.venv/bin/python tests/mcp_resource.py
.venv/bin/python tests/mcp_e2e.py http://127.0.0.1:8765/mcp
.venv/bin/python tests/mcp_e2e.py "$(wx-mcp-url)"
```

To uninstall the agents and URL shortcut, run:

```bash
launchctl bootout "gui/$(id -u)/com.jetson.wx-mcp-tunnel"
launchctl bootout "gui/$(id -u)/com.jetson.wx-mcp"
rm "$HOME/Library/LaunchAgents/com.jetson.wx-mcp-tunnel.plist" "$HOME/Library/LaunchAgents/com.jetson.wx-mcp.plist" "$HOME/.local/bin/wx-mcp-url"
```

The token and logs remain under `~/.config/wx-mcp/` and `~/Library/Logs/wx-mcp/`; remove those separately if no longer needed. The Homebrew package can be removed with `brew uninstall cloudflared` if it is not used elsewhere.

### Later: stable hostname with a named Cloudflare Tunnel

This requires signing in to Cloudflare and a domain managed in the account. Nothing in the Quick Tunnel setup logs in or creates DNS records. To migrate:

1. Authenticate with `cloudflared tunnel login`, then create a tunnel with `cloudflared tunnel create wx-mcp`. Note its UUID and credentials-file path.
2. Run `cloudflared tunnel route dns wx-mcp wx.example.com`, replacing the hostname with your own domain.
3. Create `~/.cloudflared/config.yml`, substituting your UUID, home directory, and hostname:

   ```yaml
   tunnel: YOUR-TUNNEL-UUID
   credentials-file: /Users/YOUR-USER/.cloudflared/YOUR-TUNNEL-UUID.json
   ingress:
     - hostname: wx.example.com
       service: http://127.0.0.1:8765
       originRequest:
         httpHostHeader: 127.0.0.1:8765
     - service: http_status:404
   ```

4. Stop the Quick Tunnel agent and change its launchd program to run `cloudflared tunnel --config /Users/YOUR-USER/.cloudflared/config.yml run wx-mcp`, then reload the agent. Keep the MCP server and its bearer authentication enabled. Set the connector URL to `https://wx.example.com/mcp`.

Cloudflare documents [Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) and [locally managed tunnels](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/create-local-tunnel/).
