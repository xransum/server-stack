"""
mcp_common — shared library for personal MCP services.

Provides: auth, backup, config, db (BaseDb, DbRegistry), discord, health,
context (current_user), server factory.
Each MCP service installs this as a local editable dependency.
"""
