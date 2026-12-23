#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pier rebar automation kit (local files only; never calls Revit).

Subcommands:
  extract-bbs   Extract the latest embedded BBS OLE workbook from a DXF and parse canonical rows.
  extract-dxf   Build the compact DXF cache with rebar/cache_dxf.py.
  init          One-shot pier bootstrap: bbs.json + bbs_source.xlsx + dxf_cache.json + barlist.json + config.
  audit         Compare a Revit model summary text against canonical BBS and write JSON/MD reports.
  compare-bbs   Compare two canonical BBS files (e.g. P73S reference vs next pier) to see what changed.
  summary       Print a short canonical BBS summary.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import re
import struct
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
REBAR_DIR = PROJECT_ROOT / "rebar"

SCOPE_GROUPS_DEFAULT = ["Pierhead", "TendonReinforcement", "Hairpin", "BurstingSteel"]
SECTION_TO_GROUP = {
    "Tulangan Pierhead Kantilever": "Pierhead",
    "Tulangan Perkuatan Tendon": "TendonReinforcement",
    "Tulangan Hairpin": "Hairpin",
    "Tulangan Bursting Steel": "BurstingSteel",
    "Tulangan Pedestal LRB": "PedestalLRB",
    "Tulangan Tapper Pierhead": "TapperPierhead",
}
STD_UNIT_WEIGHT = {
    "D10": 0.617,
    "D13": 1.042,
    "D16": 1.58,
    "D19": 2.22,
    "D22": 2.98,
    "D25": 3.85,
    "D29": 5.18,
    "D32": 6.31,
    "D36": 7.99,
}
DIM_COLS = list(range(5, 14))  # E..M = a..i (legacy default)
DIM_NAMES = list("abcdefghi")
OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")


def _section_to_group(section: str) -> str:
    if section in SECTION_TO_GROUP:
        return SECTION_TO_GROUP[section]
    low = section.lower()
    if "pedestal" in low:
        return "PedestalLRB"
    if "tapper" in low:
        return "TapperPierhead"
    if "pierhead" in low:
        return "Pierhead"
    if "tendon" in low:
        return "TendonReinforcement"
    if "hairpin" in low:
        return "Hairpin"
    if "bursting" in low:
        return "BurstingSteel"
    raw = section[len("tulangan"):].strip() if low.startswith("tulangan") else section
    return "".join(ch for ch in raw.title() if ch.isalnum()) or "Other"


def _detect_header_cols(ws: Any, r_from: int, r_to: int) -> Optional[Dict[str, Any]]:
    """Scan rows [r_from..r_to] for TOTAL LENGTH / UNIT WEIGHT / NUMBER / TOTAL WEIGHT / REMARKS & dim cols."""
    found: Dict[str, int] = {}
    dim_map: List[Tuple[int, str]] = []
    for r in range(max(1, r_from), min(ws.max_row, r_to) + 1):
        for c in range(1, min(ws.max_column, 25) + 1):
            v = ws.cell(r, c).value
            if not isinstance(v, str):
                continue
            up = " ".join(v.strip().upper().split())
            if not up:
                continue
            if ("TOTAL" in up and "LENGTH" in up) or up == "LENGTH":
                found["length"] = c
            elif "UNIT" in up and "WEIGHT" in up:
                found["unit"] = c
            elif up in ("NUMBER", "QTY", "JUMLAH", "NO. OF BARS", "NUMBER OF BARS") or (
                "NUMBER" in up and "BAR" in up
            ):
                found["qty"] = c
            elif "TOTAL" in up and "WEIGHT" in up:
                found["weight"] = c
            elif "REMARK" in up or "KET" in up:
                found["remarks"] = c
            elif len(up) == 1 and up.lower() in DIM_NAMES and c >= 5:
                dim_map.append((c, up.lower()))
    if all(k in found for k in ("length", "unit", "qty", "weight")):
        if not dim_map:
            n_dim = max(0, found["length"] - 5)
            dim_map = [(5 + i, DIM_NAMES[i]) for i in range(min(n_dim, len(DIM_NAMES)))]
        else:
            seen_d = {}
            for c, dn in dim_map:
                if dn not in seen_d:
                    seen_d[dn] = c
            dim_map = sorted([(c, dn) for dn, c in seen_d.items()])
        found["remarks"] = found.get("remarks", found["weight"] + 1)
        return {"cols": found, "dim_map": dim_map}
    return None


def _finalize_canonical(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    marks: Dict[str, Dict[str, Any]] = {}
    groups: Dict[str, Dict[str, Any]] = {}
    groups_recalc: Dict[str, float] = {}
    anomalies: List[Dict[str, Any]] = []
    recalc_total = 0.0
    for row in rows:
        dia_key = str(row.get("dia", "")).strip().upper()
        std_uw = STD_UNIT_WEIGHT.get(dia_key)
        recalc = (
            round(row["qty"] * row["length_mm"] / 1000.0 * std_uw, 4)
            if std_uw is not None
            else None
        )
        eff_recalc = recalc if recalc is not None else row["weight_kg"]
        recalc_total += eff_recalc
        groups_recalc[row["group"]] = groups_recalc.get(row["group"], 0.0) + eff_recalc
        if std_uw is not None and abs(row["unit_weight"] - std_uw) > 1e-6:
            anomalies.append({
                "mark": row["mark"],
                "group": row["group"],
                "type": "unit_weight_mismatch",
                "bbs_unit_weight": row["unit_weight"],
                "std_unit_weight": std_uw,
                "raw_weight_kg": row["weight_kg"],
                "recalc_weight_kg": recalc,
            })
        elif recalc is not None and abs(row["weight_kg"] - recalc) > max(0.05, 0.005 * recalc):
            anomalies.append({
                "mark": row["mark"],
                "group": row["group"],
                "type": "zero_weight" if row["weight_kg"] == 0 else "weight_mismatch",
                "raw_weight_kg": row["weight_kg"],
                "recalc_weight_kg": recalc,
            })
        marks[row["mark"]] = dict(row)
        g = groups.setdefault(
            row["group"],
            {"rows": 0, "marks": 0, "qty": 0, "weight_kg": 0.0, "total_length_m": 0.0},
        )
        g["rows"] += 1
        g["marks"] += 1
        g["qty"] += row["qty"]
        g["weight_kg"] += row["weight_kg"]
        g["total_length_m"] += row["length_mm"] * row["qty"] / 1000.0
    for g in groups.values():
        g["weight_kg"] = round(g["weight_kg"], 3)
        g["total_length_m"] = round(g["total_length_m"], 3)
    totals = {
        "rows": len(rows),
        "marks": len(marks),
        "qty": sum(r["qty"] for r in rows),
        "total_length_m": round(sum(r["length_mm"] * r["qty"] / 1000.0 for r in rows), 3),
        "weight_kg": round(sum(r["weight_kg"] for r in rows), 3),
    }
    recalc_total = round(recalc_total, 3)
    return {
        "schema": "pier-bbs/1",
        "mark_rows": rows,
        "marks": marks,
        "groups": groups,
        "totals": totals,
        "weight_audit": {
            "raw_weight_kg": totals["weight_kg"],
            "recalc_weight_kg": recalc_total,
            "diff_kg": round(totals["weight_kg"] - recalc_total, 3),
            "groups_recalc_kg": {k: round(v, 3) for k, v in groups_recalc.items()},
            "anomalies_count": len(anomalies),
            "anomalies": anomalies,
        },
    }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def _dump_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def _as_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    s = str(value).strip().replace(",", "")
    if not s or s in ("-", "–", "—"):
        return None
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _clean_cell(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (int, float, str, bool)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    return str(value)


def _parse_workbook(blob: bytes) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Parse a BBS .xlsx blob into (workbook_meta, canonical). Supports 6-dim, 9-dim, and shifted sections."""
    import openpyxl  # local import: only needed for extraction

    wb = openpyxl.load_workbook(io.BytesIO(blob), data_only=True)
    meta: Dict[str, Any] = {
        "format": "xlsx",
        "sheet_names": list(wb.sheetnames),
        "modified": str(wb.properties.modified) if wb.properties.modified else None,
        "created": str(wb.properties.created) if wb.properties.created else None,
        "creator": wb.properties.creator,
        "workbook_sha256": _sha256_bytes(blob),
        "workbook_bytes": len(blob),
    }

    default_layout = {
        "cols": {"length": 14, "unit": 15, "qty": 16, "weight": 17, "remarks": 18},
        "dim_map": list(zip(DIM_COLS, DIM_NAMES)),
    }

    candidates = [n for n in wb.sheetnames if "bbs" in n.lower()] + [n for n in wb.sheetnames if "bbs" not in n.lower()]
    chosen_ws = None
    chosen_rows: List[Dict[str, Any]] = []
    chosen_title = None
    for sheet_name in candidates:
        ws = wb[sheet_name]
        title = None
        for r in range(1, min(ws.max_row, 30) + 1):
            v = ws.cell(r, 2).value
            if isinstance(v, str) and v.strip().upper().startswith("BARLIST"):
                title = v.strip()
                break
        layout = _detect_header_cols(ws, 1, 20) or default_layout
        rows: List[Dict[str, Any]] = []
        section = None
        dup_counts: Dict[str, int] = {}
        for r in range(1, ws.max_row + 1):
            b = ws.cell(r, 2).value
            if b is None:
                continue
            s = str(b).strip()
            if not s:
                continue
            if s.upper().startswith("BARLIST"):
                sub_hdr = _detect_header_cols(ws, r, r + 8)
                if sub_hdr is not None:
                    layout = sub_hdr
                continue
            if s in ("No.", "NO.", "MARK", "BAR MARK") or s.lower().startswith("total"):
                continue
            if s.lower().startswith("tulangan"):
                section = s
                # Check if a sub-header immediately precedes or follows this section (e.g. shifted PedestalLRB)
                sub_hdr = _detect_header_cols(ws, max(1, r - 6), r)
                if sub_hdr is not None:
                    layout = sub_hdr
                continue
            if section is None:
                continue
            dia = ws.cell(r, 3).value
            if dia is None or not re.match(r"^[DdØø]?\s*\d+$", str(dia).strip()):
                continue
            cols = layout["cols"]
            length_num = _as_number(ws.cell(r, cols["length"]).value)
            unit_num = _as_number(ws.cell(r, cols["unit"]).value)
            qty_num = _as_number(ws.cell(r, cols["qty"]).value)
            weight_num = _as_number(ws.cell(r, cols["weight"]).value)
            rem_col = cols["remarks"]
            # Handle shifted PedestalLRB block (+1 col) if primary cols didn't parse
            if None in (qty_num, length_num, unit_num, weight_num):
                sh_len = _as_number(ws.cell(r, cols["length"] + 1).value)
                sh_uw = _as_number(ws.cell(r, cols["unit"] + 1).value)
                sh_qty = _as_number(ws.cell(r, cols["qty"] + 1).value)
                sh_wt = _as_number(ws.cell(r, cols["weight"] + 1).value)
                if None not in (sh_qty, sh_len, sh_uw, sh_wt):
                    length_num, unit_num, qty_num, weight_num = sh_len, sh_uw, sh_qty, sh_wt
                    rem_col = cols["remarks"] + 1
                else:
                    continue
            base_mark = s
            dup_counts[base_mark] = dup_counts.get(base_mark, 0) + 1
            mark = base_mark if dup_counts[base_mark] == 1 else "%s-%d" % (base_mark, dup_counts[base_mark])
            group = _section_to_group(section)
            dims = {dn: None for dn in DIM_NAMES}
            for c, dn in layout["dim_map"]:
                dims[dn] = _clean_cell(ws.cell(r, c).value)
            spacing_raw = _clean_cell(ws.cell(r, 4).value)
            rows.append({
                "row": r,
                "mark": mark,
                "source_mark": base_mark,
                "section": section,
                "group": group,
                "dia": str(dia).strip(),
                "spacing_raw": spacing_raw,
                "spacing_mm": _as_number(spacing_raw),
                "dims": dims,
                "length_mm": length_num,
                "unit_weight": unit_num,
                "qty": int(round(qty_num)),
                "weight_kg": weight_num,
                "remarks": _clean_cell(ws.cell(r, rem_col).value),
            })
        if rows:
            chosen_ws = sheet_name
            chosen_rows = rows
            chosen_title = title
            break

    if chosen_ws is None:
        raise ValueError("No BBS rows found in workbook")
    meta["sheet"] = chosen_ws
    meta["title"] = chosen_title
    return meta, _finalize_canonical(chosen_rows)


def _parse_emf_bbs(blob: bytes) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Parse an EMF metafile CONTENTS stream (EMR_EXTTEXTOUTA/W) into (meta, canonical)."""
    pos = blob.find(b" EMF")
    if pos < 40:
        raise ValueError("EMF header signature not found")
    start = pos - 40
    if struct.unpack_from("<I", blob, start)[0] != 1:
        raise ValueError("Invalid EMF header record type")
    off = start
    texts: List[Dict[str, Any]] = []
    while off + 8 <= len(blob):
        itype, nsize = struct.unpack_from("<II", blob, off)
        if nsize < 8 or off + nsize > len(blob):
            break
        if itype in (83, 84):  # EMR_EXTTEXTOUTA / W
            x, y, nchars, offstr, _fopts = struct.unpack_from("<iiIII", blob, off + 36)
            if itype == 84:
                s = blob[off + offstr: off + offstr + nchars * 2].decode("utf-16le", errors="replace")
            else:
                s = blob[off + offstr: off + offstr + nchars].decode("cp1252", errors="replace")
            s = s.strip()
            if s:
                texts.append({"x": x, "y": y, "text": s})
        off += nsize

    if not texts:
        raise ValueError("No text records in EMF")

    # Cluster texts into horizontal rows (y descending or ascending — detect by BARLIST/Tulangan)
    ts = sorted(texts, key=lambda t: (-t["y"], t["x"]))
    clustered: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    cy: Optional[int] = None
    for t in ts:
        if cy is None or abs(t["y"] - cy) <= 3:
            cur.append(t)
            if cy is None:
                cy = t["y"]
        else:
            clustered.append(sorted(cur, key=lambda z: z["x"]))
            cur = [t]
            cy = t["y"]
    if cur:
        clustered.append(sorted(cur, key=lambda z: z["x"]))

    # Detect header x positions and order (top-to-bottom in EMF may be ascending or descending y)
    title = None
    sec_headers: List[Tuple[int, str]] = []
    for r in clustered:
        line = " ".join(t["text"] for t in r)
        up = line.upper()
        if title is None and "BARLIST" in up:
            title = line
        if line.lower().startswith("tulangan"):
            sec_headers.append((r[0]["y"], line))

    # Determine if y increases downward (top has smaller y) or upward (top has larger y)
    barlist_y = next((r[0]["y"] for r in clustered if "BARLIST" in " ".join(t["text"] for t in r).upper()), None)
    data_ys = [r[0]["y"] for r in clustered if any(re.match(r"^D\d+$", t["text"]) for t in r)]
    if barlist_y is not None and data_ys:
        y_down = barlist_y < (sum(data_ys) / len(data_ys))
    else:
        y_down = False
    if y_down:
        clustered.reverse()

    # Auto-detect numeric column x centers from header keywords or data rows
    col_x: Dict[str, float] = {}
    for r in clustered:
        for t in r:
            up = t["text"].upper()
            if up in ("LENGTH", "TOTAL LENGTH", "PANJANG"):
                col_x["length"] = t["x"]
            elif up in ("UNIT", "UNIT WEIGHT", "KG/M"):
                col_x["unit"] = t["x"]
            elif up in ("NUMBER", "QTY", "JUMLAH"):
                col_x["qty"] = t["x"]
            elif up in ("WEIGHT", "TOTAL WEIGHT", "BERAT"):
                col_x["weight"] = t["x"]

    # Fallback: infer dia_x and the 4 trailing numeric columns (length, unit_weight, qty, weight)
    rows: List[Dict[str, Any]] = []
    dup_counts: Dict[str, int] = {}
    current_section = sec_headers[0][1] if sec_headers else "Tulangan Pierhead"
    for r_idx, r in enumerate(clustered, start=1):
        line = " ".join(t["text"] for t in r)
        if line.lower().startswith("tulangan"):
            current_section = line
            continue
        dia_item = next((t for t in r if re.match(r"^D\d+$", t["text"]) and t["x"] < 260), None)
        if dia_item is None:
            continue
        mark_items = [t for t in r if t["x"] < dia_item["x"] - 5]
        if not mark_items:
            continue
        base_mark = mark_items[0]["text"].strip()
        if base_mark.lower().startswith("total") or base_mark in ("No.", "NO."):
            continue
        right = [t for t in r if t["x"] > dia_item["x"] + 5]
        # Extract spacing if right next to dia (within 100 units)
        spacing_raw = None
        rest = right
        if right and (right[0]["x"] - dia_item["x"]) < 105:
            sp_txt = right[0]["text"].strip()
            if sp_txt in ("-", "–", "—") or _as_number(sp_txt) is not None:
                spacing_raw = sp_txt
                rest = right[1:]
        # Find numeric tokens on the right side for (length, unit_weight, qty, weight)
        # Remarks are non-numeric tokens to the right of weight
        num_tokens = [(i, t, _as_number(t["text"])) for i, t in enumerate(rest)]
        # Locate unit_weight token matching STD_UNIT_WEIGHT or plausible kg/m (0.3..10.0) followed by int qty and weight
        dia_key = dia_item["text"].strip().upper()
        std_uw = STD_UNIT_WEIGHT.get(dia_key)
        match_quad = None
        for i in range(len(num_tokens) - 4, -1, -1):
            _, t_len, v_len = num_tokens[i]
            _, t_uw, v_uw = num_tokens[i + 1]
            _, t_qty, v_qty = num_tokens[i + 2]
            _, t_wt, v_wt = num_tokens[i + 3]
            if None in (v_len, v_uw, v_qty, v_wt):
                continue
            if v_len < 50 or v_qty < 1 or abs(v_qty - round(v_qty)) > 1e-6:
                continue
            if std_uw is not None and abs(v_uw - std_uw) > 5.0:
                continue
            match_quad = (i, v_len, v_uw, int(round(v_qty)), v_wt)
            break
        if match_quad is None:
            continue
        q_idx, length_num, unit_num, qty_int, weight_num = match_quad
        dim_tokens = [t["text"] for t in rest[:q_idx]]
        rem_tokens = [t["text"] for t in rest[q_idx + 4:]]
        dup_counts[base_mark] = dup_counts.get(base_mark, 0) + 1
        mark = base_mark if dup_counts[base_mark] == 1 else "%s-%d" % (base_mark, dup_counts[base_mark])
        dims = {dn: (dim_tokens[i] if i < len(dim_tokens) else None) for i, dn in enumerate(DIM_NAMES)}
        rows.append({
            "row": r_idx,
            "mark": mark,
            "source_mark": base_mark,
            "section": current_section,
            "group": _section_to_group(current_section),
            "dia": dia_key,
            "spacing_raw": spacing_raw,
            "spacing_mm": _as_number(spacing_raw),
            "dims": dims,
            "length_mm": length_num,
            "unit_weight": unit_num,
            "qty": qty_int,
            "weight_kg": weight_num,
            "remarks": " ".join(rem_tokens).strip() or None,
        })

    if not rows:
        raise ValueError("No BBS rows parsed from EMF")
    meta = {
        "format": "emf",
        "sheet": "EMF_CONTENTS",
        "title": title,
        "modified": None,
        "created": None,
        "creator": None,
        "workbook_sha256": _sha256_bytes(blob),
        "workbook_bytes": len(blob),
    }
    return meta, _finalize_canonical(rows)


def extract_bbs_from_dxf(dxf_path: Path, frame: Optional[str] = None,
                         xlsx_out: Optional[Path] = None) -> Dict[str, Any]:
    import ezdxf
    import olefile

    dxf_path = dxf_path.resolve()
    if not dxf_path.exists():
        raise FileNotFoundError("DXF not found: %s" % dxf_path)
    doc = ezdxf.readfile(str(dxf_path))
    frames = list(doc.modelspace().query("OLE2FRAME"))
    candidates: List[Dict[str, Any]] = []
    for ent in frames:
        handle = str(ent.dxf.handle)
        try:
            raw = ent.binary_data()
        except Exception as exc:  # pragma: no cover - defensive
            candidates.append({"handle": handle, "error": "binary_data: %s" % exc})
            continue
        idx = raw.find(OLE_MAGIC)
        if idx < 0:
            candidates.append({"handle": handle, "error": "OLE signature not found", "bytes": len(raw)})
            continue
        try:
            ole = olefile.OleFileIO(io.BytesIO(raw[idx:]))
            try:
                package_path = None
                contents_path = None
                for entry in ole.listdir(streams=True, storages=False):
                    if entry and entry[-1].lower() == "package":
                        package_path = entry
                    elif entry and entry[-1].lower() == "contents":
                        contents_path = entry
                if package_path is not None:
                    blob = ole.openstream(package_path).read()
                    if not blob.startswith(b"PK\x03\x04"):
                        raise ValueError("Package stream is not an xlsx/zip")
                    meta, canon = _parse_workbook(blob)
                    is_xlsx = True
                elif contents_path is not None:
                    blob = ole.openstream(contents_path).read()
                    meta, canon = _parse_emf_bbs(blob)
                    is_xlsx = False
                else:
                    raise ValueError("Neither Package nor CONTENTS stream found")
            finally:
                try:
                    ole.close()
                except Exception:
                    pass
            mod = meta.get("modified") or ""
            candidates.append({
                "handle": handle,
                "ok": True,
                "is_xlsx": is_xlsx,
                "meta": meta,
                "canonical": canon,
                "blob": blob,
                "modified_sort": mod,
            })
        except Exception as exc:
            candidates.append({"handle": handle, "error": "%s: %s" % (type(exc).__name__, exc), "bytes": len(raw)})

    good = [c for c in candidates if c.get("ok")]
    if not good:
        raise RuntimeError("No readable embedded BBS OLE2FRAME found in %s; frames=%s" % (
            dxf_path, [{k: v for k, v in c.items() if k != "canonical"} for c in candidates]))
    if frame:
        selected = next((c for c in good if c["handle"].lower() == frame.lower()), None)
        if selected is None:
            raise RuntimeError("BBS frame %r not found; available=%s" % (
                frame, [c["handle"] for c in good]))
    else:
        # Prefer XLSX over EMF when both exist; latest workbook modified time; tie-break by row count.
        selected = sorted(good, key=lambda c: (
            1 if c.get("is_xlsx") else 0,
            c.get("modified_sort") or "",
            c["meta"].get("modified") or "",
            c["canonical"]["totals"]["rows"],
        ))[-1]

    canon = selected["canonical"]
    if xlsx_out is not None and selected.get("is_xlsx"):
        xlsx_out = Path(xlsx_out)
        xlsx_out.parent.mkdir(parents=True, exist_ok=True)
        xlsx_out.write_bytes(selected["blob"])

    canon["schema"] = "pier-bbs/1"
    canon["source"] = {
        "dxf": str(dxf_path),
        "dxf_bytes": dxf_path.stat().st_size,
        "dxf_sha256": _sha256_file(dxf_path),
        "extracted_utc": _utc_now(),
        "frame_handle": selected["handle"],
        "frame_format": selected["meta"].get("format", "xlsx"),
        "frame_modified": selected["meta"].get("modified"),
        "frame_created": selected["meta"].get("created"),
        "workbook_creator": selected["meta"].get("creator"),
        "workbook_sha256": selected["meta"]["workbook_sha256"],
        "workbook_bytes": selected["meta"]["workbook_bytes"],
        "sheet": selected["meta"].get("sheet"),
        "title": selected["meta"].get("title"),
        "all_frames": [
            {
                "handle": c["handle"],
                **({"ok": True, "format": c["meta"].get("format"), "modified": c["meta"].get("modified"),
                    "rows": c["canonical"]["totals"]["rows"]}
                   if c.get("ok") else {"ok": False, "error": c.get("error")}),
            }
            for c in candidates
        ],
    }
    return canon


def cmd_extract_bbs(args: argparse.Namespace) -> int:
    dxf = Path(args.dxf)
    canon = extract_bbs_from_dxf(dxf, frame=args.frame, xlsx_out=Path(args.xlsx_out) if args.xlsx_out else None)
    out = Path(args.out)
    _dump_json(out, canon)
    src = canon["source"]
    print(json.dumps({
        "tool": "extract-bbs",
        "out": str(out.resolve()),
        "frame": src["frame_handle"],
        "modified": src["frame_modified"],
        "sheet": src["sheet"],
        "totals": canon["totals"],
        "groups": canon["groups"],
        "all_frames": src["all_frames"],
    }, ensure_ascii=False, indent=2))
    return 0


def _build_dxf_cache(dxf: Path, out: Path, quiet: bool = True) -> Dict[str, Any]:
    if str(REBAR_DIR) not in sys.path:
        sys.path.insert(0, str(REBAR_DIR))
    import cache_dxf  # type: ignore
    _cache, timings = cache_dxf.build_cache(dxf, out, quiet=quiet)
    return timings


def cmd_extract_dxf(args: argparse.Namespace) -> int:
    dxf = Path(args.dxf)
    if not dxf.exists():
        print("ERROR: DXF not found: %s" % dxf, file=sys.stderr)
        return 2
    out = Path(args.out)
    timings = _build_dxf_cache(dxf, out, quiet=not args.verbose)
    print(json.dumps({
        "tool": "extract-dxf",
        "dxf": str(dxf.resolve()),
        "out": str(out.resolve()),
        "out_bytes": out.stat().st_size if out.exists() else None,
        "timings_ms": timings,
    }, ensure_ascii=False, indent=2))
    return 0


def _write_barlist_from_bbs(canon: Dict[str, Any], out: Path) -> None:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for row in canon["mark_rows"]:
        g = groups.setdefault(row["group"], [])
        g.append({
            "Mark": row["mark"],
            "SourceMark": row["source_mark"],
            "Quantity": row["qty"],
            "Group": row["group"],
            "Dia": row["dia"],
            "Length_mm": row["length_mm"],
        })
    _dump_json(out, {"pier_bbs_source": canon.get("source", {}), "RebarGroups": groups})


def _profile_template() -> Dict[str, Any]:
    return {
        "_comment": "Fill numeric profile from Revit host local geometry; see rebar/PROFILE in rebar_tools.py for P73.S example.",
        "name": None,
        "host_id": None,
        "x_min": None,
        "x_soffit_break": None,
        "x_tip": None,
        "x_top_nose": None,
        "z_bottom": None,
        "z_tip": None,
        "z_top": None,
        "soffit_run": None,
        "y_half": None,
        "cover": 50.0,
    }


def cmd_init(args: argparse.Namespace) -> int:
    dxf = Path(args.dxf).resolve()
    outdir = Path(args.outdir).resolve()
    guard_files = [outdir / "pier_config.json", outdir / "bbs.json", outdir / "barlist.json",
                   outdir / "dxf_cache.json", outdir / "profile.json"]
    already = any(p.exists() for p in guard_files)
    if already and not getattr(args, "force", False):
        print("ERROR: work folder already initialized or contains existing artifacts: %s (use --force to reinitialize; profile.json/manifests are preserved)" % outdir, file=sys.stderr)
        return 2
    old_config: Dict[str, Any] = {}
    if (outdir / "pier_config.json").exists():
        try:
            loaded = _load_json(outdir / "pier_config.json")
            if isinstance(loaded, dict):
                old_config = loaded
        except Exception:
            old_config = {}
    outdir.mkdir(parents=True, exist_ok=True)
    t0 = datetime.now(timezone.utc)
    bbs_path = outdir / "bbs.json"
    xlsx_path = outdir / "bbs_source.xlsx"
    cache_path = outdir / "dxf_cache.json"
    barlist_path = outdir / "barlist.json"
    config_path = outdir / "pier_config.json"
    profile_template_path = outdir / "profile.template.json"

    canon = extract_bbs_from_dxf(dxf, frame=args.frame, xlsx_out=xlsx_path)
    _dump_json(bbs_path, canon)
    _write_barlist_from_bbs(canon, barlist_path)
    timings = _build_dxf_cache(dxf, cache_path, quiet=True)
    config = {
        "schema": "pier-run-config/1",
        "pier": args.pier,
        "created_utc": t0.isoformat(timespec="seconds"),
        "input": {
            "dxf": str(dxf),
            "bbs_json": str(bbs_path),
            "bbs_xlsx": str(xlsx_path),
            "dxf_cache": str(cache_path),
            "barlist": str(barlist_path),
            "bbs_frame": canon["source"]["frame_handle"],
            "bbs_modified": canon["source"]["frame_modified"],
            "bbs_title": canon["source"]["title"],
        },
        "scope_groups": SCOPE_GROUPS_DEFAULT,
        "host": {
            "host_id": None,
            "family_name": None,
            "type_name": None,
            "family_document": None,
            "transform_origin_mm": None,
            "basisX": None,
            "basisY": None,
            "basisZ": None,
            "profile_json": None,
            "notes": "Run RebarAuto.DumpHostInfo(doc, hostId, outPath) for host identity/transform/bbox/params; derive profile geometry from host solid/DXF section then validate with rebar_tools.py validate --profile profile.json",
        },
        "revit": {
            "pid": None,
            "document_title": None,
            "units": "mm",
        },
        "template_reference": str((SCRIPT_DIR / "templates" / "P73S_reference.json").resolve()),
        "exceptions_json": old_config.get("exceptions_json"),
        "status": "INITIALIZED_NEEDS_HOST_PROFILE_AND_MANIFESTS",
    }
    if old_config:
        for carry in ("revit", "host", "scope_groups", "exceptions_json"):
            if carry in old_config and old_config.get(carry) is not None:
                config[carry] = old_config[carry]
    _dump_json(config_path, config)
    _dump_json(profile_template_path, _profile_template())
    summary = {
        "tool": "init",
        "pier": args.pier,
        "outdir": str(outdir),
        "bbs": {
            "frame": canon["source"]["frame_handle"],
            "modified": canon["source"]["frame_modified"],
            "sheet": canon["source"]["sheet"],
            "totals": canon["totals"],
            "groups": canon["groups"],
        },
        "dxf_cache_ms": timings,
        "files": [str(p) for p in (bbs_path, xlsx_path, cache_path, barlist_path, config_path, profile_template_path)],
        "next": [
            "Compare BBS: py automation\\pier_kit.py compare-bbs --ref automation\\templates\\P73S_bbs.json --new %s" % bbs_path,
            "Fill profile.json from actual host solid/DXF profile using RebarAuto.DumpHostInfo (transform/bbox/params) as cross-check; validate with --profile.",
            "Generate manifests with P73S recipe registry + changed dims/anchors.",
            "Validate manifests: py rebar\\rebar_tools.py validate <manifest> --profile profile.json",
            "Dry-run/commit via rvt-mcp modules rebar_poly_exec / rebar_manifest_exec.",
            "Dump model summary with RebarAuto.DumpModelSummary and run pier_kit.py audit.",
        ],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _parse_model_summary(path: Path) -> Dict[str, Dict[str, Any]]:
    model: Dict[str, Dict[str, Any]] = {}
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    for line in lines:
        line = line.strip()
        if not line or line.startswith("mark|"):
            continue
        parts = line.split("|")
        if len(parts) < 6:
            continue
        mark = parts[0].strip()
        try:
            model[mark] = {
                "elems": int(float(parts[1])),
                "qty": int(float(parts[2])),
                "total_len_mm": float(parts[3]),
                "avg_len_mm": float(parts[4]),
                "shapes": "|".join(parts[5:]).strip(),
            }
        except ValueError:
            continue
    return model


def _scope_rows(canon: Dict[str, Any], groups: Optional[Iterable[str]]) -> List[Dict[str, Any]]:
    gs = set(groups) if groups else None
    rows = canon.get("mark_rows", [])
    if gs is None:
        return [r for r in rows if r.get("group") in SCOPE_GROUPS_DEFAULT]
    return [r for r in rows if r.get("group") in gs]


def _load_exemptions(path: Optional[str]) -> Dict[str, str]:
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError("exemptions file not found: %s" % p)
    data = _load_json(p)
    if isinstance(data, dict) and "marks" in data and isinstance(data["marks"], dict):
        data = data["marks"]
    if not isinstance(data, dict):
        raise ValueError("exemptions JSON must be {mark: reason} or {'marks': {mark: reason}}")
    out = {}
    for k, v in data.items():
        if not isinstance(v, str) or not v.strip():
            raise ValueError("exemption reason for %r must be a non-empty string" % (k,))
        out[str(k)] = v.strip()
    return out


def cmd_audit(args: argparse.Namespace) -> int:
    bbs_path = Path(args.bbs).resolve()
    summary_path = Path(args.summary).resolve()
    canon = _load_json(bbs_path)
    model = _parse_model_summary(summary_path)
    groups = [g.strip() for g in args.groups.split(",") if g.strip()] if args.groups else None
    rows_bbs = _scope_rows(canon, groups)
    if not rows_bbs:
        print("ERROR: no BBS rows match scope groups %s (available groups: %s)" % (
            groups or SCOPE_GROUPS_DEFAULT, sorted((canon.get("groups") or {}).keys())), file=sys.stderr)
        return 2
    try:
        exemptions = _load_exemptions(args.exempt)
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    tol = float(args.tol)
    bbs_by_mark = {r["mark"]: r for r in rows_bbs}
    unknown_exemptions = sorted(set(exemptions) - set(bbs_by_mark))
    if unknown_exemptions:
        print("WARNING: exemption mark(s) not in BBS scope: %s" % ", ".join(unknown_exemptions), file=sys.stderr)

    out_rows = []
    for r in rows_bbs:
        mark = r["mark"]
        m = model.get(mark)
        if m is None:
            out_rows.append({
                "mark": mark, "group": r["group"], "dia": r["dia"],
                "qty": 0, "bbs_qty": r["qty"], "qty_ok": False,
                "avg_len_mm": None, "bbs_len_mm": r["length_mm"], "len_dev_pct": None,
                "model_weight_kg": 0.0, "bbs_weight_kg": r["weight_kg"], "weight_dev_pct": None,
                "shapes": "", "flag_qty": True, "flag_len": True, "flag_weight": True,
                "exempt_reason": exemptions.get(mark), "status": "MISSING",
            })
            continue
        len_dev = (m["avg_len_mm"] - r["length_mm"]) / r["length_mm"] * 100.0 if r["length_mm"] else 0.0
        model_weight = m["total_len_mm"] / 1000.0 * r["unit_weight"]
        w_dev = (model_weight - r["weight_kg"]) / r["weight_kg"] * 100.0 if r["weight_kg"] else 0.0
        qty_ok = (m["qty"] == r["qty"])
        flag_len = abs(len_dev) > tol
        flag_weight = abs(w_dev) > tol
        flag_qty = not qty_ok
        exempt_reason = exemptions.get(mark)
        if not (flag_len or flag_weight or flag_qty):
            status = "PASS"
        elif exempt_reason and not flag_qty:
            status = "EXEMPT"
        else:
            status = "FAIL"
        out_rows.append({
            "mark": mark, "group": r["group"], "dia": r["dia"],
            "qty": m["qty"], "bbs_qty": r["qty"], "qty_ok": qty_ok,
            "avg_len_mm": round(m["avg_len_mm"], 1), "bbs_len_mm": r["length_mm"],
            "len_dev_pct": round(len_dev, 2),
            "model_weight_kg": round(model_weight, 2), "bbs_weight_kg": r["weight_kg"],
            "weight_dev_pct": round(w_dev, 2), "shapes": m["shapes"],
            "flag_qty": flag_qty, "flag_len": flag_len, "flag_weight": flag_weight,
            "exempt_reason": exempt_reason, "status": status,
        })
    out_rows.sort(key=lambda x: (0 if x["status"] in ("FAIL", "MISSING") else 1,
                                 -abs(x["len_dev_pct"] or 0.0)))
    extra_model = sorted(k for k in model if k not in bbs_by_mark)
    missing_marks = [r["mark"] for r in out_rows if r["status"] == "MISSING"]
    qty_mismatch = [r["mark"] for r in out_rows if r["status"] != "MISSING" and not r["qty_ok"]]
    fail_len = [r["mark"] for r in out_rows if r["status"] != "MISSING" and r["flag_len"]]
    fail_weight = [r["mark"] for r in out_rows if r["status"] != "MISSING" and r["flag_weight"]]
    fail_final = [r["mark"] for r in out_rows if r["status"] in ("FAIL", "MISSING")]
    exempt_marks = [r["mark"] for r in out_rows if r["status"] == "EXEMPT"]
    total_model_weight = sum(r["model_weight_kg"] for r in out_rows)
    total_bbs_weight = sum(r["bbs_weight_kg"] for r in out_rows)
    result = {
        "schema": "pier-audit/1",
        "pier": args.pier,
        "generated_utc": _utc_now(),
        "tol_pct": tol,
        "bbs_source": canon.get("source", {}),
        "scope_groups": groups or SCOPE_GROUPS_DEFAULT,
        "marks": len(out_rows),
        "model_marks": len(model),
        "bbs_marks": len(bbs_by_mark),
        "missing": missing_marks,
        "extra_model_marks": extra_model,
        "qty_mismatch": qty_mismatch,
        "bars_model": sum(r["qty"] for r in out_rows),
        "bars_bbs": sum(r["bbs_qty"] for r in out_rows),
        "total_model_weight_kg": round(total_model_weight, 2),
        "total_bbs_weight_kg": round(total_bbs_weight, 2),
        "total_weight_dev_pct": round((total_model_weight - total_bbs_weight) / total_bbs_weight * 100.0, 2) if total_bbs_weight else 0.0,
        "fail_len": fail_len,
        "fail_weight": fail_weight,
        "exempt_marks": exempt_marks,
        "fail_final": fail_final,
        "exemption_reasons": {k: v for k, v in exemptions.items() if k in bbs_by_mark},
        "unknown_exemptions": unknown_exemptions,
        "status": "PASS" if not fail_final and not missing_marks and not qty_mismatch else ("PASS_WITH_EXEMPTIONS" if not fail_final and not missing_marks and not qty_mismatch and exempt_marks else "FAIL"),
        "rows": out_rows,
    }
    # If there are exemptions, override overall status properly.
    if not fail_final and not missing_marks and not qty_mismatch:
        result["status"] = "PASS_WITH_EXEMPTIONS" if exempt_marks else "PASS"
    else:
        result["status"] = "FAIL"

    outdir = Path(args.outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    top_prefix = args.prefix or ("audit_BBS_final_%s" % args.pier)
    json_path = outdir / (top_prefix + ".json")
    md_path = outdir / (top_prefix + ".md")
    _dump_json(json_path, result)

    L: List[str] = []
    L.append("# Audit Final BBS DXF vs Rebar Revit - Pierhead %s" % args.pier)
    L.append("")
    L.append("Mode: audit final otomatis (read-only terhadap model). Toleransi panjang/berat: +/-%.1f%%." % tol)
    src = canon.get("source", {})
    L.append("Referensi BBS: embedded OLE frame **%s** (%s; sheet %s; modified %s)." % (
        src.get("frame_handle"), src.get("title") or "", src.get("sheet"), src.get("frame_modified")))
    L.append("")
    L.append("## Ringkasan")
    L.append("- Mark model / BBS dalam scope: **%d / %d**; qty mismatch: **%s**; bar: **%d / %d**." % (
        0 if not out_rows else len([r for r in out_rows if r["status"] != "MISSING"]), len(out_rows),
        ", ".join(qty_mismatch) if qty_mismatch else "tidak ada",
        result["bars_model"], result["bars_bbs"]))
    L.append("- Missing mark: **%s**; extra mark di model (di luar scope): **%s**." % (
        ", ".join(missing_marks) if missing_marks else "tidak ada",
        ", ".join(extra_model) if extra_model else "tidak ada"))
    L.append("- Total berat model vs BBS: **%.2f kg vs %.2f kg -> %+.2f%%**." % (
        result["total_model_weight_kg"], result["total_bbs_weight_kg"], result["total_weight_dev_pct"]))
    L.append("- Mark di luar +/-%.1f%% (raw): panjang **%s**; berat **%s**." % (tol, ", ".join(fail_len) or "tidak ada", ", ".join(fail_weight) or "tidak ada"))
    L.append("- Exempt (dibiarkan dengan alasan): **%s**." % (", ".join(exempt_marks) if exempt_marks else "tidak ada"))
    L.append("- Mark FAIL final: **%s**; status keseluruhan: **%s**." % (", ".join(fail_final) or "tidak ada", result["status"]))
    if exemptions:
        L.append("")
        L.append("## Pengecualian (exempt)")
        for mk, reason in result["exemption_reasons"].items():
            L.append("- **%s**: %s" % (mk, reason))
    L.append("")
    L.append("## Tabel lengkap")
    L.append("| Mark | Grup | D | Qty / BBS | Panjang Revit (mm) | BBS (mm) | Dev panjang | Berat Revit (kg) | Berat BBS (kg) | Dev berat | Shape | Status |")
    L.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|")
    for r in out_rows:
        L.append("| %s | %s | %s | %d / %d | %s | %.1f | %s | %.2f | %.2f | %s | %s | %s |" % (
            r["mark"], r["group"], r["dia"], r["qty"], r["bbs_qty"],
            ("%.1f" % r["avg_len_mm"]) if r["avg_len_mm"] is not None else "-",
            r["bbs_len_mm"],
            ("%+.2f%%" % r["len_dev_pct"]) if r["len_dev_pct"] is not None else "-",
            r["model_weight_kg"], r["bbs_weight_kg"],
            ("%+.2f%%" % r["weight_dev_pct"]) if r["weight_dev_pct"] is not None else "-",
            r["shapes"] or "-", r["status"]))
    L.append("")
    L.append("## Catatan batasan")
    L.append("- Audit berbasis ringkasan model Revit (total cut length per mark x unit weight BBS); bukan hitung berat solid/fisik.")
    L.append("- Bentuk/tekukan dan clash 3D tidak diverifikasi oleh audit ini; gunakan manifest/preflight dan review visual.")
    L.append("- Model hanya disimpan setelah persetujuan user.")
    md_path.write_text("\n".join(L) + "\n", encoding="utf-8")
    print(json.dumps({
        "tool": "audit", "status": result["status"], "pier": args.pier,
        "marks": result["marks"], "bars_model": result["bars_model"], "bars_bbs": result["bars_bbs"],
        "weights_kg": [result["total_model_weight_kg"], result["total_bbs_weight_kg"], result["total_weight_dev_pct"]],
        "fail_len": fail_len, "fail_weight": fail_weight, "exempt": exempt_marks, "fail_final": fail_final,
        "json": str(json_path), "md": str(md_path),
    }, ensure_ascii=False, indent=2))
    return 0 if result["status"] in ("PASS", "PASS_WITH_EXEMPTIONS") else 1


def _canon_marks(canon: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    if isinstance(canon.get("marks"), dict):
        return canon["marks"]
    return {r["mark"]: r for r in canon.get("mark_rows", [])}


def cmd_compare_bbs(args: argparse.Namespace) -> int:
    ref = _load_json(Path(args.ref).resolve())
    new = _load_json(Path(args.new).resolve())
    groups = [g.strip() for g in args.groups.split(",") if g.strip()] if args.groups else None
    ref_rows = {r["mark"]: r for r in _scope_rows(ref, groups)}
    new_rows = {r["mark"]: r for r in _scope_rows(new, groups)}
    if not ref_rows or not new_rows:
        print("ERROR: compare-bbs found no rows in scope groups %s (ref=%d, new=%d; available new groups=%s)" % (
            groups or SCOPE_GROUPS_DEFAULT, len(ref_rows), len(new_rows),
            sorted((new.get("groups") or {}).keys())), file=sys.stderr)
        return 2
    all_marks = sorted(set(ref_rows) | set(new_rows), key=lambda m: (m not in ref_rows, m))
    changes = []
    for mk in all_marks:
        r0 = ref_rows.get(mk)
        r1 = new_rows.get(mk)
        if r0 is None:
            changes.append({"mark": mk, "status": "ADDED", "new": {k: r1.get(k) for k in ("group", "dia", "qty", "length_mm", "unit_weight", "dims")}})
            continue
        if r1 is None:
            changes.append({"mark": mk, "status": "REMOVED", "ref": {k: r0.get(k) for k in ("group", "dia", "qty", "length_mm", "unit_weight", "dims")}})
            continue
        diffs = {}
        for field in ("group", "dia", "qty", "length_mm", "unit_weight", "weight_kg", "spacing_mm"):
            if r0.get(field) != r1.get(field):
                diffs[field] = {"ref": r0.get(field), "new": r1.get(field)}
        dims_d = {}
        d0 = r0.get("dims") or {}
        d1 = r1.get("dims") or {}
        for dn in "abcdefghi":
            if d0.get(dn) != d1.get(dn):
                dims_d[dn] = {"ref": d0.get(dn), "new": d1.get(dn)}
        if dims_d:
            diffs["dims"] = dims_d
        changes.append({"mark": mk, "status": "CHANGED" if diffs else "SAME", "diffs": diffs})
    summary = {
        "added": [c["mark"] for c in changes if c["status"] == "ADDED"],
        "removed": [c["mark"] for c in changes if c["status"] == "REMOVED"],
        "changed": [c["mark"] for c in changes if c["status"] == "CHANGED"],
        "same": [c["mark"] for c in changes if c["status"] == "SAME"],
    }
    result = {
        "schema": "pier-bbs-compare/1",
        "generated_utc": _utc_now(),
        "ref": {"path": str(Path(args.ref).resolve()), "source": ref.get("source", {})},
        "new": {"path": str(Path(args.new).resolve()), "source": new.get("source", {})},
        "summary": {
            "ref_marks": len(ref_rows), "new_marks": len(new_rows),
            "same": len(summary["same"]), "changed": len(summary["changed"]),
            "added": len(summary["added"]), "removed": len(summary["removed"]),
        },
        "sets": summary,
        "changes": changes,
    }
    if args.out:
        _dump_json(Path(args.out).resolve(), result)
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    if args.md:
        L = ["# Perbandingan BBS: %s" % Path(args.ref).name,
             "", "Referensi: `%s`" % args.ref, "Baru: `%s`" % args.new, "",
             "- Mark berubah: **%d**; added: **%d**; removed: **%d**; sama: **%d**." % (
                 len(summary["changed"]), len(summary["added"]), len(summary["removed"]), len(summary["same"])),
             "", "## Mark berubah", "| Mark | Field | Ref | New |", "|---|---|---|---|"]
        for c in changes:
            if c["status"] not in ("CHANGED", "ADDED", "REMOVED"):
                continue
            if c["status"] != "CHANGED":
                L.append("| %s | %s | - | %s |" % (c["mark"], c["status"], json.dumps(list(c.values())[1], ensure_ascii=False)[:180]))
                continue
            for k, v in c["diffs"].items():
                if k == "dims":
                    for dn, dv in v.items():
                        L.append("| %s | dims.%s | %s | %s |" % (c["mark"], dn, dv["ref"], dv["new"]))
                else:
                    L.append("| %s | %s | %s | %s |" % (c["mark"], k, v["ref"], v["new"]))
        md_parent = Path(args.md).resolve().parent
        md_parent.mkdir(parents=True, exist_ok=True)
        Path(args.md).resolve().write_text("\n".join(L) + "\n", encoding="utf-8")
    # Print changed list (compact) for quick console review.
    for c in changes:
        if c["status"] in ("ADDED", "REMOVED"):
            print("  %-6s %s" % (c["status"], c["mark"]))
        elif c["status"] == "CHANGED":
            fields = []
            for k, v in c["diffs"].items():
                if k == "dims":
                    fields.extend("dim.%s %s->%s" % (dn, dv["ref"], dv["new"]) for dn, dv in v.items())
                else:
                    fields.append("%s %s->%s" % (k, v["ref"], v["new"]))
            print("  CHANGED %-6s %s" % (c["mark"], "; ".join(fields)))
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    canon = _load_json(Path(args.bbs).resolve())
    rows = _scope_rows(canon, None)
    if not rows:
        print("ERROR: no BBS rows match default scope groups %s (available groups: %s)" % (
            SCOPE_GROUPS_DEFAULT, sorted((canon.get("groups") or {}).keys())), file=sys.stderr)
        return 2
    print(json.dumps({
        "tool": "summary",
        "bbs": str(Path(args.bbs).resolve()),
        "source": canon.get("source", {}),
        "scope_marks": len(rows),
        "scope_qty": sum(r["qty"] for r in rows),
        "scope_groups": dict(sorted({g: sum(1 for r in rows if r["group"] == g) for g in {r["group"] for r in rows}}.items())),
        "all_totals": canon.get("totals", {}),
    }, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Pier rebar automation kit (local files only)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("extract-bbs", help="extract latest embedded BBS OLE from DXF")
    p.add_argument("dxf")
    p.add_argument("--out", required=True, help="canonical bbs.json output")
    p.add_argument("--frame", default=None, help="specific OLE2FRAME handle (default: latest modified)")
    p.add_argument("--xlsx-out", default=None, help="optional path to save selected embedded xlsx")
    p.set_defaults(func=cmd_extract_bbs)

    p = sub.add_parser("extract-dxf", help="build compact DXF cache via rebar/cache_dxf.py")
    p.add_argument("dxf")
    p.add_argument("--out", required=True)
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(func=cmd_extract_dxf)

    p = sub.add_parser("init", help="bootstrap one pier work folder from DXF")
    p.add_argument("--pier", required=True, help="pier label, e.g. P74 or P74.S")
    p.add_argument("--dxf", required=True)
    p.add_argument("--outdir", required=True)
    p.add_argument("--frame", default=None)
    p.add_argument("--force", action="store_true",
                   help="reinitialize an existing work folder (preserves pier_config revit/host blocks and existing profile/manifests)")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("audit", help="audit model summary vs canonical BBS")
    p.add_argument("--bbs", required=True)
    p.add_argument("--summary", required=True, help="Revit model summary text (mark|elems|qty|total_len_mm|avg_len_mm|shapes)")
    p.add_argument("--pier", required=True)
    p.add_argument("--outdir", required=True)
    p.add_argument("--prefix", default=None, help="output filename prefix (default audit_BBS_final_<pier>)")
    p.add_argument("--tol", type=float, default=3.0, help="length/weight tolerance percent (default 3.0)")
    p.add_argument("--groups", default=None, help="comma-separated BBS groups in scope (default 4 pier groups)")
    p.add_argument("--exempt", default=None, help="JSON {mark: reason} for intentional hook/BBS exemptions")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("compare-bbs", help="compare reference BBS vs new pier BBS")
    p.add_argument("--ref", required=True)
    p.add_argument("--new", required=True)
    p.add_argument("--out", default=None, help="optional changes JSON")
    p.add_argument("--md", default=None, help="optional changes Markdown")
    p.add_argument("--groups", default=None)
    p.set_defaults(func=cmd_compare_bbs)

    p = sub.add_parser("summary", help="short summary of canonical BBS")
    p.add_argument("--bbs", required=True)
    p.set_defaults(func=cmd_summary)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
