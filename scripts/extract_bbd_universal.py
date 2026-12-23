r"""Universal Bar Bending Diagram (BBD) Extractor & Contract Generator (v2.1).

Extracts actual vector geometry of Bar Bending Diagrams from any HBR2 pierhead DXF
and combines it with canonical bbs.json to produce a strict SPEC_BBD.json contract
for OpenCode/DeepSeek workers and validate_v21.py.

Usage:
    py automation\extract_bbd_universal.py --dxf "<DXF>" --bbs "<bbs.json>" --out "<SPEC_BBD.json>"
"""
import argparse
import json
import math
import re
from pathlib import Path
import ezdxf


DEFAULT_SCOPE = {"Pierhead", "TapperPierhead", "TendonReinforcement", "BurstingSteel", "Hairpin"}


def norm_angle_deg(v1, v2) -> float:
    l1 = math.hypot(v1[0], v1[1])
    l2 = math.hypot(v2[0], v2[1])
    if l1 < 1e-9 or l2 < 1e-9:
        return 0.0
    dot = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)))
    return round(math.degrees(math.acos(dot)), 1)


def is_varying_bbs(row: dict) -> bool:
    dims = row.get("dims") or {}
    return any(isinstance(v, str) and "~" in v for v in dims.values())


def count_135_hooks_from_bends(bends: list[float]) -> int:
    """In AutoCAD BBD polylines, a 135-deg hook fillet is drawn as two ~67.5-deg chords."""
    if len(bends) < 2:
        return 0
    hooks = 0
    # Check start pair
    if 60.0 <= bends[0] <= 75.0 and 60.0 <= bends[1] <= 75.0:
        hooks += 1
    # Check end pair (avoid double counting if len == 2)
    if len(bends) >= 4 and 60.0 <= bends[-2] <= 75.0 and 60.0 <= bends[-1] <= 75.0:
        hooks += 1
    elif len(bends) == 3 and 60.0 <= bends[1] <= 75.0 and 60.0 <= bends[2] <= 75.0 and hooks == 0:
        hooks += 1
    return hooks


def classify_bbd(code: str, group: str, bbs_row: dict, bends: list[float], n_pts: int) -> dict:
    varying = is_varying_bbs(bbs_row)
    qty = int(bbs_row.get("qty") or 0)
    dims = bbs_row.get("dims") or {}
    active_dims = [k for k, v in dims.items() if v not in (None, "", 0)]
    n_hooks_135 = count_135_hooks_from_bends(bends)

    # Known built-in closed ties (BS*b)
    if group == "BurstingSteel" and code.lower().endswith("b"):
        return {
            "shape_class": "CLOSED_TIE_MT2_135",
            "requires_hook_135": True,
            "hook_ends": 2,
            "recommended_style": "StirrupTie",
            "recommended_hook": "Stirrup/Tie Seismic - 135 deg.",
            "recommended_layout": "FixedNumber",
            "method": "CreateFromRebarShape(M_T2) + ScaleToBox + SetHookTypeId(0/1, 135) + SetLayoutAsFixedNumber",
            "varying": varying,
        }

    # Straight bar
    if len(active_dims) == 1 or (n_pts == 2 and not bends):
        return {
            "shape_class": "STRAIGHT_M00",
            "requires_hook_135": False,
            "hook_ends": 0,
            "recommended_style": "Standard",
            "recommended_hook": "None",
            "recommended_layout": "FreeFormVarying" if varying else ("FixedNumber" if qty > 2 else "FixedNumber_or_Single"),
            "method": "rebar_universal_exec_v21",
            "varying": varying,
        }

    # 135-deg hooked bars
    if n_hooks_135 == 2:
        if len(bends) >= 8:
            sc = "U_STIRRUP_135"
        else:
            sc = "CROSSTIE_135"
        return {
            "shape_class": sc,
            "requires_hook_135": True,
            "hook_ends": 2,
            "recommended_style": "StirrupTie",
            "recommended_hook": "Stirrup/Tie Seismic - 135 deg.",
            "recommended_layout": "FreeFormVarying" if varying else "FixedNumber",
            "method": "rebar_universal_exec_v21",
            "varying": varying,
        }
    if n_hooks_135 == 1:
        is_main = code.upper().startswith("H2")
        return {
            "shape_class": "MAIN_1HOOK_135" if is_main else "SIDE_HAUNCH_135",
            "requires_hook_135": True,
            "hook_ends": 1,
            "recommended_style": "Standard" if is_main else "StirrupTie",
            "recommended_hook": "Standard - 135 deg." if is_main else "Stirrup/Tie Seismic - 135 deg.",
            "recommended_layout": "FreeFormVarying" if varying else "FixedNumber",
            "method": "rebar_universal_exec_v21",
            "varying": varying,
        }

    # 45-deg inward end returns (e.g. H5/H5a/H5b: 22.5+22.5 at ends)
    if len(bends) >= 6 and 18.0 <= bends[0] <= 27.0 and 18.0 <= bends[-1] <= 27.0:
        return {
            "shape_class": "U_BAR_45_RETURNS",
            "requires_hook_135": False,
            "hook_ends": 0,
            "recommended_style": "Standard",
            "recommended_hook": "None",
            "recommended_layout": "FixedNumber",
            "method": "rebar_universal_exec_v21",
            "varying": varying,
        }

    # Diagonal X-brace (HD*)
    if code.upper().startswith("HD"):
        return {
            "shape_class": "DIAGONAL_XBRACE",
            "requires_hook_135": False,
            "hook_ends": 0,
            "recommended_style": "Standard",
            "recommended_hook": "None",
            "recommended_layout": "FixedNumber_and_Varying",
            "method": "rebar_universal_exec_v21",
            "varying": varying,
        }

    # Cranked Z-bar (H6*)
    if code.upper().startswith("H6"):
        return {
            "shape_class": "CRANKED_Z_COVER_FLUSH",
            "requires_hook_135": False,
            "hook_ends": 0,
            "recommended_style": "Standard",
            "recommended_hook": "None",
            "recommended_layout": "FixedNumber",
            "method": "rebar_universal_exec_v21",
            "varying": varying,
        }

    # Haunch soffit / bent / L / U 90-deg
    if any(8.0 <= a <= 15.0 for a in bends):
        sc = "HAUNCH_SOFFIT_BENT"
    elif len(bends) == 2 and all(40.0 <= a <= 50.0 for a in bends):
        sc = "L_BAR_90"
    elif len(bends) == 4 and all(40.0 <= a <= 50.0 for a in bends):
        sc = "U_BAR_90"
    else:
        sc = "CUSTOM_BENT_DXF"

    return {
        "shape_class": sc,
        "requires_hook_135": False,
        "hook_ends": 0,
        "recommended_style": "Standard",
        "recommended_hook": "None",
        "recommended_layout": "FreeFormVarying" if varying else ("FixedNumber" if qty > 2 else "FixedNumber_or_Single"),
        "method": "rebar_universal_exec_v21",
        "varying": varying,
    }


def main():
    ap = argparse.ArgumentParser(description="Universal BBD DXF extractor -> SPEC_BBD.json")
    ap.add_argument("--dxf", required=True, help="Path to pierhead DXF")
    ap.add_argument("--bbs", required=True, help="Path to canonical bbs.json")
    ap.add_argument("--out", required=True, help="Output SPEC_BBD.json path")
    ap.add_argument("--groups", default=",".join(sorted(DEFAULT_SCOPE)), help="Comma-separated in-scope groups")
    args = ap.parse_args()

    scope = {g.strip() for g in args.groups.split(",") if g.strip()}
    bbs = json.loads(Path(args.bbs).read_text(encoding="utf-8"))
    rows = bbs.get("mark_rows") or bbs.get("marks") or []
    if isinstance(rows, dict):
        rows = list(rows.values())
    marks_bbs = {r["mark"]: r for r in rows if r.get("group") in scope}

    doc = ezdxf.readfile(args.dxf)
    msp = doc.modelspace()

    mark_labels = {}
    for e in msp:
        t = e.dxftype()
        if t in ("TEXT", "MTEXT"):
            txt = (e.dxf.text if t == "TEXT" else e.plain_text()).strip().replace("\n", " ")
            p = e.dxf.insert
            m = re.match(r"^\(([^)]+)\)", txt)
            if m:
                code = m.group(1).strip()
                if code in marks_bbs:
                    mark_labels.setdefault(code, []).append({"text": txt, "x": p.x, "y": p.y, "layer": e.dxf.layer})

    chosen = {}
    for code, lst in mark_labels.items():
        lst.sort(key=lambda r: -r["x"])
        chosen[code] = lst[0]

    if chosen:
        bx0 = min(v["x"] for v in chosen.values()) - 10.0
        bx1 = max(v["x"] for v in chosen.values()) + 15.0
    else:
        bx0, bx1 = -1e9, 1e9

    geom_items = []
    for e in msp:
        t = e.dxftype()
        lay = (e.dxf.layer or "")
        if lay.upper() in ("JDL", "BORDER", "KOP", "GRID", "DEFPOINTS"):
            continue
        if t == "LWPOLYLINE":
            pts = [(round(q[0], 4), round(q[1], 4)) for q in e.get_points("xy")]
            if not pts:
                continue
            xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            if max(xs) < bx0 or min(xs) > bx1 or (max(xs) - min(xs)) > 15 or (max(ys) - min(ys)) > 15:
                continue
            geom_items.append({"type": "POLY", "layer": lay, "closed": bool(e.closed), "pts": pts, "bbox": [min(xs), min(ys), max(xs), max(ys)]})
        elif t == "LINE":
            p1 = (round(e.dxf.start.x, 4), round(e.dxf.start.y, 4))
            p2 = (round(e.dxf.end.x, 4), round(e.dxf.end.y, 4))
            if max(p1[0], p2[0]) < bx0 or min(p1[0], p2[0]) > bx1 or abs(p1[0] - p2[0]) > 15 or abs(p1[1] - p2[1]) > 15:
                continue
            geom_items.append({"type": "LINE", "layer": lay, "closed": False, "pts": [p1, p2], "bbox": [min(p1[0], p2[0]), min(p1[1], p2[1]), max(p1[0], p2[0]), max(p1[1], p2[1])]})

    spec_marks = []
    n_135 = 0
    n_var = 0
    for code, row in marks_bbs.items():
        lbl = chosen.get(code)
        bends = []
        dirs = []
        n_pts = 0
        if lbl:
            lx, ly = lbl["x"], lbl["y"]
            cands = []
            for g in geom_items:
                gx0, gy0, gx1, gy1 = g["bbox"]
                dx = max(gx0 - lx, 0.0, lx - gx1)
                dy = max(gy0 - (ly + 0.5), 0.0, (ly + 0.5) - gy1)
                dist = math.hypot(dx, dy)
                if dist < 2.2:
                    cands.append((dist, g))
            cands.sort(key=lambda t: (0 if t[1]["layer"].upper() in ("TUL", "TULANGAN") else 1, t[0]))
            best = next(((d, g) for d, g in cands if g["type"] == "POLY" and len(g["pts"]) >= 2), cands[0] if cands else None)
            if best:
                _, g = best
                pts = g["pts"]
                n_pts = len(pts)
                segs = []
                for i in range(len(pts) - 1):
                    vx = pts[i + 1][0] - pts[i][0]; vy = pts[i + 1][1] - pts[i][1]
                    if math.hypot(vx, vy) > 1e-4:
                        segs.append((round(math.degrees(math.atan2(vy, vx)), 1), (vx, vy)))
                dirs = [s[0] for s in segs]
                bends = [norm_angle_deg(segs[i][1], segs[i + 1][1]) for i in range(len(segs) - 1)]

        cls = classify_bbd(code, row["group"], row, bends, n_pts)
        if cls["requires_hook_135"]:
            n_135 += 1
        if cls["varying"]:
            n_var += 1

        spec_marks.append({
            "mark": code,
            "group": row["group"],
            "dia": row["dia"],
            "qty": int(row["qty"]),
            "length_mm": float(row["length_mm"]),
            "recalc_weight_kg": float(row.get("recalc_weight_kg") or row.get("weight_kg") or 0.0),
            "dims": row.get("dims"),
            "bbd_bends_deg": bends,
            "bbd_dirs_deg": dirs,
            **cls,
        })

    out_obj = {
        "schema": "pier-spec-bbd/2.1",
        "dxf": str(args.dxf),
        "bbs": str(args.bbs),
        "summary": {
            "total_marks": len(spec_marks),
            "total_bars": sum(m["qty"] for m in spec_marks),
            "total_recalc_weight_kg": round(sum(m["recalc_weight_kg"] for m in spec_marks), 3),
            "marks_requiring_hook_135": n_135,
            "varying_marks": n_var,
        },
        "marks": spec_marks,
    }
    Path(args.out).write_text(json.dumps(out_obj, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"OK SPEC_BBD v2.1: {len(spec_marks)} marks, {out_obj['summary']['total_bars']} bars, {n_135} hook-135 marks, {n_var} varying marks -> {args.out}")


if __name__ == "__main__":
    main()
