# -*- coding: utf-8 -*-
"""
Rhino MCP server (stdio). Forwards tool calls to the bridge running inside Rhino 8 or newer.
Run:  python rhino_mcp_server.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mini_mcp import MCPServer  # noqa: E402
from bridge_client import call  # noqa: E402

RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False}

PT = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 3, "description": "[x, y, z]"}
IDS = {"type": "array", "items": {"type": "string"}, "description": "Rhino object ids (GUID strings)"}
TIMEOUT = {"type": "number", "description": "Seconds to wait for Rhino (default 120)", "default": 120}
FILTER_PROPS = {
    "layer": {"type": "string", "description": "Layer full path, e.g. 'Walls::Exterior' (sublayers included)"},
    "types": {"type": "array", "items": {"type": "string"},
              "description": "Object/geometry types, e.g. ['curve','brep','extrusion','mesh','point','annotation','instancereference']"},
    "name": {"type": "string", "description": "Exact object name"},
    "name_contains": {"type": "string"},
    "user_text_key": {"type": "string", "description": "Only objects having this user-text key"},
    "user_text_value": {"type": "string", "description": "...with this value"},
    "selected_only": {"type": "boolean"},
}

INSTRUCTIONS = """Controls a live Rhino session (Rhino 8 or newer) (AEC MCP bridge).
Workflow tips:
- Start with rhino_status / rhino_document_info to learn units and layers. All coordinates are in model units.
- Prefer the structured tools (create/transform/boolean/layers). They return object ids and are undoable as one step.
- rhino_exec_python is the escape hatch: full RhinoCommon (Rhino, rg=Rhino.Geometry, rs=rhinoscriptsyntax, sc, doc). Set `result` to return data.
- After modelling, call rhino_capture_view to SEE the result and check it before reporting back.
- rhino_undo reverts the last MCP step if something went wrong.
- Grasshopper has its own MCP server (gh_* tools)."""

mcp = MCPServer("aec-rhino", "1.0.0", INSTRUCTIONS)


@mcp.tool("rhino_status", "Check the Rhino bridge connection: Rhino version, open document, units, whether Grasshopper is loaded. Call first.",
          {}, annotations=RO)
def rhino_status():
    return call("status", timeout=15)


@mcp.tool("rhino_document_info",
          "Summary of the open Rhino document: units, tolerances, object counts by type and by layer, current layer, blocks, named views, model bounding box.",
          {}, annotations=RO)
def rhino_document_info():
    return call("document_info")


@mcp.tool("rhino_list_objects",
          "List objects (id, type, name, layer, color, bbox) with optional filters and pagination. Use get_objects for full detail.",
          dict(FILTER_PROPS, limit={"type": "integer", "default": 100, "maximum": 1000},
               offset={"type": "integer", "default": 0}), annotations=RO)
def rhino_list_objects(**kw):
    return call("list_objects", kw)


@mcp.tool("rhino_get_objects",
          "Full detail for specific objects: geometry info (length, area, volume, centroid, degree, points), attributes and user text.",
          {"ids": IDS}, ["ids"], annotations=RO)
def rhino_get_objects(ids):
    return call("get_objects", {"ids": ids})


CREATE_ITEM = {
    "type": "object",
    "description": (
        "One object. 'type' plus its fields. Common optional fields on every item: layer (created if missing, "
        "'Parent::Child'), name, color ([r,g,b] or '#hex'), user_text {key: value}.\n"
        "Types & fields:\n"
        " point{point} | line{start,end} | polyline{points,closed} | curve{points,degree=3,interpolate=true}\n"
        " circle{center,radius,plane?} | arc{points[3]} or arc{center,radius,start_angle,end_angle} | ellipse{center,radius_x,radius_y}\n"
        " rectangle{corner,width,height,corner_radius?,plane?} | polygon{center,radius,sides,rotation}\n"
        " box{min,max} or box{corner,size[3],plane?} | sphere{center,radius} | cylinder{base,radius,height,axis?}\n"
        " cone{base,radius,height,axis?} | torus{center,major_radius,minor_radius}\n"
        " plane_surface{corner,width,height,plane?} | planar_surface{curves:[id|curve spec]}\n"
        " extrude{curve: id|curve spec, height | direction[3], cap=true} | loft{curves:[...], loft_type, closed, cap}\n"
        " pipe{curve, radius, cap} | revolve{curve, axis_start, axis_end, start_angle, end_angle}\n"
        " mesh{vertices:[[x,y,z]..], faces:[[i,j,k(,l)]..]} | text{text, point, height}\n"
        "plane = 'xy'|'yz'|'zx' or {origin,normal,xaxis?}. Angles in degrees."),
    "properties": {"type": {"type": "string"}},
    "required": ["type"],
    "additionalProperties": True,
}


@mcp.tool("rhino_create_objects",
          "Create one or many objects in a single undoable step (points, curves, surfaces, solids, extrusions, lofts, pipes, revolves, meshes, text). Returns new ids per item; failures are reported per item.",
          {"items": {"type": "array", "items": CREATE_ITEM, "minItems": 1}}, ["items"], annotations=WRITE)
def rhino_create_objects(items):
    return call("create_objects", {"items": items})


@mcp.tool("rhino_transform_objects",
          "Move / rotate / scale / mirror / matrix-transform objects (optionally as copies), or make linear/polar arrays.",
          {"ids": IDS,
           "op": {"type": "string", "enum": ["move", "rotate", "scale", "mirror", "matrix", "array", "polar_array"]},
           "vector": dict(PT, description="move / array step vector"),
           "angle": {"type": "number", "description": "degrees (rotate; polar_array total, default 360)"},
           "axis": dict(PT, description="rotation axis, default [0,0,1]"),
           "center": dict(PT, description="rotation/scale center, default origin"),
           "factor": {"description": "uniform number or [sx,sy,sz]"},
           "origin": PT, "normal": dict(PT, description="mirror plane normal"),
           "matrix": {"type": "array", "description": "4x4 row-major"},
           "count": {"type": "integer", "description": "array count incl. original"},
           "copy": {"type": "boolean", "default": False}},
          ["ids", "op"], annotations=WRITE)
def rhino_transform_objects(**kw):
    return call("transform_objects", kw)


@mcp.tool("rhino_modify_attributes",
          "Change layer, name, color, user text, visibility, lock or material of objects.",
          {"ids": IDS, "layer": {"type": "string"}, "name": {"type": "string"},
           "color": {"description": "[r,g,b] | '#rrggbb' | color name"},
           "color_by_layer": {"type": "boolean"},
           "user_text": {"type": "object", "description": "{key: value}; value null removes"},
           "remove_user_text": {"type": "array", "items": {"type": "string"}},
           "visible": {"type": "boolean"}, "locked": {"type": "boolean"},
           "material_index": {"type": "integer"}},
          ["ids"], annotations=WRITE)
def rhino_modify_attributes(**kw):
    return call("modify_attributes", kw)


@mcp.tool("rhino_delete_objects", "Delete objects by id (undoable with rhino_undo).", {"ids": IDS}, ["ids"],
          annotations=DESTRUCTIVE)
def rhino_delete_objects(ids):
    return call("delete_objects", {"ids": ids})


@mcp.tool("rhino_boolean",
          "Solid boolean on breps/extrusions: union (a+b), difference (a minus b), intersection, split (split a by b). Inputs deleted by default.",
          {"op": {"type": "string", "enum": ["union", "difference", "intersection", "split"]},
           "a_ids": IDS, "b_ids": IDS, "delete_input": {"type": "boolean", "default": True}},
          ["op", "a_ids"], annotations=DESTRUCTIVE)
def rhino_boolean(**kw):
    return call("boolean", kw)


@mcp.tool("rhino_analyze_objects",
          "Measure objects: length, area, volume, centroids, bbox, with totals. Useful for area schedules and checks.",
          {"ids": IDS}, ["ids"], annotations=RO)
def rhino_analyze_objects(ids):
    return call("analyze_objects", {"ids": ids})


@mcp.tool("rhino_layers",
          "Layers: list (with object counts), create (nested with '::'), update (color/visible/locked/rename), set_current, delete.",
          {"action": {"type": "string", "enum": ["list", "create", "update", "set_current", "delete"], "default": "list"},
           "path": {"type": "string"}, "color": {}, "visible": {"type": "boolean"}, "locked": {"type": "boolean"},
           "rename": {"type": "string"}, "delete_objects": {"type": "boolean"}},
          annotations=WRITE)
def rhino_layers(**kw):
    return call("layers", kw)


@mcp.tool("rhino_select",
          "Select objects by ids and/or a filter (same fields as rhino_list_objects). clear=true unselects first. Pass nothing with clear=true to deselect all. Use action 'get' to read the current selection.",
          {"ids": IDS, "filter": {"type": "object", "properties": FILTER_PROPS},
           "clear": {"type": "boolean", "default": True},
           "get_current": {"type": "boolean", "description": "Only return what the user currently has selected"}},
          annotations=WRITE)
def rhino_select(get_current=False, **kw):
    if get_current:
        return call("get_selection")
    return call("select", kw)


@mcp.tool("rhino_run_command",
          "Run any Rhino command macro, scripted with dashes to avoid dialogs, e.g. \"_-Offset _Distance=2 _Enter\" or "
          "\"_SelLayer Walls _Enter _-Make2D _Enter\". Returns new object ids created by the command.",
          {"command": {"type": "string"}, "echo": {"type": "boolean", "default": True}, "timeout": TIMEOUT},
          ["command"], annotations=DESTRUCTIVE)
def rhino_run_command(command, echo=True, timeout=120):
    return call("run_command", {"command": command, "echo": echo}, timeout=timeout)


VIEW_PROPS = {
    "view": {"type": "string", "description": "Viewport name (Top, Perspective, ...); default active"},
    "display_mode": {"type": "string", "description": "Wireframe, Shaded, Rendered, Ghosted, X-Ray, Technical, Artistic, Pen, Arctic, Raytraced..."},
    "standard_view": {"type": "string", "enum": ["top", "bottom", "left", "right", "front", "back", "perspective",
                                                 "iso_se", "iso_sw", "iso_ne", "iso_nw"]},
    "zoom": {"type": "string", "enum": ["extents", "selected", "objects"]},
    "ids": dict(IDS, description="objects to zoom to (zoom=objects)"),
    "camera": PT, "target": PT, "lens_length": {"type": "number"},
    "save_named_view": {"type": "string"}, "restore_named_view": {"type": "string"},
}


@mcp.tool("rhino_view", "Set up a viewport: display mode, standard/iso view, camera & target, lens, zoom, save/restore named views.",
          VIEW_PROPS, annotations=WRITE)
def rhino_view(**kw):
    return call("view", kw)


@mcp.tool("rhino_capture_view",
          "Take a PNG screenshot of a viewport so you can SEE the model. Accepts the same view setup options as rhino_view. Optionally save to disk.",
          dict(VIEW_PROPS, width={"type": "integer", "default": 1200}, height={"type": "integer", "default": 800},
               show_grid={"type": "boolean", "default": False}, show_axes={"type": "boolean", "default": False},
               transparent={"type": "boolean", "default": False},
               save_path={"type": "string", "description": "Optional .png path on the computer"}),
          annotations=RO)
def rhino_capture_view(**kw):
    return call("capture_view", kw)


@mcp.tool("rhino_file",
          "Document files: save, save_as, open, new (optional template), import (into optional layer), export (whole doc or ids; format from extension: .dwg .dxf .obj .stl .fbx .3dm .ifc* .skp .pdf ...).",
          {"action": {"type": "string", "enum": ["save", "save_as", "open", "new", "import", "export"]},
           "path": {"type": "string", "description": "Absolute Windows path"},
           "ids": IDS, "layer": {"type": "string"}, "template": {"type": "string"},
           "discard_changes": {"type": "boolean", "default": False}, "timeout": TIMEOUT},
          ["action"], annotations=DESTRUCTIVE)
def rhino_file(timeout=300, **kw):
    return call("file", kw, timeout=timeout)


@mcp.tool("rhino_undo", "Undo (or redo) the last N steps. Each MCP tool call is one undo step.",
          {"steps": {"type": "integer", "default": 1}, "redo": {"type": "boolean", "default": False}},
          annotations=DESTRUCTIVE)
def rhino_undo(**kw):
    return call("undo", kw)


@mcp.tool("rhino_exec_python",
          "Run Python 3 code inside Rhino with full RhinoCommon access. Pre-imported: Rhino, rg (Rhino.Geometry), rdo (Rhino.DocObjects), "
          "rs (rhinoscriptsyntax), sc (scriptcontext), System, math, json, doc (active RhinoDoc), Grasshopper helpers as gh. "
          "print() output is returned; assign `result = ...` to return data. Runs as one undo step and reports new object ids.",
          {"code": {"type": "string"}, "timeout": TIMEOUT}, ["code"], annotations=DESTRUCTIVE)
def rhino_exec_python(code, timeout=120):
    return call("exec_python", {"code": code}, timeout=timeout)


if __name__ == "__main__":
    mcp.run()
