# E2E fixtures: NetboxMCP / ObsidianMCP with synthetic backends

For a real end-to-end run (gateway → managed stack → MCP server → backend) without touching a
production NetBox or vault.

1. `prepare.sh <NetboxMCP> <ObsidianMCP> <out>` builds the two stack directories (upstream files +
   a mock NetBox API and a mock read-only WebDAV vault in the same compose project).
2. Install them as managed stacks (see `docs/DEPLOYMENT.md`), bring them up, register both in the
   admin web, approve **only the read-only tools** (NetBox 12, Obsidian 4), create a client with
   allow rules for both servers.
3. Run `client.py` once per access path (see its docstring for the environment variables).

The tokens/passwords in these files are fake and only valid for the mock backends.
