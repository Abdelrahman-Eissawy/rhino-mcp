# Rhino MCP

An MCP server that lets Claude drive a live Rhino session: create and edit geometry, manage layers, run commands, take screenshots it can see, and open, save and export files.

Want Claude to build Grasshopper definitions too? Add [grasshopper-mcp](https://github.com/Abdelrahman-Eissawy/grasshopper-mcp). Both use the same bridge inside Rhino.

## What you need

- Windows 10 or 11
- Rhino 8 or newer, tested on Rhino 9 (the bridge runs in Rhino's Python 3 Script Editor, which Rhino 7 does not have)
- [Claude Desktop](https://claude.ai/download)

No pip packages are needed. The server only uses the Python standard library, and it can run on the Python that ships with Rhino.

## Install

**Option 1: one command.** Open PowerShell and paste:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Abdelrahman-Eissawy/rhino-mcp/main/install.ps1 | iex"
```

**Option 2: double-click.** Click **Code > Download ZIP** on this page, unzip it, and double-click `install.bat`.

The installer copies the server to `C:\Users\<you>\mcp-servers\rhino-mcp` and adds it to Claude Desktop's `claude_desktop_config.json`. Your old config is backed up next to it first.

Then two steps:

1. In Rhino, paste the line the installer prints into the command line. It looks like this and starts the bridge:
   ```
   _-ScriptEditor _Run "C:\Users\<you>\mcp-servers\rhino-mcp\rhino_bridge\aec_rhino_bridge.py"
   ```
   The command line shows `[AEC MCP bridge] listening on 127.0.0.1:9876`. To start it with Rhino every time, go to **Tools > Options > General > Run these commands every time Rhino starts** and paste the same line there.
2. Quit Claude Desktop fully (right-click its icon near the clock and choose Quit) and open it again.

## Try it

> Check the Rhino connection, then model a 6 x 4 m pavilion: four 20 cm square columns 3 m high and a 30 cm roof slab with a 50 cm overhang. Put columns and roof on their own layers and show me a perspective screenshot.

## Tools (18)

| Tool | What it does |
|---|---|
| `rhino_status`, `rhino_document_info` | Connection, units, tolerances, counts by type and layer, blocks, named views, model bounding box |
| `rhino_list_objects`, `rhino_get_objects` | Filter by layer, type, name or user text, with pagination. Full geometry detail |
| `rhino_create_objects` | Batch creation of points, lines, polylines, curves, circles, arcs, ellipses, rectangles, polygons, boxes, spheres, cylinders, cones, tori, surfaces, extrusions, lofts, pipes, revolves, meshes and text, each with layer, name, colour and user text |
| `rhino_transform_objects` | Move, rotate, scale, mirror, matrix transforms, linear and polar arrays |
| `rhino_modify_attributes` | Layer, name, colour, user text, visibility, lock, material |
| `rhino_delete_objects`, `rhino_boolean` | Delete, plus solid union, difference, intersection and split |
| `rhino_analyze_objects` | Length, area, volume, centroids and totals |
| `rhino_layers` | List, create nested layers, update, set current, delete |
| `rhino_select` | Select by ids or filter, or read your current selection |
| `rhino_run_command` | Any Rhino command macro. Returns the new object ids |
| `rhino_view`, `rhino_capture_view` | Display modes, standard views, camera, named views, and PNG screenshots Claude can see |
| `rhino_file` | Open, new, save, save as, import, export (dwg, dxf, obj, stl, fbx and more) |
| `rhino_undo` | Undo or redo. Each tool call is one undo step |
| `rhino_exec_python` | Full RhinoCommon and rhinoscriptsyntax access |

## How it works

```
Claude Desktop --stdio--> rhino_mcp_server.py --TCP 127.0.0.1:9876--> aec_rhino_bridge.py (inside Rhino)
```

The bridge runs inside Rhino and executes every command on Rhino's UI thread, so it is safe for the document. It only listens on your own PC (127.0.0.1).

## Troubleshooting

- **"Cannot reach the Rhino bridge"**: Rhino isn't open, or the bridge line hasn't been run yet (step 1).
- **Port in use**: set the environment variable `AEC_MCP_RHINO_PORT` to the same value for Rhino and Claude.
- **Rhino is busy or shows a dialog**: tools time out with a clear message. Close the dialog and try again.
- Running the bridge line again restarts the bridge.

## Uninstall

Remove the `"rhino"` entry from `claude_desktop_config.json` (Claude Desktop: Settings > Developer > Edit Config) and delete `C:\Users\<you>\mcp-servers\rhino-mcp`.

## License

MIT
