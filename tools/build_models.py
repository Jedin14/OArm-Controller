#!/usr/bin/env python3
"""Build the web model pack (web/models/) from an expanded URDF and its meshes.

This is a one-off developer tool; the console itself only serves the output.
It needs:  pip install trimesh pycollada pyfqmr numpy scipy lxml charset_normalizer

    python tools/build_models.py --urdf openarm_bimanual.urdf --name openarm \
        --package openarm_description=/path/to/openarm_description --faces 14000

For every visual mesh it keeps the per-part colours, simplifies it to a
browser-friendly size, re-computes normals that keep sharp CAD edges, and writes
a GLB. The kinematic tree goes into web/models/<name>.json, which web/viewer.js
turns into a three.js scene.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pyfqmr
import trimesh

OUT_ROOT = Path(__file__).resolve().parent.parent / "web" / "models"


def floats(s: str | None, n: int, default: float = 0.0) -> list[float]:
    if not s:
        return [default] * n
    vals = [float(x) for x in s.split()]
    return (vals + [default] * n)[:n]


def resolve(filename: str, packages: dict[str, Path]) -> Path:
    m = re.match(r"package://([^/]+)/(.+)", filename)
    if m:
        return packages[m.group(1)] / m.group(2)
    if filename.startswith("file://"):
        return Path(filename[7:])
    return Path(filename)


def load_scene(src: Path) -> trimesh.Scene:
    """Load a mesh file, recovering binary STLs that have NUL padding in front.

    The qnbot_teleoperator meshes in OArm-Exoskeleton v3.0 (and its copies) are
    intact STL data preceded by up to ~580 KB of NUL bytes, which makes every
    STL reader see zero triangles. The real start is the offset where the
    triangle count matches the remaining file length.
    """
    if src.suffix.lower() == ".stl":
        data = src.read_bytes()
        first = next((i for i, b in enumerate(data) if b), len(data))
        for k in range(min(first, len(data) - 84), -1, -1):
            n = int.from_bytes(data[k + 80:k + 84], "little")
            if n and len(data) - k == 84 + 50 * n:
                if k:
                    print(f"  recovered {src.name}: skipped {k} bytes of NUL padding")
                return trimesh.load(io.BytesIO(data[k:]), file_type="stl", force="scene")
    return trimesh.load(str(src), force="scene")


def _fqmr(v: np.ndarray, f: np.ndarray, target: int) -> trimesh.Trimesh:
    r = pyfqmr.Simplify()
    r.setMesh(v, f)
    r.simplify_mesh(target_count=target, aggressiveness=7, preserve_border=False, verbose=False)
    nv, nf, _ = r.getMesh()
    return trimesh.Trimesh(nv, nf, process=True)


def _cluster(mesh: trimesh.Trimesh, cell: float) -> trimesh.Trimesh:
    """Snap vertices to a fine grid (cell-mean). Unblocks the quadric pass on CAD
    fillets, whose long thin triangles it otherwise refuses to collapse."""
    q = np.floor(mesh.vertices / cell).astype(np.int64)
    keys, inv = np.unique(q, axis=0, return_inverse=True)
    inv = inv.ravel()
    verts = np.zeros((len(keys), 3))
    np.add.at(verts, inv, mesh.vertices)
    verts /= np.bincount(inv)[:, None]
    f = inv[mesh.faces]
    f = f[(f[:, 0] != f[:, 1]) & (f[:, 1] != f[:, 2]) & (f[:, 0] != f[:, 2])]
    return trimesh.Trimesh(verts, np.unique(f, axis=0), process=True)


def simplify(mesh: trimesh.Trimesh, target: int) -> trimesh.Trimesh:
    if len(mesh.faces) <= target:
        out = mesh.copy()
    else:
        out = _fqmr(mesh.vertices, mesh.faces, target)
        if len(out.faces) > target * 1.15:
            cell = float(np.max(mesh.extents)) / 500.0
            c = _cluster(mesh, cell)
            out = _fqmr(c.vertices, c.faces, target)
    out.remove_unreferenced_vertices()
    # Split vertices at creases > 35 deg so CAD edges stay sharp, curves stay smooth.
    out = trimesh.graph.smooth_shade(out, angle=math.radians(35))
    return out


def convert(src: Path, dst: Path, budget: int, color: list[float] | None) -> int:
    """One GLB per mesh file, with one primitive per colour.

    CAD exports often hold hundreds of tiny parts; simplifying them one by one
    cannot reach a budget, so parts are first merged by colour (with their node
    transforms applied) and each colour group is simplified as a whole.
    """
    scene = load_scene(src)
    groups: dict[tuple, list[trimesh.Trimesh]] = {}
    for node in scene.graph.nodes_geometry:
        transform, gname = scene.graph[node]
        g = scene.geometry[gname]
        if not isinstance(g, trimesh.Trimesh) or len(g.faces) == 0:
            continue
        mat = getattr(g.visual, "material", None)
        if mat is not None and getattr(mat, "main_color", None) is not None:
            rgba = tuple(round(float(c) / 255, 3) for c in mat.main_color)
        elif color:
            rgba = tuple(color)
        else:
            rgba = (0.82, 0.83, 0.85, 1.0)
        part = trimesh.Trimesh(g.vertices, g.faces, process=False)
        part.apply_transform(transform)
        groups.setdefault(rgba, []).append(part)

    total = sum(len(p.faces) for parts in groups.values() for p in parts) or 1
    ratio = min(1.0, budget / total)
    out = trimesh.Scene()
    faces = 0
    for i, (rgba, parts) in enumerate(groups.items()):
        merged = trimesh.util.concatenate(parts)
        # CAD exports split every triangle; weld by position only or nothing can collapse.
        merged.merge_vertices(merge_tex=True, merge_norm=True)
        s = simplify(merged, max(48, int(len(merged.faces) * ratio)))
        s.visual = trimesh.visual.TextureVisuals(material=trimesh.visual.material.PBRMaterial(
            baseColorFactor=list(rgba), metallicFactor=0.15, roughnessFactor=0.55))
        out.add_geometry(s, node_name=f"part{i}")
        faces += len(s.faces)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(out.export(file_type="glb"))
    return faces


def build(urdf: Path, name: str, packages: dict[str, Path], budget: int, overrides: dict[str, int]) -> None:
    root = ET.parse(urdf).getroot()
    materials = {}
    for m in root.findall("material"):
        c = m.find("color")
        if c is not None:
            materials[m.get("name")] = floats(c.get("rgba"), 4, 1.0)

    mesh_out: dict[Path, str] = {}
    links = {}
    stats = []
    for link in root.findall("link"):
        visuals = []
        for v in link.findall("visual"):
            o = v.find("origin")
            xyz = floats(o.get("xyz") if o is not None else None, 3)
            rpy = floats(o.get("rpy") if o is not None else None, 3)
            color = None
            mat = v.find("material")
            if mat is not None:
                c = mat.find("color")
                color = floats(c.get("rgba"), 4, 1.0) if c is not None else materials.get(mat.get("name"))
            geom = v.find("geometry")
            if geom is None:
                continue
            item = {"xyz": xyz, "rpy": rpy}
            mesh = geom.find("mesh")
            if mesh is not None:
                src = resolve(mesh.get("filename"), packages)
                if src not in mesh_out:
                    fname = re.sub(r"[^a-z0-9_]+", "_", src.stem.lower()) + ".glb"
                    rel = f"{name}/{fname}"
                    n_faces = convert(src, OUT_ROOT / rel, overrides.get(src.stem, budget), color)
                    stats.append((rel, n_faces, (OUT_ROOT / rel).stat().st_size))
                    mesh_out[src] = rel
                item["mesh"] = mesh_out[src]
                item["scale"] = floats(mesh.get("scale"), 3, 1.0)
                # STL has no colour of its own: carry the URDF colour.
                if src.suffix.lower() == ".stl" and color:
                    item["color"] = color
            elif geom.find("box") is not None:
                item["box"] = floats(geom.find("box").get("size"), 3)
                item["color"] = color or [0.5, 0.5, 0.5, 1]
            elif geom.find("cylinder") is not None:
                c = geom.find("cylinder")
                item["cylinder"] = [float(c.get("radius")), float(c.get("length"))]
                item["color"] = color or [0.5, 0.5, 0.5, 1]
            elif geom.find("sphere") is not None:
                item["sphere"] = float(geom.find("sphere").get("radius"))
                item["color"] = color or [0.5, 0.5, 0.5, 1]
            visuals.append(item)
        links[link.get("name")] = visuals

    joints = []
    children = set()
    for j in root.findall("joint"):
        o = j.find("origin")
        a = j.find("axis")
        lim = j.find("limit")
        mim = j.find("mimic")
        child = j.find("child").get("link")
        children.add(child)
        joints.append({
            "name": j.get("name"),
            "type": j.get("type"),
            "parent": j.find("parent").get("link"),
            "child": child,
            "xyz": floats(o.get("xyz") if o is not None else None, 3),
            "rpy": floats(o.get("rpy") if o is not None else None, 3),
            "axis": floats(a.get("xyz") if a is not None else None, 3) if a is not None else [1, 0, 0],
            "lower": float(lim.get("lower", 0)) if lim is not None else None,
            "upper": float(lim.get("upper", 0)) if lim is not None else None,
            "mimic": {"joint": mim.get("joint"), "multiplier": float(mim.get("multiplier", 1)),
                      "offset": float(mim.get("offset", 0))} if mim is not None else None,
        })
    roots = [n for n in links if n not in children]
    model = {"name": name, "root": roots[0], "links": links, "joints": joints}
    (OUT_ROOT / f"{name}.json").write_text(json.dumps(model, separators=(",", ":")))
    total = sum(s[2] for s in stats)
    for rel, f, size in stats:
        print(f"  {rel:40s} {f:7d} faces {size / 1024:8.0f} KB")
    print(f"{name}: {len(stats)} meshes, {total / 1e6:.1f} MB, root={roots[0]}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--urdf", required=True, type=Path)
    ap.add_argument("--name", required=True)
    ap.add_argument("--package", action="append", default=[], help="name=/path/to/package")
    ap.add_argument("--faces", type=int, default=12000, help="triangle budget per mesh")
    ap.add_argument("--override", action="append", default=[], help="mesh_stem=faces")
    args = ap.parse_args()
    packages = {k: Path(v) for k, v in (p.split("=", 1) for p in args.package)}
    overrides = {k: int(v) for k, v in (p.split("=", 1) for p in args.override)}
    build(args.urdf, args.name, packages, args.faces, overrides)


if __name__ == "__main__":
    main()
