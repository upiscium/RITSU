"""MCP Gateway (#22, DES-RITSU-M04).

Per-server endpoints for registered MCP servers. Decisions come from
``src.client_auth``; this package only enforces them and relays traffic.
Controls and logs apply to requests that pass through RITSU only (bypassing the
gateway is Not Supported).
"""
