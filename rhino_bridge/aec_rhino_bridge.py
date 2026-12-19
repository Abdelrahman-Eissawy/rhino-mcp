#! python3
# -*- coding: utf-8 -*-
"""
AEC MCP Rhino + Grasshopper bridge  (runs INSIDE Rhino 8 or newer, CPython 3)

Starts a small localhost TCP server inside Rhino. The two MCP servers
(rhino_mcp_server.py and grasshopper_mcp_server.py) send JSON commands here;
every command is executed on Rhino's UI thread, so it is safe to touch the
document, views and the Grasshopper canvas.

Start it in Rhino with:
    _-ScriptEditor _Run "C:\\path\\to\\aec_rhino_bridge.py"
Running it again restarts the server. To stop it, run the script with the
environment variable AEC_MCP_BRIDGE_STOP=1 or call stop_bridge() from Python.

Protocol: one JSON object per line ->  {"id": "...", "cmd": "...", "args": {...}}
          reply, one line          <-  {"id": "...", "ok": true, "result": ...}
                                       {"id": "...", "ok": false, "error": "..."}
"""
import base64
import contextlib
import io
import json
import math
import os
import socket
import tempfile
import threading
import time
import traceback

import System
import System.Drawing
import Rhino
import Rhino.Geometry as rg
import Rhino.DocObjects as rdo
import scriptcontext as sc

try:
    import rhinoscriptsyntax as rs
except Exception:  # pragma: no cover
    rs = None

BRIDGE_VERSION = "1.0.1"
HOST = "127.0.0.1"
PORT = int(os.environ.get("AEC_MCP_RHINO_PORT", "9876"))
STICKY_KEY = "aec_rhino_bridge_server"
GH_PLUGIN_ID = "b45a29b1-4343-4035-989e-044e8580d9cf"
DEFAULT_TIMEOUT = 120.0


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------
class BridgeError(Exception):
    """Error with a message meant for the agent (no traceback needed)."""


def log(msg):
    try:
        Rhino.RhinoApp.WriteLine("[AEC MCP bridge] " + str(msg))
    except Exception:
        pass


def rdoc():
    d = Rhino.RhinoDoc.ActiveDoc
    if d is None:
        raise BridgeError("No active Rhino document.")
    return d


def tol():
    return rdoc().ModelAbsoluteTolerance


def netlist(t, items):
    lst = System.Collections.Generic.List[t]()
    for i in items:
        lst.Add(i)
    return lst


def to_guid(s):
    if isinstance(s, System.Guid):
        return s
    try:
        return System.Guid(str(s).strip().strip("{}"))
    except Exception:
        raise BridgeError("'%s' is not a valid object id (GUID)." % s)


def p3(v):
    if v is None:
        return None
    if isinstance(v, rg.Point3d):
        return v
    v = list(v)
    if len(v) == 2:
        v.append(0.0)
    if len(v) != 3:
        raise BridgeError("Expected a point [x, y, z], got %r" % (v,))
    return rg.Point3d(float(v[0]), float(v[1]), float(v[2]))


def v3(v, default=None):
    if v is None:
        return default
    v = list(v)
    if len(v) == 2:
        v.append(0.0)
    return rg.Vector3d(float(v[0]), float(v[1]), float(v[2]))


def pts(seq):
    return [p3(p) for p in seq]


def plane_from(spec, default_origin=None):
    """spec: None | [x,y,z] origin | {"origin":[...], "normal":[...], "xaxis":[...]} | "xy"/"yz"/"zx"."""
    origin = p3(default_origin) if default_origin is not None else rg.Point3d.Origin
    if spec is None:
        return rg.Plane(origin, rg.Vector3d.ZAxis)
    if isinstance(spec, str):
        s = spec.lower()
        if s == "xy":
            return rg.Plane(origin, rg.Vector3d.ZAxis)
        if s == "yz":
            return rg.Plane(origin, rg.Vector3d.YAxis, rg.Vector3d.ZAxis)
        if s in ("zx", "xz"):
            return rg.Plane(origin, rg.Vector3d.XAxis, rg.Vector3d.ZAxis)
        raise BridgeError("Unknown plane '%s' (use xy, yz, zx or an object)." % spec)
    if isinstance(spec, (list, tuple)):
        return rg.Plane(p3(spec), rg.Vector3d.ZAxis)
    o = p3(spec.get("origin")) if spec.get("origin") is not None else origin
    if spec.get("xaxis") is not None and spec.get("yaxis") is not None:
        return rg.Plane(o, v3(spec["xaxis"]), v3(spec["yaxis"]))
    n = v3(spec.get("normal"), rg.Vector3d.ZAxis)
    pl = rg.Plane(o, n)
    if spec.get("xaxis") is not None:
        x = v3(spec["xaxis"])
        y = rg.Vector3d.CrossProduct(n, x)
        pl = rg.Plane(o, x, y)
    return pl


def parse_color(c):
    if c is None:
        return None
    if isinstance(c, (list, tuple)):
        if len(c) == 4:
            return System.Drawing.Color.FromArgb(int(c[3]), int(c[0]), int(c[1]), int(c[2]))
        return System.Drawing.Color.FromArgb(int(c[0]), int(c[1]), int(c[2]))
    s = str(c).strip()
    if s.startswith("#"):
        s = s[1:]
        return System.Drawing.Color.FromArgb(int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    col = System.Drawing.Color.FromName(s)
    if not col.IsKnownColor:
        raise BridgeError("Unknown color '%s'. Use [r,g,b], '#rrggbb' or a .NET color name." % c)
    return col


def color_json(col):
    return [int(col.R), int(col.G), int(col.B)]


def pt_json(p):
    return [round(p.X, 6), round(p.Y, 6), round(p.Z, 6)]


def bbox_json(bb):
    if bb is None or not bb.IsValid:
        return None
    return {"min": pt_json(bb.Min), "max": pt_json(bb.Max),
            "size": [round(bb.Max.X - bb.Min.X, 6), round(bb.Max.Y - bb.Min.Y, 6), round(bb.Max.Z - bb.Min.Z, 6)]}


def jsonable(x, depth=0):
    """Best-effort conversion of Python/.NET values into JSON-friendly data."""
    if depth > 6:
        return str(x)
    if x is None or isinstance(x, (bool, int, float, str)):
        if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
            return None
        return x
    if isinstance(x, dict):
        return {str(k): jsonable(v, depth + 1) for k, v in x.items()}
    if isinstance(x, (list, tuple, set)):
        return [jsonable(i, depth + 1) for i in x]
    if isinstance(x, System.Guid):
        return str(x)
    if isinstance(x, rg.Point3d) or isinstance(x, rg.Vector3d):
        return pt_json(x)
    if isinstance(x, rg.BoundingBox):
        return bbox_json(x)
    if isinstance(x, System.Drawing.Color):
        return color_json(x)
    if isinstance(x, rg.GeometryBase):
        return {"geometry": x.GetType().Name, "bbox": bbox_json(x.GetBoundingBox(True))}
    if isinstance(x, System.String):
        return str(x)
    if isinstance(x, System.Collections.IEnumerable):
        out = []
        for i, item in enumerate(x):
            if i >= 2000:
                out.append("...truncated")
                break
            out.append(jsonable(item, depth + 1))
        return out
    try:
        return x.ToString()
    except Exception:
        return str(x)


# ---------------------------------------------------------------------------
# Layers / attributes
# ---------------------------------------------------------------------------
def ensure_layer(path, color=None):
    d = rdoc()
    idx = d.Layers.FindByFullPath(path, -1)
    if idx >= 0:
        return idx
    parent_id = System.Guid.Empty
    built = []
    for part in path.split("::"):
        built.append(part)
        full = "::".join(built)
        i = d.Layers.FindByFullPath(full, -1)
        if i < 0:
            layer = rdo.Layer()
            layer.Name = part
            if parent_id != System.Guid.Empty:
                layer.ParentLayerId = parent_id
            if color is not None and full == path:
                layer.Color = parse_color(color)
            i = d.Layers.Add(layer)
            if i < 0:
                raise BridgeError("Could not create layer '%s'." % full)
        parent_id = d.Layers[i].Id
        idx = i
    return idx


def find_layer(path):
    d = rdoc()
    idx = d.Layers.FindByFullPath(path, -1)
    if idx < 0:
        # allow short name if unique
        matches = [l for l in d.Layers if not l.IsDeleted and l.Name == path]
        if len(matches) == 1:
            return matches[0].Index
        raise BridgeError("Layer '%s' not found. Use rhino_layers action=list to see layers." % path)
    return idx


def apply_attrs(attrs, spec):
    if not spec:
        return attrs
    if spec.get("layer"):
        attrs.LayerIndex = ensure_layer(spec["layer"])
    if spec.get("name") is not None:
        attrs.Name = str(spec["name"])
    if spec.get("color") is not None:
        attrs.ColorSource = rdo.ObjectColorSource.ColorFromObject
        attrs.ObjectColor = parse_color(spec["color"])
    if spec.get("color_by_layer"):
        attrs.ColorSource = rdo.ObjectColorSource.ColorFromLayer
    for k, v in (spec.get("user_text") or {}).items():
        attrs.SetUserString(str(k), None if v is None else str(v))
    if spec.get("visible") is not None:
        attrs.Visible = bool(spec["visible"])
    if spec.get("locked") is not None:
        attrs.Mode = rdo.ObjectMode.Locked if spec["locked"] else rdo.ObjectMode.Normal
    if spec.get("material_index") is not None:
        attrs.MaterialSource = rdo.ObjectMaterialSource.MaterialFromObject
        attrs.MaterialIndex = int(spec["material_index"])
    return attrs


def new_attrs(spec):
    attrs = rdo.ObjectAttributes()
    if not spec or not spec.get("layer"):
        attrs.LayerIndex = rdoc().Layers.CurrentLayerIndex
    return apply_attrs(attrs, spec)


def find_obj(id_):
    o = rdoc().Objects.FindId(to_guid(id_))
    if o is None:
        raise BridgeError("Object %s not found (deleted, or wrong id)." % id_)
    return o


def user_strings(attrs):
    out = {}
    nvc = attrs.GetUserStrings()
    if nvc is not None:
        for k in nvc.AllKeys:
            out[str(k)] = str(nvc[k])
    return out


def obj_summary(o):
    d = rdoc()
    a = o.Attributes
    layer = d.Layers[a.LayerIndex]
    geo = o.Geometry
    col = a.DrawColor(d)
    return {
        "id": str(o.Id),
        "type": o.ObjectType.ToString(),
        "geometry": geo.GetType().Name if geo is not None else None,
        "name": a.Name or "",
        "layer": layer.FullPath,
        "color": color_json(col),
        "bbox": bbox_json(geo.GetBoundingBox(True)) if geo is not None else None,
        "visible": bool(o.Visible),
        "locked": bool(o.IsLocked),
        "selected": o.IsSelected(False) > 0,
    }


def obj_detail(o):
    info = obj_summary(o)
    info["user_text"] = user_strings(o.Attributes)
    geo = o.Geometry
    try:
        if isinstance(geo, rg.Point):
            info["location"] = pt_json(geo.Location)
        elif isinstance(geo, rg.Curve):
            info.update({"length": geo.GetLength(), "closed": geo.IsClosed, "planar": geo.IsPlanar(),
                         "degree": geo.Degree, "start": pt_json(geo.PointAtStart), "end": pt_json(geo.PointAtEnd)})
            ok, pl = geo.TryGetPolyline()
            if ok and pl.Count <= 500:
                info["polyline_points"] = [pt_json(p) for p in pl]
        elif isinstance(geo, (rg.Brep, rg.Extrusion, rg.Surface)):
            b = geo if isinstance(geo, rg.Brep) else geo.ToBrep()
            info.update({"faces": b.Faces.Count, "edges": b.Edges.Count, "solid": b.IsSolid})
            amp = rg.AreaMassProperties.Compute(b)
            if amp:
                info["area"] = amp.Area
                info["area_centroid"] = pt_json(amp.Centroid)
            if b.IsSolid:
                vmp = rg.VolumeMassProperties.Compute(b)
                if vmp:
                    info["volume"] = vmp.Volume
                    info["volume_centroid"] = pt_json(vmp.Centroid)
        elif isinstance(geo, rg.Mesh):
            info.update({"vertices": geo.Vertices.Count, "faces": geo.Faces.Count, "closed": geo.IsClosed})
        elif isinstance(geo, rg.TextEntity):
            info.update({"text": geo.PlainText, "height": geo.TextHeight, "plane_origin": pt_json(geo.Plane.Origin)})
        elif isinstance(geo, rg.InstanceReferenceGeometry):
            idef = rdoc().InstanceDefinitions.FindId(geo.ParentIdefId)
            info["block"] = idef.Name if idef else None
    except Exception as e:  # detail is best effort
        info["detail_error"] = str(e)
    return info


def objects_since(serial):
    out = []
    for o in rdoc().Objects:
        if o.RuntimeSerialNumber >= serial:
            out.append(str(o.Id))
    return out


@contextlib.contextmanager
def undo_record(label):
    d = rdoc()
    sn = d.BeginUndoRecord("MCP: " + label)
    try:
        yield
    finally:
        if sn:
            d.EndUndoRecord(sn)
        d.Views.Redraw()


# ---------------------------------------------------------------------------
# Rhino commands
# ---------------------------------------------------------------------------
def cmd_ping(a):
    return {"pong": True, "bridge_version": BRIDGE_VERSION}


def cmd_status(a):
    d = Rhino.RhinoDoc.ActiveDoc
    gh_loaded = False
    try:
        import Grasshopper  # noqa
        gh_loaded = Grasshopper.Instances.ActiveCanvas is not None
    except Exception:
        pass
    return {
        "bridge_version": BRIDGE_VERSION,
        "rhino_version": str(Rhino.RhinoApp.Version),
        "document": (d.Path or d.Name or "(untitled)") if d else None,
        "units": d.ModelUnitSystem.ToString() if d else None,
        "object_count": d.Objects.Count if d else 0,
        "grasshopper_editor_loaded": gh_loaded,
        "port": PORT,
    }


def cmd_document_info(a):
    d = rdoc()
    by_type, by_layer = {}, {}
    bb = rg.BoundingBox.Empty
    for o in d.Objects:
        t = o.ObjectType.ToString()
        by_type[t] = by_type.get(t, 0) + 1
        lp = d.Layers[o.Attributes.LayerIndex].FullPath
        by_layer[lp] = by_layer.get(lp, 0) + 1
        if o.Geometry is not None:
            bb.Union(o.Geometry.GetBoundingBox(True))
    return {
        "path": d.Path, "name": d.Name, "modified": d.Modified,
        "units": d.ModelUnitSystem.ToString(),
        "absolute_tolerance": d.ModelAbsoluteTolerance,
        "angle_tolerance_deg": d.ModelAngleToleranceDegrees,
        "object_count": d.Objects.Count,
        "objects_by_type": by_type,
        "objects_by_layer": by_layer,
        "current_layer": d.Layers.CurrentLayer.FullPath,
        "layer_count": len([l for l in d.Layers if not l.IsDeleted]),
        "block_definitions": [i.Name for i in d.InstanceDefinitions if i is not None and not i.IsDeleted],
        "named_views": [d.NamedViews[i].Name for i in range(d.NamedViews.Count)],
        "views": [v.ActiveViewport.Name for v in d.Views],
        "active_view": d.Views.ActiveView.ActiveViewport.Name if d.Views.ActiveView else None,
        "model_bbox": bbox_json(bb),
    }


def _filter_objects(a):
    d = rdoc()
    layer = a.get("layer")
    types = [t.lower() for t in (a.get("types") or ([a["type"]] if a.get("type") else []))]
    name_contains = (a.get("name_contains") or "").lower()
    name_exact = a.get("name")
    selected_only = a.get("selected_only", False)
    ut_key, ut_val = a.get("user_text_key"), a.get("user_text_value")
    include_sublayers = a.get("include_sublayers", True)
    layer_path = None
    if layer:
        layer_path = d.Layers[find_layer(layer)].FullPath
    out = []
    for o in d.Objects:
        if selected_only and o.IsSelected(False) <= 0:
            continue
        if types:
            t = o.ObjectType.ToString().lower()
            g = o.Geometry.GetType().Name.lower() if o.Geometry is not None else ""
            if t not in types and g not in types:
                continue
        if layer_path:
            lp = d.Layers[o.Attributes.LayerIndex].FullPath
            if not (lp == layer_path or (include_sublayers and lp.startswith(layer_path + "::"))):
                continue
        nm = o.Attributes.Name or ""
        if name_exact is not None and nm != name_exact:
            continue
        if name_contains and name_contains not in nm.lower():
            continue
        if ut_key:
            v = o.Attributes.GetUserString(ut_key)
            if v is None or (ut_val is not None and v != str(ut_val)):
                continue
        out.append(o)
    return out


def cmd_list_objects(a):
    objs = _filter_objects(a)
    offset, limit = int(a.get("offset", 0)), int(a.get("limit", 100))
    page = objs[offset:offset + limit]
    return {"total": len(objs), "offset": offset, "count": len(page),
            "has_more": offset + len(page) < len(objs),
            "next_offset": offset + len(page) if offset + len(page) < len(objs) else None,
            "objects": [obj_summary(o) for o in page]}


def cmd_get_objects(a):
    ids = a.get("ids") or []
    out = []
    for i in ids:
        try:
            out.append(obj_detail(find_obj(i)))
        except BridgeError as e:
            out.append({"id": i, "error": str(e)})
    return {"objects": out}


def _curve_from_item(it):
    t = it["type"].lower()
    if t == "line":
        return rg.LineCurve(p3(it["start"]), p3(it["end"]))
    if t == "polyline":
        ps = pts(it["points"])
        if it.get("closed") and ps[0].DistanceTo(ps[-1]) > 1e-9:
            ps.append(ps[0])
        return rg.PolylineCurve(netlist(rg.Point3d, ps))
    if t == "curve":
        ps = netlist(rg.Point3d, pts(it["points"]))
        deg = int(it.get("degree", 3))
        if it.get("interpolate", True):
            c = rg.Curve.CreateInterpolatedCurve(ps, deg)
        else:
            c = rg.NurbsCurve.Create(bool(it.get("closed", False)), deg, ps)
        if c is None:
            raise BridgeError("Could not build curve from points.")
        return c
    if t == "circle":
        pl = plane_from(it.get("plane"), it.get("center"))
        return rg.ArcCurve(rg.Circle(pl, float(it["radius"])))
    if t == "arc":
        if it.get("points"):
            p = pts(it["points"])
            return rg.ArcCurve(rg.Arc(p[0], p[1], p[2]))
        pl = plane_from(it.get("plane"), it.get("center"))
        a0 = math.radians(float(it.get("start_angle", 0)))
        a1 = math.radians(float(it.get("end_angle", 90)))
        return rg.ArcCurve(rg.Arc(rg.Circle(pl, float(it["radius"])), rg.Interval(a0, a1)))
    if t == "ellipse":
        pl = plane_from(it.get("plane"), it.get("center"))
        return rg.Ellipse(pl, float(it["radius_x"]), float(it["radius_y"])).ToNurbsCurve()
    if t == "rectangle":
        pl = plane_from(it.get("plane"), it.get("corner"))
        rect = rg.Rectangle3d(pl, float(it["width"]), float(it["height"]))
        if it.get("corner_radius"):
            c = rect.ToNurbsCurve()
            filleted = rg.Curve.CreateFilletCornersCurve(c, float(it["corner_radius"]), tol(), math.radians(1))
            return filleted or c
        return rect.ToNurbsCurve()
    if t == "polygon":
        pl = plane_from(it.get("plane"), it.get("center"))
        n, r = int(it.get("sides", 6)), float(it["radius"])
        rot = math.radians(float(it.get("rotation", 0)))
        ps = [pl.PointAt(r * math.cos(rot + 2 * math.pi * k / n), r * math.sin(rot + 2 * math.pi * k / n)) for k in range(n)]
        ps.append(ps[0])
        return rg.PolylineCurve(netlist(rg.Point3d, ps))
    return None


def _geom_curve(ref):
    """ref: object id string or inline curve spec dict."""
    if isinstance(ref, dict):
        c = _curve_from_item(ref)
        if c is None:
            raise BridgeError("Inline curve spec has unsupported type '%s'." % ref.get("type"))
        return c
    g = find_obj(ref).Geometry
    if isinstance(g, rg.Curve):
        return g.DuplicateCurve()
    raise BridgeError("Object %s is not a curve." % ref)


def _build_geometry(it):
    t = it["type"].lower()
    c = _curve_from_item(it)
    if c is not None:
        return c
    if t == "point":
        return rg.Point(p3(it["point"]))
    if t == "box":
        if it.get("min") is not None and it.get("max") is not None:
            return rg.Box(rg.BoundingBox(p3(it["min"]), p3(it["max"]))).ToBrep()
        pl = plane_from(it.get("plane"), it.get("corner"))
        sx, sy, sz = [float(s) for s in it["size"]]
        return rg.Box(pl, rg.Interval(0, sx), rg.Interval(0, sy), rg.Interval(0, sz)).ToBrep()
    if t == "sphere":
        return rg.Sphere(p3(it["center"]), float(it["radius"])).ToBrep()
    if t == "cylinder":
        pl = plane_from({"origin": it["base"], "normal": it.get("axis", [0, 0, 1])})
        return rg.Cylinder(rg.Circle(pl, float(it["radius"])), float(it["height"])).ToBrep(True, True)
    if t == "cone":
        base, axis = p3(it["base"]), v3(it.get("axis", [0, 0, 1]))
        axis.Unitize()
        h = float(it["height"])
        apex_plane = rg.Plane(base + axis * h, -axis)
        return rg.Cone(apex_plane, h, float(it["radius"])).ToBrep(True)
    if t == "torus":
        pl = plane_from(it.get("plane"), it.get("center"))
        rev = rg.Torus(pl, float(it["major_radius"]), float(it["minor_radius"])).ToRevSurface()
        return rg.Brep.CreateFromRevSurface(rev, False, False)
    if t == "plane_surface":
        pl = plane_from(it.get("plane"), it.get("corner"))
        return rg.PlaneSurface(pl, rg.Interval(0, float(it["width"])), rg.Interval(0, float(it["height"])))
    if t == "planar_surface":
        crvs = [_geom_curve(r) for r in it["curves"]]
        res = rg.Brep.CreatePlanarBreps(netlist(rg.Curve, crvs), tol())
        if not res:
            raise BridgeError("Curves are not closed+planar; cannot make planar surface.")
        return list(res)
    if t == "extrude":
        crv = _geom_curve(it["curve"])
        direction = v3(it.get("direction")) if it.get("direction") is not None else rg.Vector3d(0, 0, float(it.get("height", 1)))
        srf = rg.Surface.CreateExtrusion(crv, direction)
        if srf is None:
            raise BridgeError("Extrusion failed.")
        b = srf.ToBrep()
        if it.get("cap", True) and crv.IsClosed:
            capped = b.CapPlanarHoles(tol())
            if capped is not None:
                b = capped
        return b
    if t == "loft":
        crvs = [_geom_curve(r) for r in it["curves"]]
        lt = getattr(rg.LoftType, it.get("loft_type", "Normal").capitalize(), rg.LoftType.Normal)
        res = rg.Brep.CreateFromLoft(netlist(rg.Curve, crvs), rg.Point3d.Unset, rg.Point3d.Unset, lt, bool(it.get("closed", False)))
        if not res:
            raise BridgeError("Loft failed (check curve direction/seams).")
        out = list(res)
        if it.get("cap"):
            out = [b.CapPlanarHoles(tol()) or b for b in out]
        return out
    if t == "pipe":
        crv = _geom_curve(it["curve"])
        cap = rg.PipeCapMode.Flat if it.get("cap", True) else getattr(rg.PipeCapMode, "None")
        res = rg.Brep.CreatePipe(crv, float(it["radius"]), False, cap, True, tol(), math.radians(1))
        if not res:
            raise BridgeError("Pipe failed.")
        return list(res)
    if t == "revolve":
        crv = _geom_curve(it["curve"])
        axis = rg.Line(p3(it.get("axis_start", [0, 0, 0])), p3(it.get("axis_end", [0, 0, 1])))
        a0, a1 = math.radians(float(it.get("start_angle", 0))), math.radians(float(it.get("end_angle", 360)))
        rs_ = rg.RevSurface.Create(crv, axis, a0, a1)
        return rg.Brep.CreateFromRevSurface(rs_, False, False)
    if t == "mesh":
        m = rg.Mesh()
        for v in it["vertices"]:
            m.Vertices.Add(float(v[0]), float(v[1]), float(v[2]) if len(v) > 2 else 0.0)
        for f in it["faces"]:
            if len(f) == 3:
                m.Faces.AddFace(int(f[0]), int(f[1]), int(f[2]))
            else:
                m.Faces.AddFace(int(f[0]), int(f[1]), int(f[2]), int(f[3]))
        m.Normals.ComputeNormals()
        m.Compact()
        return m
    if t == "text":
        pl = plane_from(it.get("plane"), it.get("point"))
        te = rg.TextEntity.Create(str(it["text"]), pl, rdoc().DimStyles.Current, False, 0, 0)
        te.TextHeight = float(it.get("height", 1.0))
        return te
    raise BridgeError("Unknown object type '%s'." % it["type"])


def cmd_create_objects(a):
    d = rdoc()
    results = []
    with undo_record("create objects"):
        for idx, it in enumerate(a.get("items") or []):
            try:
                geo = _build_geometry(it)
                geos = geo if isinstance(geo, list) else [geo]
                ids = []
                for g in geos:
                    attrs = new_attrs(it)
                    if isinstance(g, rg.TextEntity):
                        gid = d.Objects.AddText(g, attrs)
                    else:
                        gid = d.Objects.Add(g, attrs)
                    if gid == System.Guid.Empty:
                        raise BridgeError("Rhino rejected the geometry (invalid?).")
                    ids.append(str(gid))
                results.append({"index": idx, "type": it.get("type"), "ids": ids})
            except Exception as e:
                results.append({"index": idx, "type": it.get("type"), "error": str(e)})
    return {"created": results, "ok_count": sum(1 for r in results if "ids" in r)}


def _xform(a):
    op = a["op"].lower()
    if op == "move":
        return rg.Transform.Translation(v3(a["vector"]))
    if op == "rotate":
        center = p3(a.get("center", [0, 0, 0]))
        return rg.Transform.Rotation(math.radians(float(a["angle"])), v3(a.get("axis", [0, 0, 1])), center)
    if op == "scale":
        center = p3(a.get("center", [0, 0, 0]))
        f = a["factor"]
        if isinstance(f, (list, tuple)):
            return rg.Transform.Scale(rg.Plane(center, rg.Vector3d.ZAxis), float(f[0]), float(f[1]), float(f[2]))
        return rg.Transform.Scale(center, float(f))
    if op == "mirror":
        return rg.Transform.Mirror(p3(a.get("origin", [0, 0, 0])), v3(a.get("normal", [1, 0, 0])))
    if op == "matrix":
        m = a["matrix"]
        x = rg.Transform(1.0)
        for r in range(4):
            for c in range(4):
                x[r, c] = float(m[r][c])
        return x
    raise BridgeError("Unknown transform op '%s'." % op)


def cmd_transform_objects(a):
    d = rdoc()
    ids = a.get("ids") or []
    op = a["op"].lower()
    out = []
    with undo_record("transform " + op):
        if op == "array":
            count, vec = int(a["count"]), v3(a["vector"])
            for i in ids:
                for k in range(1, count):
                    nid = d.Objects.Transform(to_guid(i), rg.Transform.Translation(vec * k), False)
                    out.append(str(nid))
            return {"new_ids": out}
        if op == "polar_array":
            count = int(a["count"])
            center = p3(a.get("center", [0, 0, 0]))
            total = math.radians(float(a.get("angle", 360)))
            step = total / count if abs(total - 2 * math.pi) < 1e-6 else total / max(count - 1, 1)
            for i in ids:
                for k in range(1, count):
                    x = rg.Transform.Rotation(step * k, v3(a.get("axis", [0, 0, 1])), center)
                    out.append(str(d.Objects.Transform(to_guid(i), x, False)))
            return {"new_ids": out}
        x = _xform(a)
        copy = bool(a.get("copy", False))
        for i in ids:
            nid = d.Objects.Transform(to_guid(i), x, not copy)
            out.append({"source": i, "id": str(nid), "ok": nid != System.Guid.Empty})
    return {"results": out}


def cmd_modify_attributes(a):
    d = rdoc()
    out = []
    with undo_record("modify attributes"):
        for i in a.get("ids") or []:
            try:
                o = find_obj(i)
                attrs = apply_attrs(o.Attributes.Duplicate(), a)
                for k in a.get("remove_user_text") or []:
                    attrs.DeleteUserString(k)
                ok = d.Objects.ModifyAttributes(o, attrs, True)
                out.append({"id": i, "ok": bool(ok)})
            except Exception as e:
                out.append({"id": i, "error": str(e)})
    return {"results": out}


def cmd_delete_objects(a):
    d = rdoc()
    n = 0
    with undo_record("delete"):
        for i in a.get("ids") or []:
            if d.Objects.Delete(to_guid(i), True):
                n += 1
    return {"deleted": n}


def _brep_of(id_):
    g = find_obj(id_).Geometry
    if isinstance(g, rg.Brep):
        return g.DuplicateBrep()
    if isinstance(g, (rg.Extrusion, rg.Surface)):
        return g.ToBrep()
    b = rg.Brep.TryConvertBrep(g)
    if b is None:
        raise BridgeError("Object %s cannot be converted to a Brep." % id_)
    return b


def cmd_boolean(a):
    d = rdoc()
    op = a["op"].lower()
    A = [_brep_of(i) for i in a.get("a_ids") or []]
    B = [_brep_of(i) for i in a.get("b_ids") or []]
    t = tol()
    if op == "union":
        res = rg.Brep.CreateBooleanUnion(netlist(rg.Brep, A + B), t)
    elif op == "difference":
        res = rg.Brep.CreateBooleanDifference(netlist(rg.Brep, A), netlist(rg.Brep, B), t)
    elif op == "intersection":
        res = rg.Brep.CreateBooleanIntersection(netlist(rg.Brep, A), netlist(rg.Brep, B), t)
    elif op == "split":
        res = []
        for b in A:
            parts = b.Split(netlist(rg.Brep, B), t)
            res.extend(list(parts) if parts else [])
    else:
        raise BridgeError("op must be union, difference, intersection or split.")
    if not res:
        raise BridgeError("Boolean %s failed. Check that inputs are closed solids that actually intersect, "
                          "and that model tolerance is appropriate." % op)
    first = find_obj((a.get("a_ids") or a.get("b_ids"))[0])
    new_ids = []
    with undo_record("boolean " + op):
        for b in res:
            new_ids.append(str(d.Objects.AddBrep(b, first.Attributes.Duplicate())))
        if a.get("delete_input", True):
            for i in (a.get("a_ids") or []) + (a.get("b_ids") or []):
                d.Objects.Delete(to_guid(i), True)
    return {"new_ids": new_ids}


def cmd_analyze_objects(a):
    out = []
    tot_area = tot_vol = tot_len = 0.0
    for i in a.get("ids") or []:
        try:
            info = obj_detail(find_obj(i))
            tot_area += info.get("area") or 0.0
            tot_vol += info.get("volume") or 0.0
            tot_len += info.get("length") or 0.0
            out.append(info)
        except Exception as e:
            out.append({"id": i, "error": str(e)})
    return {"objects": out, "totals": {"area": tot_area, "volume": tot_vol, "length": tot_len},
            "units": rdoc().ModelUnitSystem.ToString()}


def cmd_layers(a):
    d = rdoc()
    act = a.get("action", "list").lower()
    if act == "list":
        out = []
        for l in d.Layers:
            if l.IsDeleted:
                continue
            objs = d.Objects.FindByLayer(l)
            out.append({"path": l.FullPath, "color": color_json(l.Color), "visible": l.IsVisible,
                        "locked": l.IsLocked, "objects": len(objs) if objs else 0,
                        "current": l.Index == d.Layers.CurrentLayerIndex})
        return {"layers": out}
    path = a.get("path")
    if not path:
        raise BridgeError("'path' is required for action=%s." % act)
    with undo_record("layer " + act):
        if act == "create":
            idx = ensure_layer(path, a.get("color"))
            return {"path": d.Layers[idx].FullPath, "index": idx}
        idx = find_layer(path)
        layer = d.Layers[idx]
        if act == "update":
            if a.get("color") is not None:
                layer.Color = parse_color(a["color"])
            if a.get("visible") is not None:
                layer.IsVisible = bool(a["visible"])
            if a.get("locked") is not None:
                layer.IsLocked = bool(a["locked"])
            if a.get("rename"):
                layer.Name = a["rename"]
            layer.CommitChanges()
            return {"path": d.Layers[idx].FullPath}
        if act == "set_current":
            d.Layers.SetCurrentLayerIndex(idx, True)
            return {"current": layer.FullPath}
        if act == "delete":
            if a.get("delete_objects"):
                for o in d.Objects.FindByLayer(layer) or []:
                    d.Objects.Delete(o, True)
            ok = d.Layers.Delete(idx, True)
            if not ok:
                raise BridgeError("Could not delete layer (it may be current or still contain objects; pass delete_objects=true).")
            return {"deleted": path}
    raise BridgeError("Unknown layers action '%s'." % act)


def cmd_select(a):
    d = rdoc()
    if a.get("clear", True):
        d.Objects.UnselectAll()
    ids = list(a.get("ids") or [])
    if a.get("filter"):
        ids += [str(o.Id) for o in _filter_objects(a["filter"])]
    n = 0
    for i in ids:
        if d.Objects.Select(to_guid(i)):
            n += 1
    d.Views.Redraw()
    sel = d.Objects.GetSelectedObjects(False, False)
    return {"selected_now": [str(o.Id) for o in sel] if sel else [], "newly_selected": n}


def cmd_get_selection(a):
    sel = rdoc().Objects.GetSelectedObjects(False, False)
    return {"objects": [obj_summary(o) for o in sel] if sel else []}


def cmd_run_command(a):
    macro = a["command"]
    serial = rdo.RhinoObject.NextRuntimeSerialNumber
    ok = Rhino.RhinoApp.RunScript(macro, bool(a.get("echo", True)))
    new = objects_since(serial)
    return {"success": bool(ok), "new_object_ids": new[:500], "new_object_count": len(new)}


_STD_DIRS = {
    "iso_se": (1, -1, 1), "iso_sw": (-1, -1, 1), "iso_ne": (1, 1, 1), "iso_nw": (-1, 1, 1),
}


def _get_view(name):
    d = rdoc()
    if name:
        v = d.Views.Find(name, False)
        if v is None:
            raise BridgeError("View '%s' not found. Views: %s" % (name, [x.ActiveViewport.Name for x in d.Views]))
        return v
    return d.Views.ActiveView


def cmd_view(a):
    d = rdoc()
    view = _get_view(a.get("view"))
    d.Views.ActiveView = view
    vp = view.ActiveViewport
    if a.get("display_mode"):
        mode = Rhino.Display.DisplayModeDescription.FindByName(a["display_mode"])
        if mode is None:
            names = [m.EnglishName for m in Rhino.Display.DisplayModeDescription.GetDisplayModes()]
            raise BridgeError("Display mode '%s' not found. Available: %s" % (a["display_mode"], names))
        vp.DisplayMode = mode
    sv = (a.get("standard_view") or "").lower()
    if sv in ("top", "bottom", "left", "right", "front", "back"):
        Rhino.RhinoApp.RunScript("_-SetView _World _%s" % sv.capitalize(), False)
    elif sv == "perspective":
        vp.ChangeToPerspectiveProjection(True, 50.0)
    elif sv in _STD_DIRS:
        dx, dy, dz = _STD_DIRS[sv]
        vp.ChangeToParallelProjection(True)
        target = vp.CameraTarget
        vp.SetCameraLocations(target, target + rg.Vector3d(dx, dy, dz) * 100.0)
        vp.CameraUp = rg.Vector3d.ZAxis
    if a.get("camera") and a.get("target"):
        vp.SetCameraLocations(p3(a["target"]), p3(a["camera"]))
    if a.get("lens_length"):
        vp.Camera35mmLensLength = float(a["lens_length"])
    z = (a.get("zoom") or "").lower()
    if z == "extents":
        vp.ZoomExtents()
    elif z == "selected":
        Rhino.RhinoApp.RunScript("_Zoom _Selected", False)
    elif z == "objects" and a.get("ids"):
        bb = rg.BoundingBox.Empty
        for i in a["ids"]:
            bb.Union(find_obj(i).Geometry.GetBoundingBox(True))
        vp.ZoomBoundingBox(bb)
    if a.get("save_named_view"):
        d.NamedViews.Add(a["save_named_view"], vp.Id)
    if a.get("restore_named_view"):
        idx = d.NamedViews.FindByName(a["restore_named_view"])
        if idx < 0:
            raise BridgeError("Named view '%s' not found." % a["restore_named_view"])
        d.NamedViews.Restore(idx, vp, True)
    view.Redraw()
    return {"view": vp.Name, "display_mode": vp.DisplayMode.EnglishName,
            "camera": pt_json(vp.CameraLocation), "target": pt_json(vp.CameraTarget),
            "parallel": vp.IsParallelProjection}


def _bitmap_to_b64(bmp):
    path = os.path.join(tempfile.gettempdir(), "aec_mcp_cap_%d.png" % int(time.time() * 1000))
    bmp.Save(path, System.Drawing.Imaging.ImageFormat.Png)
    with open(path, "rb") as f:
        data = f.read()
    try:
        os.remove(path)
    except Exception:
        pass
    return base64.b64encode(data).decode("ascii")


def cmd_capture_view(a):
    d = rdoc()
    if any(a.get(k) for k in ("display_mode", "standard_view", "zoom", "restore_named_view", "camera")):
        cmd_view(a)
    view = _get_view(a.get("view"))
    w, h = int(a.get("width", 1200)), int(a.get("height", 800))
    bmp = None
    try:
        cap = Rhino.Display.ViewCapture()
        cap.Width, cap.Height = w, h
        cap.ScaleScreenItems = False
        cap.DrawAxes = bool(a.get("show_axes", False))
        cap.DrawGrid = bool(a.get("show_grid", False))
        cap.DrawGridAxes = bool(a.get("show_grid", False))
        cap.TransparentBackground = bool(a.get("transparent", False))
        bmp = cap.CaptureToBitmap(view)
    except Exception:
        bmp = None
    if bmp is None:
        bmp = view.CaptureToBitmap(System.Drawing.Size(w, h))
    if bmp is None:
        raise BridgeError("View capture failed.")
    out = {"_image_png_base64": _bitmap_to_b64(bmp), "view": view.ActiveViewport.Name, "width": w, "height": h}
    if a.get("save_path"):
        bmp.Save(a["save_path"], System.Drawing.Imaging.ImageFormat.Png)
        out["saved_to"] = a["save_path"]
    return out


def cmd_file(a):
    d = rdoc()
    act = a["action"].lower()
    path = a.get("path")
    if act == "save":
        if not d.Path and not path:
            raise BridgeError("Document has never been saved; pass 'path' (use action=save_as).")
        ok = d.SaveAs(path) if path else d.Save()
        return {"saved": bool(ok), "path": path or d.Path}
    if act == "save_as":
        return {"saved": bool(d.SaveAs(path)), "path": path}
    if act == "open":
        if d.Modified and not a.get("discard_changes", False):
            raise BridgeError("Current document has unsaved changes. Save first or pass discard_changes=true.")
        d.Modified = False
        ok = Rhino.RhinoApp.RunScript('_-Open "%s" _Enter' % path, False)
        return {"opened": bool(ok), "path": path}
    if act == "new":
        if d.Modified and not a.get("discard_changes", False):
            raise BridgeError("Current document has unsaved changes. Save first or pass discard_changes=true.")
        d.Modified = False
        tmpl = a.get("template")
        ok = Rhino.RhinoApp.RunScript('_-New "%s" _Enter' % tmpl if tmpl else "_-New _None _Enter", False)
        return {"created": bool(ok)}
    if act == "import":
        serial = rdo.RhinoObject.NextRuntimeSerialNumber
        ok = d.Import(path)
        new = objects_since(serial)
        if a.get("layer") and new:
            li = ensure_layer(a["layer"])
            for i in new:
                o = d.Objects.FindId(System.Guid(i))
                at = o.Attributes.Duplicate()
                at.LayerIndex = li
                d.Objects.ModifyAttributes(o, at, True)
        return {"imported": bool(ok), "new_object_ids": new[:500], "new_object_count": len(new)}
    if act == "export":
        ids = a.get("ids")
        if ids:
            d.Objects.UnselectAll()
            for i in ids:
                d.Objects.Select(to_guid(i))
            ok = d.ExportSelected(path)
            d.Objects.UnselectAll()
        else:
            ok = d.Export(path)
        return {"exported": bool(ok), "path": path}
    raise BridgeError("Unknown file action '%s'." % act)


def cmd_undo(a):
    d = rdoc()
    n, done = int(a.get("steps", 1)), 0
    for _ in range(n):
        ok = d.Redo() if a.get("redo") else d.Undo()
        if not ok:
            break
        done += 1
    d.Views.Redraw()
    return {"steps_done": done, "redo": bool(a.get("redo"))}


def _exec_python(code, extra_ns, label):
    d = Rhino.RhinoDoc.ActiveDoc
    sc.doc = d
    ns = {"Rhino": Rhino, "rg": rg, "rdo": rdo, "sc": sc, "rs": rs, "System": System,
          "doc": d, "math": math, "json": json, "result": None, "__name__": "__aec_mcp__"}
    ns.update(extra_ns or {})
    buf = io.StringIO()
    serial = rdo.RhinoObject.NextRuntimeSerialNumber
    err = None
    with undo_record(label):
        with contextlib.redirect_stdout(buf):
            try:
                exec(compile(code, "<mcp>", "exec"), ns)
            except Exception:
                err = traceback.format_exc()
    new = objects_since(serial) if d else []
    out = {"stdout": buf.getvalue()[-20000:], "result": jsonable(ns.get("result")),
           "new_object_ids": new[:500], "new_object_count": len(new)}
    if err:
        out["error"] = err[-8000:]
    return out


def cmd_exec_python(a):
    return _exec_python(a["code"], {"gh": _gh_helpers_ns()}, "python")


# ---------------------------------------------------------------------------
# Grasshopper
# ---------------------------------------------------------------------------
def _gh():
    try:
        import Grasshopper
        return Grasshopper
    except Exception:
        Rhino.PlugIns.PlugIn.LoadPlugIn(System.Guid(GH_PLUGIN_ID))
        import Grasshopper
        return Grasshopper


def gh_canvas(show=True):
    Grasshopper = _gh()
    canvas = Grasshopper.Instances.ActiveCanvas
    if canvas is None:
        try:
            ghp = Rhino.RhinoApp.GetPlugInObject("Grasshopper")
            ghp.LoadEditor()
            if show:
                ghp.ShowEditor()
        except Exception:
            Rhino.RhinoApp.RunScript("_Grasshopper", False)
        canvas = Grasshopper.Instances.ActiveCanvas
    elif show:
        try:
            ed = Grasshopper.Instances.DocumentEditor
            if ed is not None and not ed.Visible:
                ed.Show()
        except Exception:
            pass
    if canvas is None:
        raise BridgeError("Could not open the Grasshopper editor. Type 'Grasshopper' in Rhino once, then retry.")
    return canvas


def gh_doc(create=True):
    Grasshopper = _gh()
    canvas = gh_canvas()
    doc = canvas.Document
    if doc is None and create:
        doc = Grasshopper.Kernel.GH_Document()
        Grasshopper.Instances.DocumentServer.AddDocument(doc)
        canvas.Document = doc
    if doc is None:
        raise BridgeError("No Grasshopper document open. Use gh_document action=new or open.")
    return doc


def _gh_kernel():
    return _gh().Kernel


def gh_is_component(obj):
    return isinstance(obj, _gh_kernel().IGH_Component)


def gh_is_param(obj):
    return isinstance(obj, _gh_kernel().IGH_Param)


def gh_owner(param):
    try:
        return param.Attributes.GetTopLevel.DocObject
    except Exception:
        return None


def _special_value(obj):
    Special = _gh().Kernel.Special
    if isinstance(obj, Special.GH_NumberSlider):
        s = obj.Slider
        return {"slider": {"value": float(str(s.Value)), "min": float(str(s.Minimum)), "max": float(str(s.Maximum)),
                           "decimals": int(s.DecimalPlaces), "type": s.Type.ToString()}}
    if isinstance(obj, Special.GH_Panel):
        return {"panel_text": obj.UserText}
    if isinstance(obj, Special.GH_BooleanToggle):
        return {"toggle": bool(obj.Value)}
    if isinstance(obj, Special.GH_ValueList):
        return {"value_list": {"items": [i.Name for i in obj.ListItems],
                               "selected": [i.Name for i in obj.SelectedItems]}}
    return {}


def _messages(obj):
    out = {}
    try:
        K = _gh_kernel()
        lvl = obj.RuntimeMessageLevel
        out["state"] = lvl.ToString()
        for name, L in (("errors", K.GH_RuntimeMessageLevel.Error), ("warnings", K.GH_RuntimeMessageLevel.Warning),
                        ("remarks", K.GH_RuntimeMessageLevel.Remark)):
            msgs = list(obj.RuntimeMessages(L))
            if msgs:
                out[name] = [str(m) for m in msgs]
    except Exception:
        pass
    return out


def _param_info(p, with_sources=True):
    info = {"name": p.Name, "nickname": p.NickName, "type": p.TypeName, "access": p.Access.ToString(),
            "data_count": p.VolatileDataCount, "optional": bool(p.Optional)}
    if with_sources:
        srcs = []
        for s in p.Sources:
            ow = gh_owner(s)
            srcs.append({"object_id": str(ow.InstanceGuid) if ow else None,
                         "object": ow.NickName if ow else None, "param": s.NickName})
        if srcs:
            info["sources"] = srcs
    return info


def gh_obj_info(obj, detail=False):
    info = {"id": str(obj.InstanceGuid), "name": obj.Name, "nickname": obj.NickName,
            "category": obj.Category, "subcategory": obj.SubCategory,
            "kind": "component" if gh_is_component(obj) else ("param" if gh_is_param(obj) else obj.GetType().Name)}
    try:
        pv = obj.Attributes.Pivot
        info["position"] = [round(pv.X, 1), round(pv.Y, 1)]
    except Exception:
        pass
    try:
        info["component_guid"] = str(obj.ComponentGuid)
    except Exception:
        pass
    info.update(_special_value(obj))
    if hasattr(obj, "RuntimeMessageLevel"):
        info.update(_messages(obj))
    if gh_is_component(obj):
        info["inputs"] = [_param_info(p, True) if detail else p.NickName for p in obj.Params.Input]
        info["outputs"] = [_param_info(p, False) if detail else p.NickName for p in obj.Params.Output]
        if detail:
            info["enabled"] = not obj.Locked
            info["preview"] = not obj.Hidden if hasattr(obj, "Hidden") else None
    elif gh_is_param(obj) and detail:
        info["param"] = _param_info(obj, True)
    return info


def gh_find(ref, doc=None, keys=None):
    """ref: instance GUID | batch key | unique nickname/name on canvas."""
    doc = doc or gh_doc()
    if keys and ref in keys:
        return keys[ref]
    try:
        g = System.Guid(str(ref))
        o = doc.FindObject(g, True)
        if o is not None:
            return o
    except Exception:
        pass
    matches = [o for o in doc.Objects if o.NickName == ref]
    if not matches:
        matches = [o for o in doc.Objects if o.Name == ref]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise BridgeError("'%s' matches %d objects; use the instance id instead: %s" %
                          (ref, len(matches), [str(m.InstanceGuid) for m in matches[:10]]))
    raise BridgeError("Grasshopper object '%s' not found on canvas." % ref)


def gh_param(obj, sel, side):
    """Pick an input/output param of obj. sel: None | index | name | nickname."""
    if gh_is_param(obj) and not gh_is_component(obj):
        return obj
    plist = list(obj.Params.Input if side == "in" else obj.Params.Output)
    if not plist:
        raise BridgeError("%s has no %s parameters." % (obj.NickName, "input" if side == "in" else "output"))
    if sel is None or sel == "":
        return plist[0]
    if isinstance(sel, int) or (isinstance(sel, str) and sel.isdigit()):
        i = int(sel)
        if i < 0 or i >= len(plist):
            raise BridgeError("%s index %d out of range (0..%d)." % (side, i, len(plist) - 1))
        return plist[i]
    for p in plist:
        if p.NickName == sel or p.Name == sel:
            return p
    for p in plist:
        if p.NickName.lower() == str(sel).lower() or p.Name.lower() == str(sel).lower():
            return p
    raise BridgeError("%s '%s' not found on %s. Available: %s" % (
        "Input" if side == "in" else "Output", sel, obj.NickName, [f"{p.NickName} ({p.Name})" for p in plist]))


def _split_ref(r):
    """'ref.param' | {'ref':..,'param':..} | 'ref' -> (ref, param)"""
    if isinstance(r, dict):
        return r.get("ref") or r.get("id") or r.get("key"), r.get("param")
    r = str(r)
    if "." in r:
        head, tail = r.rsplit(".", 1)
        return head, tail
    return r, None


def gh_search(query, limit=20, category=None):
    Grasshopper = _gh()
    q = query.lower().strip()
    scored = []
    for px in Grasshopper.Instances.ComponentServer.ObjectProxies:
        try:
            if px.Obsolete:
                continue
            dsc = px.Desc
            name, nick = dsc.Name or "", dsc.NickName or ""
            cat, sub = dsc.Category or "", dsc.SubCategory or ""
            if category and category.lower() not in (cat.lower(), sub.lower()):
                continue
            hay = (name + " " + nick + " " + (dsc.Description or "")).lower()
            if name.lower() == q:
                score = 0
            elif nick.lower() == q:
                score = 1
            elif name.lower().startswith(q):
                score = 2
            elif q in name.lower():
                score = 3
            elif q in hay:
                score = 4
            else:
                continue
            scored.append((score, name, px))
        except Exception:
            continue
    scored.sort(key=lambda s: (s[0], len(s[1])))
    return [s[2] for s in scored[:limit]]


def _proxy_json(px):
    d = px.Desc
    return {"name": d.Name, "nickname": d.NickName, "category": d.Category, "subcategory": d.SubCategory,
            "guid": str(px.Guid), "description": (d.Description or "")[:200], "kind": px.Kind.ToString()}


def gh_create(spec):
    Grasshopper = _gh()
    server = Grasshopper.Instances.ComponentServer
    px = None
    if spec.get("guid"):
        px = server.EmitObjectProxy(System.Guid(spec["guid"]))
        if px is None:
            raise BridgeError("No Grasshopper component with guid %s is installed." % spec["guid"])
    else:
        name = spec.get("name") or spec.get("component")
        if not name:
            raise BridgeError("Component spec needs 'name' or 'guid'.")
        found = gh_search(name, 30, spec.get("category"))
        n = name.lower()
        both = [p for p in found if p.Desc.Name.lower() == n and p.Desc.NickName.lower() == n]
        exact = [p for p in found if p.Desc.Name.lower() == n or p.Desc.NickName.lower() == n]
        px = (both or exact or found or [None])[0]
        if px is None:
            raise BridgeError("No component named '%s'. Use gh_search_library to find the exact name/plugin." % name)
        alts = [p for p in exact if p is not px]
        if alts:
            spec["_alternatives"] = ["%s [%s/%s] guid=%s" % (p.Desc.NickName, p.Desc.Category, p.Desc.SubCategory, p.Guid)
                                     for p in alts[:5]]
            spec["_picked"] = "%s [%s/%s]" % (px.Desc.NickName, px.Desc.Category, px.Desc.SubCategory)
    obj = px.CreateInstance()
    if obj is None:
        raise BridgeError("Could not instantiate '%s'." % px.Desc.Name)
    return obj


def _set_value(obj, v):
    Special = _gh().Kernel.Special
    K = _gh_kernel()
    if isinstance(obj, Special.GH_NumberSlider):
        s = obj.Slider
        if isinstance(v, dict):
            if v.get("decimals") is not None:
                s.DecimalPlaces = int(v["decimals"])
                s.Type = (Grasshopper_GUI().Base.GH_SliderAccuracy.Integer if int(v["decimals"]) == 0
                          else Grasshopper_GUI().Base.GH_SliderAccuracy.Float)
            if v.get("min") is not None:
                s.Minimum = System.Decimal(float(v["min"]))
            if v.get("max") is not None:
                s.Maximum = System.Decimal(float(v["max"]))
            val = v.get("value")
        else:
            val = v
        if val is not None:
            fv = float(val)
            if fv < float(str(s.Minimum)):
                s.Minimum = System.Decimal(fv)
            if fv > float(str(s.Maximum)):
                s.Maximum = System.Decimal(fv)
            obj.SetSliderValue(System.Decimal(fv))
    elif isinstance(obj, Special.GH_Panel):
        obj.UserText = v if isinstance(v, str) else "\n".join(str(x) for x in v) if isinstance(v, list) else str(v)
    elif isinstance(obj, Special.GH_BooleanToggle):
        obj.Value = bool(v)
    elif isinstance(obj, Special.GH_ValueList):
        names = [i.Name for i in obj.ListItems]
        target = str(v)
        if target not in names:
            raise BridgeError("Value list has no item '%s'. Items: %s" % (target, names))
        obj.SelectItem(names.index(target))
    elif gh_is_param(obj):
        _set_persistent(obj, v)
    else:
        raise BridgeError("Cannot set a value directly on component '%s'; set an input with 'ref.input'." % obj.NickName)
    obj.ExpireSolution(False)


def Grasshopper_GUI():
    return _gh().GUI


def _set_persistent(param, v):
    vals = v if isinstance(v, list) else [v]
    conv = []
    for x in vals:
        if isinstance(x, (list, tuple)) and len(x) in (2, 3) and all(isinstance(c, (int, float)) for c in x):
            conv.append(p3(x))
        else:
            conv.append(x)
    try:
        param.PersistentData.Clear()
        param.SetPersistentData(System.Array[System.Object](conv))
    except Exception as e:
        raise BridgeError("Could not set persistent data on '%s' (%s): %s. "
                          "Tip: feed it from a slider/panel instead." % (param.NickName, param.TypeName, e))


def cmd_gh_status(a):
    Grasshopper = _gh()
    canvas = Grasshopper.Instances.ActiveCanvas
    doc = canvas.Document if canvas is not None else None
    docs = []
    try:
        for i in range(Grasshopper.Instances.DocumentServer.DocumentCount):
            dd = Grasshopper.Instances.DocumentServer[i]
            docs.append({"name": dd.DisplayName, "path": dd.FilePath, "objects": dd.ObjectCount})
    except Exception:
        pass
    out = {"editor_loaded": canvas is not None, "open_documents": docs}
    if doc is not None:
        errs = sum(1 for o in doc.Objects if hasattr(o, "RuntimeMessageLevel")
                   and o.RuntimeMessageLevel == _gh_kernel().GH_RuntimeMessageLevel.Error)
        out.update({"active_document": doc.DisplayName, "path": doc.FilePath, "object_count": doc.ObjectCount,
                    "enabled": doc.Enabled, "objects_with_errors": errs})
    return out


def cmd_gh_document(a):
    Grasshopper = _gh()
    act = a.get("action", "info").lower()
    canvas = gh_canvas(show=a.get("show_editor", True))
    if act == "new":
        doc = Grasshopper.Kernel.GH_Document()
        Grasshopper.Instances.DocumentServer.AddDocument(doc)
        canvas.Document = doc
        return {"created": True}
    if act == "open":
        path = a["path"]
        if not os.path.exists(path):
            raise BridgeError("File not found: %s" % path)
        io_ = Grasshopper.Kernel.GH_DocumentIO()
        if not io_.Open(path):
            raise BridgeError("Grasshopper could not open %s" % path)
        doc = io_.Document
        Grasshopper.Instances.DocumentServer.AddDocument(doc)
        canvas.Document = doc
        doc.Enabled = True
        doc.NewSolution(False)
        return {"opened": path, "object_count": doc.ObjectCount}
    doc = gh_doc()
    if act in ("save", "save_as"):
        path = a.get("path") or doc.FilePath
        if not path:
            raise BridgeError("Document has no file path yet; pass 'path' ending in .gh or .ghx.")
        io_ = Grasshopper.Kernel.GH_DocumentIO(doc)
        ok = io_.SaveQuiet(path)
        return {"saved": bool(ok), "path": path}
    if act == "close":
        Grasshopper.Instances.DocumentServer.RemoveDocument(doc)
        canvas.Document = None
        return {"closed": True}
    if act == "enable":
        doc.Enabled = bool(a.get("enabled", True))
        return {"enabled": doc.Enabled}
    if act == "info":
        return cmd_gh_status(a)
    raise BridgeError("Unknown gh_document action '%s'." % act)


def cmd_gh_list(a):
    doc = gh_doc()
    q = (a.get("filter") or "").lower()
    only_errors = a.get("only_with_messages", False)
    objs = []
    K = _gh_kernel()
    for o in doc.Objects:
        if q and q not in (o.Name + " " + o.NickName + " " + o.Category).lower():
            continue
        if only_errors:
            lvl = getattr(o, "RuntimeMessageLevel", None)
            if lvl is None or lvl == K.GH_RuntimeMessageLevel.Blank:
                continue
        objs.append(o)
    offset, limit = int(a.get("offset", 0)), int(a.get("limit", 200))
    page = objs[offset:offset + limit]
    return {"total": len(objs), "offset": offset, "count": len(page),
            "has_more": offset + len(page) < len(objs),
            "objects": [gh_obj_info(o, bool(a.get("detail", False))) for o in page]}


def cmd_gh_get(a):
    doc = gh_doc()
    return {"objects": [gh_obj_info(gh_find(r, doc), True) for r in a.get("refs") or []]}


def cmd_gh_search_library(a):
    res = gh_search(a["query"], int(a.get("limit", 20)), a.get("category"))
    return {"results": [_proxy_json(p) for p in res]}


def cmd_gh_build(a):
    """components / values / connections / disconnections in one atomic-ish call."""
    doc = gh_doc()
    System_Drawing = System.Drawing
    keys = {}
    created = []
    # starting position: right of existing content
    base_x, base_y = 50.0, 50.0
    try:
        bounds = [o.Attributes.Bounds for o in doc.Objects]
        if bounds:
            base_x = max(b.Right for b in bounds) + 120.0
            base_y = min(b.Top for b in bounds)
    except Exception:
        pass
    errors = []
    for i, spec in enumerate(a.get("components") or []):
        try:
            obj = gh_create(spec)
            obj.CreateAttributes()
            if spec.get("nickname"):
                obj.NickName = spec["nickname"]
            x = spec.get("x")
            y = spec.get("y")
            if x is None or y is None:
                col, row = divmod(i, 8)
                x, y = base_x + col * 220.0, base_y + row * 90.0
            obj.Attributes.Pivot = System_Drawing.PointF(float(x), float(y))
            doc.AddObject(obj, False)
            if spec.get("value") is not None:
                _set_value(obj, spec["value"])
            k = spec.get("key") or obj.NickName
            keys[k] = obj
            created.append({"key": k, "id": str(obj.InstanceGuid), "name": obj.Name,
                            "inputs": [p.NickName for p in obj.Params.Input] if gh_is_component(obj) else None,
                            "outputs": [p.NickName for p in obj.Params.Output] if gh_is_component(obj) else None,
                            **({"picked": spec["_picked"], "other_matches": spec["_alternatives"],
                                "note": "Ambiguous name; pass guid to choose another."} if spec.get("_alternatives") else {})})
        except Exception as e:
            errors.append({"component": spec, "error": str(e)})
    values_set = []
    for item in a.get("values") or []:
        try:
            ref, param = _split_ref(item.get("target") or item.get("ref"))
            obj = gh_find(ref, doc, keys)
            if param is not None and gh_is_component(obj):
                p = gh_param(obj, param, "in")
                _set_persistent(p, item["value"])
                obj.ExpireSolution(False)
            else:
                _set_value(obj, item["value"])
            values_set.append(item.get("target") or item.get("ref"))
        except Exception as e:
            errors.append({"value": item, "error": str(e)})
    wired = []
    for item in a.get("disconnections") or []:
        try:
            tref, tparam = _split_ref(item["to"])
            tgt = gh_param(gh_find(tref, doc, keys), tparam, "in")
            if item.get("from"):
                sref, sparam = _split_ref(item["from"])
                src = gh_param(gh_find(sref, doc, keys), sparam, "out")
                tgt.RemoveSource(src)
            else:
                tgt.RemoveAllSources()
            tgt.ExpireSolution(False)
        except Exception as e:
            errors.append({"disconnect": item, "error": str(e)})
    for item in a.get("connections") or []:
        try:
            sref, sparam = _split_ref(item["from"])
            tref, tparam = _split_ref(item["to"])
            src = gh_param(gh_find(sref, doc, keys), sparam, "out")
            tgt = gh_param(gh_find(tref, doc, keys), tparam, "in")
            if item.get("replace", True):
                tgt.RemoveAllSources()
            tgt.AddSource(src)
            tgt.ExpireSolution(False)
            wired.append("%s.%s -> %s.%s" % (gh_owner(src).NickName, src.NickName, gh_owner(tgt).NickName, tgt.NickName))
        except Exception as e:
            errors.append({"connection": item, "error": str(e)})
    if a.get("solve", True):
        doc.Enabled = True
        doc.NewSolution(False)
    try:
        Grasshopper = _gh()
        Grasshopper.Instances.ActiveCanvas.Refresh()
    except Exception:
        pass
    problems = []
    for k, obj in keys.items():
        m = _messages(obj) if hasattr(obj, "RuntimeMessageLevel") else {}
        if m.get("errors") or m.get("warnings"):
            problems.append({"key": k, **m})
    return {"created": created, "values_set": values_set, "connections": wired,
            "errors": errors, "runtime_messages": problems}


def cmd_gh_delete(a):
    doc = gh_doc()
    objs = [gh_find(r, doc) for r in a.get("refs") or []]
    doc.RemoveObjects(netlist(_gh_kernel().IGH_DocumentObject, objs), False)
    doc.NewSolution(False)
    return {"deleted": len(objs)}


def _goo_json(goo, geo_detail=True):
    if goo is None:
        return None
    try:
        val = goo.ScriptVariable()
    except Exception:
        val = None
    if isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, System.String):
        return str(val)
    if isinstance(val, (rg.Point3d, rg.Vector3d)):
        return {"type": val.GetType().Name, "value": pt_json(val)}
    if isinstance(val, rg.GeometryBase) and geo_detail:
        d = {"type": val.GetType().Name, "bbox": bbox_json(val.GetBoundingBox(True))}
        if isinstance(val, rg.Curve):
            d["length"] = val.GetLength()
        return d
    try:
        return {"type": goo.TypeName, "value": goo.ToString()}
    except Exception:
        return str(goo)


def cmd_gh_get_output(a):
    doc = gh_doc()
    ref, param = _split_ref(a["ref"])
    obj = gh_find(ref, doc)
    side = a.get("side", "out")
    p = gh_param(obj, param if param is not None else a.get("param"), side)
    if a.get("solve_first"):
        doc.NewSolution(False)
    vd = p.VolatileData
    limit = int(a.get("limit", 100))
    branches, total = [], 0
    for path in vd.Paths:
        br = vd.get_Branch(path)
        items = []
        for k, goo in enumerate(br):
            total += 1
            if total <= limit:
                items.append(_goo_json(goo))
        branches.append({"path": path.ToString(), "count": br.Count, "items": items})
        if len(branches) >= int(a.get("max_branches", 50)):
            break
    return {"object": obj.NickName, "param": p.NickName, "type": p.TypeName,
            "path_count": vd.PathCount, "item_count": vd.DataCount,
            "truncated": vd.DataCount > limit, "branches": branches, **_messages(obj)}


def cmd_gh_solve(a):
    doc = gh_doc()
    doc.Enabled = True
    if a.get("expire_all", True):
        doc.NewSolution(True)
    else:
        doc.NewSolution(False)
    K = _gh_kernel()
    problems = []
    for o in doc.Objects:
        lvl = getattr(o, "RuntimeMessageLevel", None)
        if lvl is not None and lvl in (K.GH_RuntimeMessageLevel.Error, K.GH_RuntimeMessageLevel.Warning):
            problems.append({"id": str(o.InstanceGuid), "nickname": o.NickName, **_messages(o)})
    return {"solved": True, "objects": doc.ObjectCount, "problems": problems}


def _to_rhino_geometry(val):
    if isinstance(val, rg.GeometryBase):
        return val.Duplicate()
    if isinstance(val, rg.Point3d):
        return rg.Point(val)
    if isinstance(val, rg.Line):
        return rg.LineCurve(val)
    if isinstance(val, rg.Circle):
        return rg.ArcCurve(val)
    if isinstance(val, rg.Arc):
        return rg.ArcCurve(val)
    if isinstance(val, rg.Polyline):
        return rg.PolylineCurve(val)
    if isinstance(val, rg.Rectangle3d):
        return val.ToNurbsCurve()
    if isinstance(val, rg.Box):
        return val.ToBrep()
    if isinstance(val, rg.Plane):
        return None
    return None


def cmd_gh_bake(a):
    doc = gh_doc()
    d = rdoc()
    refs = a.get("refs") or ([a["ref"]] if a.get("ref") else [])
    new_ids, skipped = [], 0
    with undo_record("bake grasshopper"):
        for r in refs:
            ref, param = _split_ref(r)
            obj = gh_find(ref, doc)
            params = [gh_param(obj, param, "out")] if (param is not None or not gh_is_component(obj)) else list(obj.Params.Output)
            for p in params:
                for goo in p.VolatileData.AllData(True):
                    try:
                        geo = _to_rhino_geometry(goo.ScriptVariable())
                    except Exception:
                        geo = None
                    if geo is None:
                        skipped += 1
                        continue
                    attrs = new_attrs({"layer": a.get("layer"), "color": a.get("color"),
                                       "name": a.get("name"), "user_text": a.get("user_text")})
                    gid = d.Objects.Add(geo, attrs)
                    if gid != System.Guid.Empty:
                        new_ids.append(str(gid))
    if a.get("group") and new_ids:
        d.Groups.Add(netlist(System.Guid, [System.Guid(i) for i in new_ids]))
    return {"baked": len(new_ids), "new_object_ids": new_ids[:1000], "skipped_non_geometry": skipped}


def cmd_gh_capture_canvas(a):
    canvas = gh_canvas()
    Grasshopper = _gh()
    if a.get("zoom_extents", True):
        try:
            doc = canvas.Document
            bounds = [o.Attributes.Bounds for o in doc.Objects]
            if bounds:
                rect = bounds[0]
                for b in bounds[1:]:
                    rect = System.Drawing.RectangleF.Union(rect, b)
                rect.Inflate(40, 40)
                canvas.Viewport.Zoom = 1.0
                vw, vh = canvas.Width, canvas.Height
                z = min(vw / max(rect.Width, 1), vh / max(rect.Height, 1), 1.5)
                canvas.Viewport.Zoom = float(z)
                canvas.Viewport.MidPoint = System.Drawing.PointF(rect.X + rect.Width / 2, rect.Y + rect.Height / 2)
                canvas.Refresh()
        except Exception:
            pass
    bmp = None
    try:
        bmp = canvas.GetCanvasScreenBuffer(Grasshopper.GUI.Canvas.GH_CanvasMode.Export)
    except Exception:
        bmp = None
    if bmp is None:
        bmp = System.Drawing.Bitmap(canvas.Width, canvas.Height)
        canvas.DrawToBitmap(bmp, System.Drawing.Rectangle(0, 0, canvas.Width, canvas.Height))
    out = {"_image_png_base64": _bitmap_to_b64(bmp), "width": bmp.Width, "height": bmp.Height}
    if a.get("save_path"):
        bmp.Save(a["save_path"], System.Drawing.Imaging.ImageFormat.Png)
        out["saved_to"] = a["save_path"]
    return out


def _gh_helpers_ns():
    class _H(object):
        def doc(self):
            return gh_doc()

        def find(self, ref):
            return gh_find(ref)

        def canvas(self):
            return gh_canvas()

        def module(self):
            return _gh()
    return _H()


def cmd_gh_exec_python(a):
    try:
        ghd = gh_doc()
    except Exception:
        ghd = None
    out = _exec_python(a["code"], {"Grasshopper": _gh(), "ghdoc": ghd, "gh": _gh_helpers_ns()}, "gh python")
    if a.get("solve", False) and ghd is not None:
        ghd.NewSolution(False)
    return out


COMMANDS = {
    "ping": cmd_ping, "status": cmd_status, "document_info": cmd_document_info,
    "list_objects": cmd_list_objects, "get_objects": cmd_get_objects, "create_objects": cmd_create_objects,
    "transform_objects": cmd_transform_objects, "modify_attributes": cmd_modify_attributes,
    "delete_objects": cmd_delete_objects, "boolean": cmd_boolean, "analyze_objects": cmd_analyze_objects,
    "layers": cmd_layers, "select": cmd_select, "get_selection": cmd_get_selection,
    "run_command": cmd_run_command, "view": cmd_view, "capture_view": cmd_capture_view,
    "file": cmd_file, "undo": cmd_undo, "exec_python": cmd_exec_python,
    "gh_status": cmd_gh_status, "gh_document": cmd_gh_document, "gh_list": cmd_gh_list, "gh_get": cmd_gh_get,
    "gh_search_library": cmd_gh_search_library, "gh_build": cmd_gh_build, "gh_delete": cmd_gh_delete,
    "gh_get_output": cmd_gh_get_output, "gh_solve": cmd_gh_solve, "gh_bake": cmd_gh_bake,
    "gh_capture_canvas": cmd_gh_capture_canvas, "gh_exec_python": cmd_gh_exec_python,
}


# ---------------------------------------------------------------------------
# Server plumbing
# ---------------------------------------------------------------------------
def run_on_ui(fn, timeout):
    box = {}
    done = threading.Event()

    def wrapper():
        try:
            box["result"] = fn()
        except BridgeError as e:
            box["error"] = str(e)
        except Exception as e:
            box["error"] = "%s: %s\n%s" % (type(e).__name__, e, traceback.format_exc()[-4000:])
        finally:
            done.set()

    Rhino.RhinoApp.InvokeOnUiThread(System.Action(wrapper))
    if not done.wait(timeout):
        raise BridgeError("Timed out after %.0fs waiting for Rhino (busy, or a modal dialog is open?). "
                          "The command may still finish." % timeout)
    if "error" in box:
        raise BridgeError(box["error"])
    return box.get("result")


class BridgeServer(object):
    def __init__(self, host=HOST, port=PORT):
        self.host, self.port = host, port
        self.sock = None
        self.running = False
        self.lock = threading.Lock()  # serialize commands: Rhino is single-threaded

    def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.host, self.port))
        self.sock.listen(8)
        self.sock.settimeout(1.0)
        self.running = True
        t = threading.Thread(target=self._loop, name="aec-mcp-bridge")
        t.daemon = True
        t.start()
        log("listening on %s:%d (v%s)" % (self.host, self.port, BRIDGE_VERSION))

    def stop(self):
        self.running = False
        try:
            self.sock.close()
        except Exception:
            pass
        log("stopped")

    def _loop(self):
        while self.running:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            th = threading.Thread(target=self._handle, args=(conn,))
            th.daemon = True
            th.start()

    def _handle(self, conn):
        try:
            conn.settimeout(None)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            if not buf.strip():
                return
            req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
            rid, cmd, args = req.get("id"), req.get("cmd"), req.get("args") or {}
            fn = COMMANDS.get(cmd)
            if fn is None:
                resp = {"id": rid, "ok": False, "error": "Unknown command '%s'. Known: %s" % (cmd, sorted(COMMANDS))}
            else:
                timeout = float(args.pop("_timeout", DEFAULT_TIMEOUT))
                try:
                    with self.lock:
                        if cmd == "ping":
                            result = fn(args)
                        else:
                            result = run_on_ui(lambda: fn(args), timeout)
                    resp = {"id": rid, "ok": True, "result": jsonable(result)}
                except Exception as e:
                    resp = {"id": rid, "ok": False, "error": str(e)}
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        except Exception as e:
            try:
                conn.sendall((json.dumps({"ok": False, "error": "bridge failure: %s" % e}) + "\n").encode("utf-8"))
            except Exception:
                pass
        finally:
            try:
                conn.close()
            except Exception:
                pass


def stop_bridge():
    old = sc.sticky.get(STICKY_KEY)
    if old is not None:
        try:
            old.stop()
        except Exception:
            pass
        sc.sticky[STICKY_KEY] = None


def start_bridge():
    stop_bridge()
    time.sleep(0.2)
    srv = BridgeServer()
    try:
        srv.start()
    except OSError as e:
        log("could not bind port %d: %s. Is another Rhino already running the bridge?" % (PORT, e))
        return None
    sc.sticky[STICKY_KEY] = srv
    return srv


if True:  # runs whenever Rhino executes this script
    if os.environ.get("AEC_MCP_BRIDGE_STOP") == "1":
        stop_bridge()
    else:
        start_bridge()
