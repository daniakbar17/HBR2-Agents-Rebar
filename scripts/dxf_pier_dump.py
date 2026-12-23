#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""Universal DXF Section & Rebar Extractor for HBR2 Pierheads (any structural type).

Single-shot offline extractor (<10s) that dumps all section titles, MULTILEADER callouts
(with arrow tip coordinates), rebar polylines, repeated bar arrays (@150/@100), and
tendon/anchor vectors into one compact JSON (`dxf_structured.json`) so downstream
OpenCode batch workers never re-parse the DXF from scratch.

Usage:
  py automation\dxf_pier_dump.py "<DXF_PATH>" --out "<OUT_JSON>"
"""
from __future__ import annotations

import argparse
import json
import math
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import ezdxf

REBAR_LAYER_PAT = re.compile(r"(tul|rebar|besi|tendon|angkur|hairpin|burst|tapper)", re.I)
TENDON_LAYER_PAT = re.compile(r"(tendon|angkur|vsl|ovm|duct)", re.I)
SECTION_PAT = re.compile(
    r"(POTONGAN\s*[-–]?\s*\d+[\w\-']*|"
    r"DENAH[\w\s\-]*|"
    r"DETAIL\s+[\w\s\-']+?|"
    r"TULANGAN\s+PIERHEAD[\w\s\.\-\(\)]*|"
    r"TENDON\s+PIERHEAD[\w\s\.\-\(\)]*|"
    r"TUL\.?\s*TAPPER[\w\s\.\-]*|"
    r"HAIRPIN[\w\s\.\-]*)",
    re.I,
)
MARK_CALLOUT_PAT = re.compile(
    r"\(([A-Za-z0-9'\"\-]+)\)\s*([\dxX\*]+\s*)?(D\d+)?(?:\s*[-@]\s*(\d+))?"
)


def _clean_mtext(raw: str) -> str:
    if not raw:
        return ""
    s = raw.replace("\\P", " ").replace("\\~", " ")
    s = re.sub(r"\\[A-Za-z][^;]*;", "", s)
    s = s.replace("{", "").replace("}", "")
    s = s.replace("%%U", "").replace("%%u", "").replace("%%C", "Ø").replace("%%c", "Ø")
    s = s.replace("%%P", "±").replace("%%p", "±").replace("%%D", "°").replace("%%d", "°")
    return " ".join(s.split()).strip()


def _detect_scale_to_mm(doc: Any) -> float:
    dimlfac = float(doc.header.get("$DIMLFAC", 1.0) or 1.0)
    if abs(dimlfac - 1000.0) < 1.0:
        return 1000.0
    # Heuristic: check modelspace extents width; HBR2 drawings in meter have extents ~50..5000
    extmin = doc.header.get("$EXTMIN")
    extmax = doc.header.get("$EXTMAX")
    if extmin and extmax:
        span = max(abs(extmax[0] - extmin[0]), abs(extmax[1] - extmin[1]))
        if 1.0 < span < 5000.0:
            return 1000.0
    return 1.0


def _poly_length(pts: List[Tuple[float, float]]) -> float:
    tot = 0.0
    for i in range(len(pts) - 1):
        tot += math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
    return tot


def _xform_pt(px: float, py: float, ins: Tuple[float, float, float, float, float]) -> Tuple[float, float]:
    ix, iy, sx, sy, rot_deg = ins
    rad = math.radians(rot_deg)
    c, s = math.cos(rad), math.sin(rad)
    x0, y0 = px * sx, py * sy
    return (ix + x0 * c - y0 * s, iy + x0 * s + y0 * c)


def _nearest_section(x: float, y: float, sections: List[Dict[str, Any]]) -> Optional[str]:
    best_name = None
    best_d = 1e18
    for sec in sections:
        d = math.hypot(x - sec["x"], y - sec["y"])
        if d < best_d:
            best_d = d
            best_name = sec["title"]
    return best_name


def extract_dxf_structured(dxf_path: Path, max_polylines: int = 2500) -> Dict[str, Any]:
    t0 = time.time()
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()
    scale = _detect_scale_to_mm(doc)

    layer_counts: Counter = Counter()
    sections: List[Dict[str, Any]] = []
    mleaders: List[Dict[str, Any]] = []
    inserts_by_block: Dict[str, List[Tuple[float, float, float, float, float, str]]] = defaultdict(list)

    # Pass 1: Modelspace texts, section titles, mleaders, inserts, layer counts
    for e in msp:
        dxft = e.dxftype()
        lay = getattr(e.dxf, "layer", "0")
        layer_counts[lay] += 1

        if dxft in ("TEXT", "MTEXT"):
            raw_txt = e.dxf.text if dxft == "TEXT" else e.text
            txt = _clean_mtext(raw_txt)
            if not txt:
                continue
            pos = e.dxf.insert
            x, y = float(pos[0]), float(pos[1])
            if SECTION_PAT.search(txt) and len(txt) <= 80:
                sections.append({
                    "title": txt,
                    "x": round(x, 4),
                    "y": round(y, 4),
                    "x_mm": round(x * scale, 1),
                    "y_mm": round(y * scale, 1),
                    "layer": lay,
                    "handle": e.dxf.handle,
                })
        elif dxft == "MULTILEADER":
            try:
                ctx = e.context
                raw_txt = ctx.mtext.default_content if ctx and ctx.mtext else ""
                txt = _clean_mtext(raw_txt)
                tips: List[List[float]] = []
                if ctx and ctx.leaders:
                    for ld in ctx.leaders:
                        for ln in ld.lines:
                            if ln.vertices:
                                v0 = ln.vertices[0]
                                tips.append([round(float(v0[0]), 4), round(float(v0[1]), 4)])
                m = MARK_CALLOUT_PAT.search(txt)
                mleaders.append({
                    "handle": e.dxf.handle,
                    "layer": lay,
                    "text": txt,
                    "mark": m.group(1) if m else None,
                    "qty_expr": (m.group(2) or "").strip() if m else None,
                    "dia": m.group(3) if m else None,
                    "spacing": m.group(4) if m else None,
                    "tips": tips,
                })
            except Exception:
                pass
        elif dxft == "INSERT":
            pos = e.dxf.insert
            inserts_by_block[e.dxf.name].append((
                float(pos[0]),
                float(pos[1]),
                float(getattr(e.dxf, "xscale", 1.0) or 1.0),
                float(getattr(e.dxf, "yscale", 1.0) or 1.0),
                float(getattr(e.dxf, "rotation", 0.0) or 0.0),
                lay,
            ))

    # Attach nearest_section to mleaders
    for ml in mleaders:
        if ml["tips"]:
            ml["nearest_section"] = _nearest_section(ml["tips"][0][0], ml["tips"][0][1], sections)
        else:
            ml["nearest_section"] = None

    # Pass 2: Extract rebar & tendon polylines from modelspace + 1-level active block inserts
    rebar_polylines: List[Dict[str, Any]] = []
    tendon_and_anchors: List[Dict[str, Any]] = []
    bar_arrays: List[Dict[str, Any]] = []

    def _emit_poly(pts: List[Tuple[float, float]], lay: str, handle: str, src_block: str, closed: bool) -> None:
        if len(pts) < 2:
            return
        L_mm = round(_poly_length(pts) * scale, 1)
        if L_mm < 50.0:
            return
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        cx, cy = (min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5
        rec = {
            "handle": handle,
            "layer": lay,
            "source_block": src_block,
            "closed": closed,
            "n_pts": len(pts),
            "length_mm": L_mm,
            "bbox": [round(min(xs), 4), round(min(ys), 4), round(max(xs), 4), round(max(ys), 4)],
            "pts": [[round(p[0], 4), round(p[1], 4)] for p in pts[:24]],
            "nearest_section": _nearest_section(cx, cy, sections),
        }
        if TENDON_LAYER_PAT.search(lay):
            tendon_and_anchors.append(rec)
        if len(rebar_polylines) < max_polylines:
            rebar_polylines.append(rec)

    for e in msp:
        dxft = e.dxftype()
        lay = getattr(e.dxf, "layer", "0")
        if not REBAR_LAYER_PAT.search(lay):
            continue
        if dxft == "LWPOLYLINE":
            pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
            if e.closed and len(pts) >= 2:
                pts.append(pts[0])
            _emit_poly(pts, lay, e.dxf.handle, "MODELSPACE", bool(e.closed))
        elif dxft == "LINE":
            s, t = e.dxf.start, e.dxf.end
            _emit_poly([(float(s[0]), float(s[1])), (float(t[0]), float(t[1]))], lay, e.dxf.handle, "MODELSPACE", False)

    # Inspect active blocks (inserted in modelspace)
    active_blocks_summary: List[Dict[str, Any]] = []
    for bname, ins_list in inserts_by_block.items():
        if bname not in doc.blocks:
            continue
        blk = doc.blocks[bname]
        blk_ents = list(blk)
        active_blocks_summary.append({
            "name": bname,
            "inserts_count": len(ins_list),
            "entities_count": len(blk_ents),
            "sample_pos": [round(ins_list[0][0], 3), round(ins_list[0][1], 3)],
            "nearest_section": _nearest_section(ins_list[0][0], ins_list[0][1], sections),
        })
        # Check repeated sub-inserts inside block (bar arrays like @150 mm)
        sub_ins = [be for be in blk_ents if be.dxftype() == "INSERT"]
        if len(sub_ins) >= 4:
            sub_names = Counter(be.dxf.name for be in sub_ins)
            top_sub, cnt = sub_names.most_common(1)[0]
            if cnt >= 4:
                pts_sub = sorted([(float(be.dxf.insert[0]), float(be.dxf.insert[1])) for be in sub_ins if be.dxf.name == top_sub])
                dists = [round(math.hypot(pts_sub[i + 1][0] - pts_sub[i][0], pts_sub[i + 1][1] - pts_sub[i][1]) * scale, 1)
                         for i in range(min(5, len(pts_sub) - 1))]
                bar_arrays.append({
                    "parent_block": bname,
                    "child_block": top_sub,
                    "count": cnt,
                    "sample_spacings_mm": dists,
                    "parent_inserts": [[round(i[0], 3), round(i[1], 3)] for i in ins_list[:4]],
                    "nearest_section": _nearest_section(ins_list[0][0], ins_list[0][1], sections),
                })
        # Expand rebar/tendon polylines from up to 2 inserts per block (avoid exploding duplicate copies)
        for ins in ins_list[:2]:
            ins_t = ins[:5]
            for be in blk_ents:
                bdxft = be.dxftype()
                blay = getattr(be.dxf, "layer", "0")
                eff_lay = blay if blay != "0" else ins[5]
                if not REBAR_LAYER_PAT.search(eff_lay):
                    continue
                if bdxft == "LWPOLYLINE":
                    pts = [_xform_pt(float(p[0]), float(p[1]), ins_t) for p in be.get_points("xy")]
                    if be.closed and len(pts) >= 2:
                        pts.append(pts[0])
                    _emit_poly(pts, eff_lay, be.dxf.handle, bname, bool(be.closed))
                elif bdxft == "LINE":
                    s, t = be.dxf.start, be.dxf.end
                    pts = [_xform_pt(float(s[0]), float(s[1]), ins_t), _xform_pt(float(t[0]), float(t[1]), ins_t)]
                    _emit_poly(pts, eff_lay, be.dxf.handle, bname, False)

    # Layouts summary
    layouts = []
    for ly in doc.layouts:
        if ly.name.lower() == "model":
            continue
        vps = list(ly.query("VIEWPORT"))
        ole_cnt = len(list(ly.query("OLE2FRAME")))
        layouts.append({"name": ly.name, "viewports": len(vps), "ole_frames": ole_cnt})

    elapsed = round(time.time() - t0, 2)
    return {
        "schema": "dxf-pier-dump/1",
        "meta": {
            "dxf": str(dxf_path.resolve()),
            "dxf_bytes": dxf_path.stat().st_size,
            "insunits": doc.header.get("$INSUNITS"),
            "dimlfac": doc.header.get("$DIMLFAC"),
            "unit_scale_to_mm": scale,
            "elapsed_sec": elapsed,
            "top_layers": layer_counts.most_common(25),
            "layouts": layouts,
        },
        "counts": {
            "sections": len(sections),
            "mleaders": len(mleaders),
            "rebar_polylines": len(rebar_polylines),
            "tendon_and_anchors": len(tendon_and_anchors),
            "bar_arrays": len(bar_arrays),
            "active_blocks": len(active_blocks_summary),
        },
        "sections": sections,
        "mleaders": mleaders,
        "bar_arrays": bar_arrays,
        "tendon_and_anchors": tendon_and_anchors,
        "active_blocks": sorted(active_blocks_summary, key=lambda b: -b["entities_count"])[:60],
        "rebar_polylines": rebar_polylines,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Universal DXF Pierhead Section & Rebar Extractor")
    ap.add_argument("dxf", help="Path to pierhead .dxf file")
    ap.add_argument("--out", required=True, help="Output JSON path (dxf_structured.json)")
    ap.add_argument("--max-polylines", type=int, default=2500, help="Max rebar polylines to store")
    args = ap.parse_args()

    out_path = Path(args.out)
    data = extract_dxf_structured(Path(args.dxf), max_polylines=args.max_polylines)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({
        "ok": True,
        "out": str(out_path.resolve()),
        "bytes": out_path.stat().st_size,
        "elapsed_sec": data["meta"]["elapsed_sec"],
        "counts": data["counts"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
