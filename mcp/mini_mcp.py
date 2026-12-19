# -*- coding: utf-8 -*-
"""
Minimal, dependency-free MCP (Model Context Protocol) server over stdio.
Implements: initialize, ping, tools/list, tools/call (+ notifications).
Only needs the Python standard library (3.8+).
"""
import json
import sys
import traceback

SUPPORTED_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]


def _log(*a):
    print(*a, file=sys.stderr, flush=True)


class ToolError(Exception):
    """Raise to return an isError tool result with an actionable message."""


class MCPServer(object):
    def __init__(self, name, version, instructions=""):
        self.name, self.version, self.instructions = name, version, instructions
        self.tools = {}

    def tool(self, name, description, properties=None, required=None, annotations=None):
        schema = {"type": "object", "properties": properties or {}, "additionalProperties": False}
        if required:
            schema["required"] = required

        def deco(fn):
            t = {"name": name, "description": description.strip(), "inputSchema": schema}
            if annotations:
                t["annotations"] = annotations
            self.tools[name] = (t, fn)
            return fn
        return deco

    # ---- result formatting -------------------------------------------------
    @staticmethod
    def _format(result):
        content = []
        if isinstance(result, dict):
            imgs = []
            for k in list(result.keys()):
                if k.startswith("_image_png_base64"):
                    imgs.append(result.pop(k))
            for b64 in imgs:
                content.append({"type": "image", "data": b64, "mimeType": "image/png"})
            content.insert(0, {"type": "text", "text": json.dumps(result, indent=1, ensure_ascii=False)})
            # exec_python returns {"stdout", "error", ...} when the user code raised
            is_error = bool(result.get("error")) and "stdout" in result
            return {"content": content, "structuredContent": result, "isError": is_error}
        if isinstance(result, str):
            return {"content": [{"type": "text", "text": result}], "isError": False}
        return {"content": [{"type": "text", "text": json.dumps(result, indent=1, ensure_ascii=False)}],
                "isError": False}

    # ---- dispatch ----------------------------------------------------------
    def _handle(self, msg):
        method, mid = msg.get("method"), msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            req = params.get("protocolVersion")
            ver = req if req in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
            return {"protocolVersion": ver,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": self.name, "version": self.version},
                    "instructions": self.instructions}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [t for t, _ in self.tools.values()]}
        if method == "tools/call":
            name = params.get("name")
            if name not in self.tools:
                raise _RpcError(-32602, "Unknown tool: %s" % name)
            _, fn = self.tools[name]
            try:
                return self._format(fn(**(params.get("arguments") or {})))
            except ToolError as e:
                return {"content": [{"type": "text", "text": "Error: %s" % e}], "isError": True}
            except TypeError as e:
                return {"content": [{"type": "text", "text": "Bad arguments for %s: %s" % (name, e)}], "isError": True}
            except Exception as e:
                _log(traceback.format_exc())
                return {"content": [{"type": "text", "text": "Error: %s: %s" % (type(e).__name__, e)}], "isError": True}
        if mid is None:  # notification (initialized, cancelled, ...)
            return None
        raise _RpcError(-32601, "Method not found: %s" % method)

    def run(self):
        stdin = sys.stdin.buffer
        out = sys.stdout.buffer
        _log("%s %s ready (stdio)" % (self.name, self.version))
        for raw in stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw.decode("utf-8"))
            except Exception:
                self._send(out, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            batch = msg if isinstance(msg, list) else [msg]
            for m in batch:
                mid = m.get("id")
                try:
                    res = self._handle(m)
                    if mid is not None and "method" in m:
                        self._send(out, {"jsonrpc": "2.0", "id": mid, "result": res if res is not None else {}})
                except _RpcError as e:
                    if mid is not None:
                        self._send(out, {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": e.message}})
                except Exception as e:
                    _log(traceback.format_exc())
                    if mid is not None:
                        self._send(out, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}})

    @staticmethod
    def _send(out, obj):
        out.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        out.flush()


class _RpcError(Exception):
    def __init__(self, code, message):
        Exception.__init__(self, message)
        self.code, self.message = code, message
