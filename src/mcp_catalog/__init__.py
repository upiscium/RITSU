"""MCP Server Registry / Catalog (#21, DES-RITSU-M03).

The server definition lives in files on the host (compose labels). What this
package stores is only (a) the fact that an administrator registered a server and
(b) a rebuildable snapshot of what the server reported. Neither is the source of
truth for the server definition.
"""
