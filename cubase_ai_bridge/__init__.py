"""
AI Bridge — two-way link between an MCP client and Cubase's MIDI Remote API.

Cubase side: midi_remote/cubaseaibridge_aibridge.js (generated from
cubase_ai_bridge/script_template.js by cubase_ai_bridge/generate.py).
Python side: server (stdio MCP entry), protocol (SysEx framing), client (ports + state cache),
ops (mixer / inserts / transport / commands), tools (MCP tool layer).
"""
