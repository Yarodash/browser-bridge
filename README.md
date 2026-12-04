# browser_bridge

Lets Claude Code see and drive the Chrome tabs you share with it: a Tampermonkey userscript (badge «Claude: раздать доступ к вкладке»), a local HTTP bridge on 127.0.0.1:8766 and an MCP server.

- `start-bridge.bat` starts the bridge; the userscript is served at http://127.0.0.1:8766/claude-bridge.user.js
- MCP: `claude mcp add -s user browser-bridge -- <venv python> -I tools/bridge_mcp.py` (needs `pip install mcp`)
- Full docs: [tools/BRIDGE.md](tools/BRIDGE.md)
