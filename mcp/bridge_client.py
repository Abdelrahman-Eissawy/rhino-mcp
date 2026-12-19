# -*- coding: utf-8 -*-
"""Talks to aec_rhino_bridge.py running inside Rhino (localhost TCP, JSON lines)."""
import json
import os
import socket
import uuid

from mini_mcp import ToolError

HOST = os.environ.get("AEC_MCP_RHINO_HOST", "127.0.0.1")
PORT = int(os.environ.get("AEC_MCP_RHINO_PORT", "9876"))
HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE_PATH = os.path.normpath(os.path.join(HERE, "..", "rhino_bridge", "aec_rhino_bridge.py"))

NOT_RUNNING = (
    "Cannot reach the Rhino bridge on %s:%d. Make sure Rhino (8 or newer) is open and the bridge is running. "
    "In Rhino's command line type:  _-ScriptEditor _Run \"%s\"  "
    "(the installer can add this to Rhino's startup commands so it runs automatically)."
)


def call(cmd, args=None, timeout=120.0):
    args = {k: v for k, v in (args or {}).items() if v is not None}
    args["_timeout"] = timeout
    payload = json.dumps({"id": uuid.uuid4().hex, "cmd": cmd, "args": args}) + "\n"
    try:
        s = socket.create_connection((HOST, PORT), timeout=5)
    except OSError:
        raise ToolError(NOT_RUNNING % (HOST, PORT, BRIDGE_PATH))
    try:
        s.settimeout(timeout + 10)
        s.sendall(payload.encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            buf += chunk
    except socket.timeout:
        raise ToolError("Rhino did not answer within %.0fs. It may be busy or showing a dialog. "
                        "Pass a larger 'timeout' for heavy operations." % timeout)
    finally:
        s.close()
    if not buf:
        raise ToolError("Bridge closed the connection without a reply. Check Rhino's command line for errors.")
    resp = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    if not resp.get("ok"):
        raise ToolError(resp.get("error") or "Unknown bridge error")
    return resp.get("result")
