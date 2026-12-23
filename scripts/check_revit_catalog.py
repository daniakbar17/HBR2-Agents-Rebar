#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compatibility checker for Revit rebar catalogs (local files only, no Revit calls).

Compares a reference catalog (e.g. reports/revit_rebar_catalog_P73S.json) against
a catalog dumped from a new Revit document before generating/adapting manifests.

Matching is by NAME because Revit element IDs are model-specific:
  - bar_types  : missing/extra names + metric diffs on matched names
                 (diameters > 0.05 mm, raw mass per unit > 1e-6)
  - used_shapes: missing/extra names, ID diffs are informational only
  - hook_types : missing/extra names, ID diffs are informational only

Output JSON also contains suggested old-id -> new-id mapping tables for matched
names so manifests referencing P73.S IDs can be adapted to the new model.

Exit codes: 0 = PASS, 1 = FAIL, 2 = invalid input / usage error.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEMA = "revit-catalog-check/1"

# Tolerances requested for bar type metrics.
DIA_TOL_MM = 0.05
MASS_TOL_RAW = 1e-6

DIA_FIELDS = (
    "nominal_dia_mm",
    "bend_dia_mm",
    "hook_bend_dia_mm",
    "stirrup_bend_dia_mm",
)
MASS_FIELD = "mass_per_unit_raw"

AUTO_SHAPE_NAME_RE = re.compile(r"^Rebar Shape \d+$", re.IGNORECASE)

SECTIONS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (
        "bar_types",
        (
            "id",
            "name",
            "nominal_dia_mm",
            "bend_dia_mm",
            "hook_bend_dia_mm",
            "stirrup_bend_dia_mm",
            "mass_per_unit_raw",
        ),
    ),
    ("used_shapes", ("id", "name", "bars_used")),
    ("hook_types", ("id", "name")),
)


class CatalogError(ValueError):
    """Raised when an input catalog is missing required fields or malformed."""


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def load_catalog(path: Path) -> Dict[str, Any]:
    """Load and validate one catalog JSON file."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise CatalogError("file not found: %s" % path)
    except OSError as exc:
        raise CatalogError("cannot read %s: %s" % (path, exc))
    except json.JSONDecodeError as exc:
        raise CatalogError("invalid JSON in %s: %s" % (path, exc))
    except UnicodeDecodeError as exc:
        raise CatalogError("invalid text encoding in %s: %s" % (path, exc))
    validate_catalog(data, str(path))
    return data


def validate_catalog(data: Any, label: str) -> None:
    if not isinstance(data, dict):
        raise CatalogError("%s: top-level JSON must be an object" % label)
    for section, required in SECTIONS:
        rows = data.get(section)
        if not isinstance(rows, list):
            raise CatalogError("%s: '%s' must be a JSON array" % (label, section))
        seen_names: Dict[str, int] = {}
        for idx, row in enumerate(rows):
            where = "%s: %s[%d]" % (label, section, idx)
            if not isinstance(row, dict):
                raise CatalogError("%s: entry must be an object" % where)
            for key in required:
                if key not in row:
                    raise CatalogError("%s: missing required field '%s'" % (where, key))
            if not _is_id(row.get("id")):
                raise CatalogError("%s: 'id' must be an integer (got %r)" % (where, row.get("id")))
            name = row.get("name")
            if not isinstance(name, str) or not name.strip():
                raise CatalogError("%s: 'name' must be a non-empty string" % where)
            if name in seen_names:
                raise CatalogError(
                    "%s: duplicate name %r (first at index %d); names must be unique"
                    % (where, name, seen_names[name])
                )
            seen_names[name] = idx
            if section == "bar_types":
                for field in DIA_FIELDS + (MASS_FIELD,):
                    if not _is_number(row.get(field)):
                        raise CatalogError(
                            "%s: '%s' must be a finite number (got %r)"
                            % (where, field, row.get(field))
                        )
            elif section == "used_shapes":
                if not _is_number(row.get("bars_used")):
                    raise CatalogError(
                        "%s: 'bars_used' must be a finite number (got %r)"
                        % (where, row.get("bars_used"))
                    )


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _by_name(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {row["name"]: row for row in rows}


def _ordered_names(ref_map: Dict[str, Any], new_map: Dict[str, Any]) -> Tuple[List[str], List[str], List[str]]:
    ref_names = set(ref_map)
    new_names = set(new_map)
    matched = sorted(ref_names & new_names)
    missing = sorted(ref_names - new_names)
    extra = sorted(new_names - ref_names)
    return matched, missing, extra


def _id_map(matched: List[str], ref_map: Dict[str, Any], new_map: Dict[str, Any]) -> Dict[str, int]:
    """Old id (as JSON object key string) -> new id, for matched names only."""
    return {str(ref_map[name]["id"]): int(new_map[name]["id"]) for name in matched}


def _name_to_id(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    return {row["name"]: int(row["id"]) for row in rows}


def _compare_simple_section(
    section: str,
    ref_rows: List[Dict[str, Any]],
    new_rows: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
    """Compare a name-keyed section where only presence + ID changes matter."""
    ref_map = _by_name(ref_rows)
    new_map = _by_name(new_rows)
    matched, missing, extra = _ordered_names(ref_map, new_map)

    matched_rows: List[Dict[str, Any]] = []
    id_differences: List[Dict[str, Any]] = []
    for name in matched:
        ref_id = int(ref_map[name]["id"])
        new_id = int(new_map[name]["id"])
        id_changed = ref_id != new_id
        row = {
            "name": name,
            "ref_id": ref_id,
            "new_id": new_id,
            "id_changed": id_changed,
        }
        matched_rows.append(row)
        if id_changed:
            id_differences.append({"name": name, "ref_id": ref_id, "new_id": new_id})

    result = {
        "missing": missing,
        "extra": extra,
        "matched": matched_rows,
        "id_differences": id_differences,
    }
    summary = {
        "ref": len(ref_map),
        "new": len(new_map),
        "matched": len(matched_rows),
        "missing": len(missing),
        "extra": len(extra),
        "id_changed": len(id_differences),
    }
    return result, summary, matched


def _compare_bar_types(
    ref_rows: List[Dict[str, Any]], new_rows: List[Dict[str, Any]]
) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
    ref_map = _by_name(ref_rows)
    new_map = _by_name(new_rows)
    matched, missing, extra = _ordered_names(ref_map, new_map)

    matched_rows: List[Dict[str, Any]] = []
    id_differences: List[Dict[str, Any]] = []
    mismatches: List[Dict[str, Any]] = []

    for name in matched:
        r = ref_map[name]
        n = new_map[name]
        ref_id = int(r["id"])
        new_id = int(n["id"])
        id_changed = ref_id != new_id
        matched_rows.append(
            {
                "name": name,
                "ref_id": ref_id,
                "new_id": new_id,
                "id_changed": id_changed,
            }
        )
        if id_changed:
            id_differences.append({"name": name, "ref_id": ref_id, "new_id": new_id})

        for field in list(DIA_FIELDS) + [MASS_FIELD]:
            rv = float(r[field])
            nv = float(n[field])
            tol = MASS_TOL_RAW if field == MASS_FIELD else DIA_TOL_MM
            delta = nv - rv
            if not (abs(delta) <= tol):
                mismatches.append(
                    {
                        "name": name,
                        "ref_id": ref_id,
                        "new_id": new_id,
                        "field": field,
                        "ref": r[field],
                        "new": n[field],
                        "delta": delta,
                        "abs_delta": abs(delta),
                        "tolerance": tol,
                    }
                )

    result = {
        "missing": missing,
        "extra": extra,
        "matched": matched_rows,
        "mismatches": mismatches,
        "id_differences": id_differences,
    }
    summary = {
        "ref": len(ref_map),
        "new": len(new_map),
        "matched": len(matched_rows),
        "missing": len(missing),
        "extra": len(extra),
        "metric_mismatches": len(mismatches),
        "id_changed": len(id_differences),
    }
    return result, summary, matched


def _compare_used_shapes(
    ref_rows: List[Dict[str, Any]], new_rows: List[Dict[str, Any]]
) -> Tuple[Dict[str, Any], Dict[str, Any], List[str]]:
    ref_map = _by_name(ref_rows)
    new_map = _by_name(new_rows)
    matched, missing, extra = _ordered_names(ref_map, new_map)

    matched_rows: List[Dict[str, Any]] = []
    id_differences: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []

    for name in matched:
        r = ref_map[name]
        n = new_map[name]
        ref_id = int(r["id"])
        new_id = int(n["id"])
        id_changed = ref_id != new_id
        auto_named = bool(AUTO_SHAPE_NAME_RE.match(name))
        matched_rows.append(
            {
                "name": name,
                "ref_id": ref_id,
                "new_id": new_id,
                "id_changed": id_changed,
                "ref_bars_used": r["bars_used"],
                "new_bars_used": n["bars_used"],
                "auto_named": auto_named,
            }
        )
        if id_changed:
            id_differences.append({"name": name, "ref_id": ref_id, "new_id": new_id})
        if auto_named:
            warnings.append(
                {
                    "kind": "auto_named_shape",
                    "name": name,
                    "ref_id": ref_id,
                    "new_id": new_id,
                    "message": (
                        "Auto-named shape ('Rebar Shape N') may be renumbered or have a "
                        "different definition in the new model; name match is informational, "
                        "verify shape geometry before reusing manifests."
                    ),
                }
            )

    for name in extra:
        if AUTO_SHAPE_NAME_RE.match(name):
            warnings.append(
                {
                    "kind": "auto_named_extra_shape",
                    "name": name,
                    "new_id": int(new_map[name]["id"]),
                    "message": (
                        "Extra auto-named shape in new catalog may be a renumbered version "
                        "of a reference shape; check manually."
                    ),
                }
            )

    result = {
        "missing": missing,
        "extra": extra,
        "matched": matched_rows,
        "id_differences": id_differences,
        "warnings": warnings,
    }
    summary = {
        "ref": len(ref_map),
        "new": len(new_map),
        "matched": len(matched_rows),
        "missing": len(missing),
        "extra": len(extra),
        "id_changed": len(id_differences),
        "auto_named_matched": sum(1 for row in matched_rows if row["auto_named"]),
    }
    return result, summary, matched


def compare_catalogs(ref: Dict[str, Any], new: Dict[str, Any]) -> Dict[str, Any]:
    """Pure comparison of two validated catalog dicts (without path metadata)."""
    bar = _compare_bar_types(ref["bar_types"], new["bar_types"])
    shapes = _compare_used_shapes(ref["used_shapes"], new["used_shapes"])
    hooks = _compare_simple_section("hook_types", ref["hook_types"], new["hook_types"])

    bar_result, bar_summary, bar_matched = bar
    shape_result, shape_summary, shape_matched = shapes
    hook_result, hook_summary, hook_matched = hooks

    ref_bar_map = _by_name(ref["bar_types"])
    new_bar_map = _by_name(new["bar_types"])
    ref_shape_map = _by_name(ref["used_shapes"])
    new_shape_map = _by_name(new["used_shapes"])
    ref_hook_map = _by_name(ref["hook_types"])
    new_hook_map = _by_name(new["hook_types"])

    fail_reasons: List[str] = []
    if bar_result["missing"]:
        fail_reasons.append(
            "missing bar_types (%d): %s"
            % (len(bar_result["missing"]), ", ".join(bar_result["missing"]))
        )
    if bar_result["mismatches"]:
        fail_reasons.append(
            "bar_type metric mismatches (%d)" % len(bar_result["mismatches"])
        )
    if shape_result["missing"]:
        fail_reasons.append(
            "missing used_shapes (%d): %s"
            % (len(shape_result["missing"]), ", ".join(shape_result["missing"]))
        )
    if hook_result["missing"]:
        fail_reasons.append(
            "missing hook_types (%d): %s"
            % (len(hook_result["missing"]), ", ".join(hook_result["missing"]))
        )

    return {
        "status": "PASS" if not fail_reasons else "FAIL",
        "fail_reasons": fail_reasons,
        "summary": {
            "bar_types": bar_summary,
            "used_shapes": shape_summary,
            "hook_types": hook_summary,
        },
        "bar_types": bar_result,
        "used_shapes": shape_result,
        "hook_types": hook_result,
        "bar_type_id_map_old_to_new": _id_map(bar_matched, ref_bar_map, new_bar_map),
        "shape_id_map": _id_map(shape_matched, ref_shape_map, new_shape_map),
        "hook_type_id_map": _id_map(hook_matched, ref_hook_map, new_hook_map),
        "name_to_id_tables": {
            "ref": {
                "bar_types": _name_to_id(ref["bar_types"]),
                "used_shapes": _name_to_id(ref["used_shapes"]),
                "hook_types": _name_to_id(ref["hook_types"]),
            },
            "new": {
                "bar_types": _name_to_id(new["bar_types"]),
                "used_shapes": _name_to_id(new["used_shapes"]),
                "hook_types": _name_to_id(new["hook_types"]),
            },
        },
        "tolerances": {
            "diameter_mm": DIA_TOL_MM,
            "raw_mass_per_unit": MASS_TOL_RAW,
            "diameter_fields": list(DIA_FIELDS),
            "mass_field": MASS_FIELD,
        },
        "notes": [
            "bar_types/used_shapes/hook_types are matched by exact element name.",
            "Element IDs are model-specific; ID differences are informational only.",
            "used_shapes only covers shapes referenced by Rebar elements (bars_used = sum of Quantity).",
            "Auto-named shapes ('Rebar Shape N') may be renumbered in a new model; verify geometry.",
            "Extra items in the new catalog are informational and do not fail the check.",
        ],
    }


def build_report(
    ref_path: str, ref: Dict[str, Any], new_path: str, new: Dict[str, Any]
) -> Dict[str, Any]:
    result = compare_catalogs(ref, new)
    report: Dict[str, Any] = {
        "schema": SCHEMA,
        "generated_utc": _utc_now(),
        "ref": {
            "path": str(Path(ref_path).resolve()),
            "document_title": ref.get("document_title"),
            "generated_utc": ref.get("generated_utc"),
        },
        "new": {
            "path": str(Path(new_path).resolve()),
            "document_title": new.get("document_title"),
            "generated_utc": new.get("generated_utc"),
        },
    }
    report.update(result)
    return report


def format_summary(report: Dict[str, Any], out_path: Optional[str] = None) -> str:
    lines: List[str] = []
    lines.append("== Revit rebar catalog check ==")
    lines.append("Ref: %s (%s)" % (report["ref"]["path"], report["ref"].get("document_title") or "-"))
    lines.append("New: %s (%s)" % (report["new"]["path"], report["new"].get("document_title") or "-"))
    lines.append("Status: %s" % report["status"])

    bar = report["bar_types"]
    bs = report["summary"]["bar_types"]
    lines.append(
        "Bar types: ref=%(ref)d new=%(new)d matched=%(matched)d missing=%(missing)d "
        "extra=%(extra)d metric_mismatches=%(metric_mismatches)d id_changed=%(id_changed)d" % bs
    )
    if bar["missing"]:
        lines.append("  MISSING bar_types: %s" % ", ".join(bar["missing"]))
    if bar["extra"]:
        lines.append("  extra bar_types (info): %s" % ", ".join(bar["extra"]))
    for mm in bar["mismatches"]:
        lines.append(
            "  MISMATCH %s.%s: ref=%r new=%r delta=%+g (tol=%g)"
            % (mm["name"], mm["field"], mm["ref"], mm["new"], mm["delta"], mm["tolerance"])
        )

    shp = report["used_shapes"]
    ss = report["summary"]["used_shapes"]
    lines.append(
        "Used shapes: ref=%(ref)d new=%(new)d matched=%(matched)d missing=%(missing)d "
        "extra=%(extra)d id_changed=%(id_changed)d auto_named_matched=%(auto_named_matched)d" % ss
    )
    if shp["missing"]:
        lines.append("  MISSING used_shapes: %s" % ", ".join(shp["missing"]))
    if shp["extra"]:
        lines.append("  extra used_shapes (info): %s" % ", ".join(shp["extra"]))
    auto_named = [
        w["name"] for w in shp["warnings"] if w.get("kind") == "auto_named_shape"
    ]
    if auto_named:
        lines.append(
            "  NOTE auto-named shapes may be renumbered/different in the new model "
            "(verify geometry): %s" % ", ".join(auto_named)
        )
    for warn in shp["warnings"]:
        if warn.get("kind") != "auto_named_shape":
            lines.append("  WARN %s: %s" % (warn["name"], warn["message"]))

    hook = report["hook_types"]
    hs = report["summary"]["hook_types"]
    lines.append(
        "Hook types: ref=%(ref)d new=%(new)d matched=%(matched)d missing=%(missing)d "
        "extra=%(extra)d id_changed=%(id_changed)d" % hs
    )
    if hook["missing"]:
        lines.append("  MISSING hook_types: %s" % ", ".join(hook["missing"]))
    if hook["extra"]:
        lines.append("  extra hook_types (info): %s" % ", ".join(hook["extra"]))

    lines.append(
        "ID maps (matched names): bar_type_id_map_old_to_new=%d shape_id_map=%d hook_type_id_map=%d"
        % (
            len(report["bar_type_id_map_old_to_new"]),
            len(report["shape_id_map"]),
            len(report["hook_type_id_map"]),
        )
    )
    if report["fail_reasons"]:
        lines.append("Fail reasons:")
        for reason in report["fail_reasons"]:
            lines.append("  - %s" % reason)
    if out_path:
        lines.append("Report: %s" % str(Path(out_path).resolve()))
    return "\n".join(lines)


def _dump_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def run_check(ref_path: str, new_path: str, out_path: Optional[str] = None) -> Tuple[int, str, Dict[str, Any]]:
    ref = load_catalog(Path(ref_path))
    new = load_catalog(Path(new_path))
    report = build_report(ref_path, ref, new_path, new)
    if out_path:
        _dump_json(Path(out_path), report)
    rc = 0 if report["status"] == "PASS" else 1
    return rc, format_summary(report, out_path), report


def cmd_check(args: argparse.Namespace) -> int:
    try:
        rc, summary, _ = run_check(args.ref, args.new, args.out)
    except CatalogError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2
    print(summary)
    return rc


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=(
            "Check compatibility of a new Revit rebar catalog against a reference "
            "catalog (local JSON files only; never calls Revit)."
        )
    )
    ap.add_argument("--ref", required=True, help="reference catalog JSON (e.g. reports/revit_rebar_catalog_P73S.json)")
    ap.add_argument("--new", required=True, help="new model catalog JSON dumped from Revit")
    ap.add_argument("--out", default=None, help="optional report JSON path")
    ap.set_defaults(func=cmd_check)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
