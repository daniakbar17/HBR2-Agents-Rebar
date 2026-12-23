#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Retarget P73S rebar manifest JSON files to another Revit model's IDs.

The manifest geometry schema (sets, points, marks, notes, styles, ...) is
model-independent, but element IDs stored in a manifest are model-specific:
``bar_type_id`` / ``bar_type_ids``, per-set and top-level hook ids
(``hook_135_seismic_id``, ``hook_type_id``, ``hook_start_type_id``,
``hook_end_type_id``), top-level ``hook_type_ids`` / ``hook_ids`` maps and
``host_id``.  This CLI maps those IDs through the *names* found in a
reference catalog and a new-model catalog:

    old id --(ref catalog)--> name --(new catalog)--> new id

IDs are remapped for every set ``bar_type_id``, every value of top-level
``bar_type_ids``, the four hook id keys at top level and per set, and values
of top-level ``hook_type_ids`` / ``hook_ids`` dicts.  Top-level ``host_id`` is
set to ``--host-id``.  Everything else is preserved verbatim.

If an old ID is not present in the reference catalog, it is accepted as a
pass-through only when it is already a valid ID in the new catalog (useful
for partially/fully retargeted manifests); otherwise it is reported as
unmapped and the run fails.  A mapped name that is absent from the new
catalog is also an error.

Behaviour:
- All-or-nothing writes: if ANY manifest has an unmapped/missing ID (or any
  catalog/read/write/collision error), NO output file is written and the exit
  code is 1.  Failed manifests never produce partial/bad output.
- Output files overwrite the input only if --out / --out-dir points at the
  exact same file as an input manifest; that case is refused.
- Output JSON is deterministic: UTF-8 (no BOM), 2-space indent, trailing LF.
- Dry-run/report is always printed to stdout as a JSON object; ``--dry-run``
  reports without writing anything.
- Exit code 0 only when every ID mapped and every referenced new bar type /
  hook type exists in the new catalog; exit 1 on processing errors; exit 2 on
  CLI usage errors.

Local files only; does not call Revit.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# Hook id keys accepted at top level and per set (see rebar/rebar_tools.py).
HOOK_ID_KEYS = (
    "hook_135_seismic_id",
    "hook_type_id",
    "hook_start_type_id",
    "hook_end_type_id",
)
# Top-level hook id maps {name: id} (e.g. manifest_P73S_SP.json).
HOOK_ID_MAP_KEYS = ("hook_type_ids", "hook_ids")

# Internal kind keys (also used as catalog section names minus plural nuance).
KIND_BAR = "bar_type"
KIND_HOOK = "hook_type"
CATALOG_SECTION = {KIND_BAR: "bar_types", KIND_HOOK: "hook_types"}


def _load_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def _is_pos_int(value: Any) -> bool:
    """True for positive JSON integers (bools excluded)."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _as_pos_int(value: Any) -> Optional[int]:
    """Return positive int, treating bool as invalid; numeric strings rejected."""
    if _is_pos_int(value):
        return int(value)
    return None


def _positive_int_arg(text: str) -> int:
    try:
        value = int(text, 10)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer (got %r)" % (text,))
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer (got %r)" % (text,))
    return value


def _norm_path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


# ---------------------------------------------------------------------------
# Catalog loading
# ---------------------------------------------------------------------------
def _index_catalog_section(entries: Any, section: str, role: str,
                           errors: List[str]) -> Tuple[Dict[int, str], Dict[str, int]]:
    """Build id->name and name->id maps for one catalog section."""
    id_to_name: Dict[int, str] = {}
    name_to_id: Dict[str, int] = {}
    if not isinstance(entries, list):
        errors.append("%s catalog: '%s' missing or not a JSON array" % (role, section))
        return id_to_name, name_to_id

    for i, entry in enumerate(entries):
        where = "%s catalog.%s[%d]" % (role, section, i)
        if not isinstance(entry, dict):
            errors.append("%s must be an object" % where)
            continue
        raw_id = entry.get("id")
        eid = _as_pos_int(raw_id)
        if eid is None:
            errors.append("%s.id must be a positive integer (got %r)" % (where, raw_id))
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            errors.append("%s.name must be a non-empty string (got %r)" % (where, name))
            continue
        if eid in id_to_name and id_to_name[eid] != name:
            errors.append("%s duplicate id %d for names %r and %r"
                          % (where, eid, id_to_name[eid], name))
            continue
        if name in name_to_id and name_to_id[name] != eid:
            errors.append("%s duplicate name %r for ids %d and %d"
                          % (where, name, name_to_id[name], eid))
            continue
        id_to_name[eid] = name
        name_to_id[name] = eid
    return id_to_name, name_to_id


def load_catalog_maps(path: Path, role: str,
                      errors: List[str]) -> Dict[str, Dict[str, Any]]:
    """Load a catalog JSON and return id/name maps for bar and hook types."""
    empty = {
        KIND_BAR: {"id_to_name": {}, "name_to_id": {}},
        KIND_HOOK: {"id_to_name": {}, "name_to_id": {}},
    }
    try:
        data = _load_json(path)
    except FileNotFoundError:
        errors.append("%s catalog not found: %s" % (role, path))
        return empty
    except Exception as exc:  # noqa: BLE001 - report parse/read failures
        errors.append("%s catalog cannot be parsed (%s): %s" % (role, path, exc))
        return empty
    if not isinstance(data, dict):
        errors.append("%s catalog root must be a JSON object: %s" % (role, path))
        return empty

    maps: Dict[str, Dict[str, Any]] = {}
    for kind in (KIND_BAR, KIND_HOOK):
        section = CATALOG_SECTION[kind]
        id_to_name, name_to_id = _index_catalog_section(
            data.get(section), section, role, errors)
        maps[kind] = {"id_to_name": id_to_name, "name_to_id": name_to_id}
    return maps


# ---------------------------------------------------------------------------
# Remapping
# ---------------------------------------------------------------------------
class RemapState:
    """Collects mappings, errors and aggregated unmapped/pass-through info."""

    def __init__(self, ref_maps: Dict[str, Dict[str, Any]],
                 new_maps: Dict[str, Dict[str, Any]]) -> None:
        self.ref = ref_maps
        self.new = new_maps
        self.errors: List[str] = []
        self._error_seen = set()
        self.bar_types: Dict[Tuple[int, int], Dict[str, Any]] = {}
        self.hook_types: Dict[Tuple[int, int], Dict[str, Any]] = {}
        self.unmapped: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        self.passthrough: Dict[Tuple[str, int], Dict[str, Any]] = {}

    def error(self, message: str) -> None:
        if message not in self._error_seen:
            self._error_seen.add(message)
            self.errors.append(message)

    def _record_unmapped(self, kind: str, raw: Any, reason: str,
                         name: Optional[str], field_loc: str) -> None:
        try:
            raw_key = json.dumps(raw, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            raw_key = repr(raw)
        key = (kind, raw_key, reason, name)
        agg = self.unmapped.get(key)
        if agg is None:
            agg = {
                "kind": kind,
                "value": raw,
                "reason": reason,
                "count": 0,
                "locations": [],
            }
            if name is not None:
                agg["name"] = name
            self.unmapped[key] = agg
        agg["count"] += 1
        if field_loc not in agg["locations"]:
            agg["locations"].append(field_loc)

    def resolve(self, kind: str, raw: Any, where: str, field_loc: str,
                role: str, mark: Optional[str] = None) -> Any:
        """Resolve one old element ID to its new-model ID.

        ``role`` is "set_bar" / "top_bar" for bar types and "hook" for hooks.
        Returns the new integer ID on success, or the original value when it
        could not be resolved (the error is recorded).
        """
        idv = _as_pos_int(raw)
        if idv is None:
            self.error("%s must be a positive integer id (got %r)" % (where, raw))
            self._record_unmapped(kind, raw, "invalid_id", None, field_loc)
            return raw

        ref_i2n = self.ref[kind]["id_to_name"]
        new_n2i = self.new[kind]["name_to_id"]
        new_i2n = self.new[kind]["id_to_name"]

        if idv in ref_i2n:
            name = ref_i2n[idv]
            if name not in new_n2i:
                self.error("%s=%d: %s %r is missing from the new catalog %s"
                           % (where, idv, kind, name, CATALOG_SECTION[kind]))
                self._record_unmapped(kind, idv, "name_not_in_new_catalog", name, field_loc)
                return idv
            new_id = new_n2i[name]
            if kind == KIND_BAR:
                agg = self.bar_types.get((idv, new_id))
                if agg is None:
                    agg = {
                        "from": idv,
                        "to": new_id,
                        "name": name,
                        "sets": 0,
                        "top_level_refs": 0,
                        "marks": [],
                    }
                    self.bar_types[(idv, new_id)] = agg
                if role == "set_bar":
                    agg["sets"] += 1
                    if mark is not None and mark not in agg["marks"]:
                        agg["marks"].append(mark)
                else:
                    agg["top_level_refs"] += 1
            else:
                agg = self.hook_types.get((idv, new_id))
                if agg is None:
                    agg = {
                        "from": idv,
                        "to": new_id,
                        "name": name,
                        "count": 0,
                        "locations": [],
                    }
                    self.hook_types[(idv, new_id)] = agg
                agg["count"] += 1
                if field_loc not in agg["locations"]:
                    agg["locations"].append(field_loc)
            return new_id

        # Old ID not in reference catalog: allow it only if it is already a
        # valid ID in the new catalog (pass-through; no name translation).
        if idv in new_i2n:
            name = new_i2n[idv]
            key = (kind, idv)
            agg = self.passthrough.get(key)
            if agg is None:
                agg = {
                    "kind": kind,
                    "id": idv,
                    "name": name,
                    "count": 0,
                    "locations": [],
                }
                self.passthrough[key] = agg
            agg["count"] += 1
            if field_loc not in agg["locations"]:
                agg["locations"].append(field_loc)
            return idv

        self.error("%s=%d not found in reference catalog %s and not a valid id in new catalog %s"
                   % (where, idv, CATALOG_SECTION[kind], CATALOG_SECTION[kind]))
        self._record_unmapped(kind, idv, "old_id_not_in_ref_catalog", None, field_loc)
        return idv


def _set_bar_count(s: Any) -> int:
    """Number of bars represented by one set (matches rebar_tools summary)."""
    if not isinstance(s, dict):
        return 0
    is_poly = ("points" in s and s.get("kind") is None)
    if is_poly:
        return 1
    count = s.get("count")
    if _is_pos_int(count):
        return int(count)
    return 0


def remap_manifest(manifest: Any, ref_maps: Dict[str, Dict[str, Any]],
                   new_maps: Dict[str, Dict[str, Any]], host_id: int
                   ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """Return (remapped_manifest_or_None, summary_dict).

    The input object is never mutated.  The returned manifest is None when
    any ID could not be resolved or the manifest structure is unusable.
    """
    st = RemapState(ref_maps, new_maps)
    old_host = manifest.get("host_id") if isinstance(manifest, dict) else None

    if not isinstance(manifest, dict):
        st.error("manifest root must be a JSON object")
        return None, {
            "status": "error",
            "sets": 0,
            "bars": 0,
            "mapped_bar_types": [],
            "hook_remaps": [],
            "host_id": {"from": None, "to": host_id},
            "unmapped_ids": [],
            "passthrough_ids": [],
            "errors": st.errors,
        }

    out = copy.deepcopy(manifest)

    # Top-level host: always retarget to the new host id.
    out["host_id"] = host_id

    sets_count = 0
    bars = 0
    sets = out.get("sets")
    if not isinstance(sets, list):
        st.error("manifest.sets missing or not a list")
    elif len(sets) == 0:
        st.error("manifest.sets must be a non-empty array")
    else:
        sets_count = len(sets)
        for i, s in enumerate(sets):
            if not isinstance(s, dict):
                st.error("sets[%d] must be an object" % i)
                continue
            bars += _set_bar_count(s)
            mark = s.get("mark") if isinstance(s.get("mark"), str) else None

            if "bar_type_id" not in s:
                st.error("sets[%d].bar_type_id missing" % i)
            else:
                s["bar_type_id"] = st.resolve(
                    KIND_BAR, s["bar_type_id"],
                    "sets[%d].bar_type_id" % i, "sets[].bar_type_id",
                    "set_bar", mark=mark)

            for hk in HOOK_ID_KEYS:
                if hk in s and s[hk] is not None:
                    s[hk] = st.resolve(
                        KIND_HOOK, s[hk],
                        "sets[%d].%s" % (i, hk), "sets[].%s" % hk, "hook")

    # Top-level bar_type_ids map {mark: id}: remap every value, keep keys.
    if "bar_type_ids" in out and out["bar_type_ids"] is not None:
        bt_map = out["bar_type_ids"]
        if not isinstance(bt_map, dict):
            st.error("top-level bar_type_ids must be an object {mark: id}")
        else:
            for mk in list(bt_map.keys()):
                bt_map[mk] = st.resolve(
                    KIND_BAR, bt_map[mk],
                    'bar_type_ids["%s"]' % mk, "bar_type_ids[]", "top_bar",
                    mark=mk if isinstance(mk, str) else None)

    # Top-level hook id scalars.
    for hk in HOOK_ID_KEYS:
        if hk in out and out[hk] is not None:
            out[hk] = st.resolve(KIND_HOOK, out[hk], hk, hk, "hook")

    # Top-level hook id maps {name: id}.
    for mk in HOOK_ID_MAP_KEYS:
        if mk in out and out[mk] is not None:
            hmap = out[mk]
            if not isinstance(hmap, dict):
                st.error("top-level %s must be an object {name: id}" % mk)
            else:
                for hk in list(hmap.keys()):
                    hmap[hk] = st.resolve(
                        KIND_HOOK, hmap[hk],
                        '%s["%s"]' % (mk, hk), "%s[]" % mk, "hook")

    summary = {
        "status": "error" if st.errors else "ok",
        "sets": sets_count,
        "bars": bars,
        "mapped_bar_types": list(st.bar_types.values()),
        "hook_remaps": list(st.hook_types.values()),
        "host_id": {"from": old_host, "to": host_id},
        "unmapped_ids": list(st.unmapped.values()),
        "passthrough_ids": list(st.passthrough.values()),
        "errors": list(st.errors),
    }
    return (None if st.errors else out), summary


# ---------------------------------------------------------------------------
# Output handling
# ---------------------------------------------------------------------------
def _serialize_manifest(manifest: Dict[str, Any]) -> bytes:
    """Deterministic UTF-8 JSON with 2-space indent and a single trailing LF."""
    text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    return text.encode("utf-8")


def _write_outputs(items: List[Tuple[Path, bytes]]) -> List[Path]:
    """Write all (target, bytes) pairs via temp files + atomic replace.

    Temp files for every target are fully written before any replace, so a
    serialization/disk error while staging leaves existing targets untouched.
    """
    staged: List[Tuple[Path, Path]] = []
    try:
        for target, data in items:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=".remap_tmp_", suffix=".json")
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            staged.append((tmp_path, target))
        written: List[Path] = []
        for tmp_path, target in staged:
            os.replace(str(tmp_path), str(target))
            written.append(target)
        return written
    except Exception:
        for tmp_path, _target in staged:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _manifest_entry(input_path: Path, output_path: Path,
                    host_id: int) -> Dict[str, Any]:
    return {
        "input": str(input_path),
        "output": str(output_path),
        "status": "error",
        "written": False,
        "skipped": False,
        "sets": 0,
        "bars": 0,
        "mapped_bar_types": [],
        "hook_remaps": [],
        "host_id": {"from": None, "to": host_id},
        "unmapped_ids": [],
        "passthrough_ids": [],
        "errors": [],
    }


def _process_manifest(manifest_path: Path, target_path: Path, host_id: int,
                      ref_maps: Dict[str, Dict[str, Any]],
                      new_maps: Dict[str, Dict[str, Any]]
                      ) -> Tuple[Dict[str, Any], Optional[bytes]]:
    entry = _manifest_entry(manifest_path, target_path, host_id)
    if not manifest_path.is_file():
        entry["errors"].append("manifest not found: %s" % manifest_path)
        return entry, None
    try:
        manifest = _load_json(manifest_path)
    except Exception as exc:  # noqa: BLE001 - report read/parse failure
        entry["errors"].append("cannot parse manifest JSON (%s): %s"
                               % (manifest_path, exc))
        return entry, None

    remapped, summary = remap_manifest(manifest, ref_maps, new_maps, host_id)
    entry.update(summary)
    if remapped is None:
        return entry, None
    try:
        payload = _serialize_manifest(remapped)
    except Exception as exc:  # noqa: BLE001 - non-serializable manifest
        entry["status"] = "error"
        entry["errors"].append("cannot serialize remapped manifest: %s" % exc)
        return entry, None
    return entry, payload


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Retarget P73S rebar manifest element IDs to a new Revit model.")
    ap.add_argument("--ref-catalog", required=True,
                    help="reference-model Revit rebar catalog JSON (e.g. reports/revit_rebar_catalog_P73S.json)")
    ap.add_argument("--new-catalog", required=True,
                    help="new-model Revit rebar catalog JSON (bar_types, hook_types, used_shapes)")
    ap.add_argument("--host-id", required=True, type=_positive_int_arg,
                    help="new host ElementId written to top-level host_id")
    grp = ap.add_mutually_exclusive_group(required=True)
    grp.add_argument("--out-dir",
                     help="directory for remapped manifests (same basename as each input)")
    grp.add_argument("--out",
                     help="output file path (only with exactly one manifest)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the remap report without writing any output file")
    ap.add_argument("manifests", nargs="+", help="manifest JSON path(s) to retarget")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    input_paths = [Path(m) for m in args.manifests]
    if args.out is not None:
        if len(input_paths) != 1:
            ap.error("--out requires exactly one manifest; use --out-dir for multiple manifests")
        out_path = Path(args.out)
        target_paths = [out_path]
    else:
        out_dir = Path(args.out_dir)
        target_paths = [out_dir / p.name for p in input_paths]

    # Resolve paths for deterministic, absolute reporting/IO.
    input_paths = [p.resolve() for p in input_paths]
    target_paths = [p.resolve() for p in target_paths]

    catalog_errors: List[str] = []
    ref_catalog_path = Path(args.ref_catalog).resolve()
    new_catalog_path = Path(args.new_catalog).resolve()
    ref_errors: List[str] = []
    new_errors: List[str] = []
    ref_maps = load_catalog_maps(ref_catalog_path, "reference", ref_errors)
    new_maps = load_catalog_maps(new_catalog_path, "new", new_errors)
    catalog_errors.extend(ref_errors)
    catalog_errors.extend(new_errors)

    entries: List[Dict[str, Any]] = []
    payloads: List[Optional[bytes]] = []
    if catalog_errors:
        # Still report requested manifests briefly; do not attempt remapping
        # with incomplete catalogs.
        for in_path, target_path in zip(input_paths, target_paths):
            entry = _manifest_entry(in_path, target_path, args.host_id)
            entry["errors"].append("catalog error; manifest not processed")
            entries.append(entry)
            payloads.append(None)
    else:
        for in_path, target_path in zip(input_paths, target_paths):
            entry, payload = _process_manifest(
                in_path, target_path, args.host_id, ref_maps, new_maps)
            entries.append(entry)
            payloads.append(payload)

    # Safety checks: never overwrite an input manifest; never map two inputs
    # to the same output path.
    global_errors: List[str] = []
    input_keys = {_norm_path_key(p): p for p in input_paths}
    seen_targets: Dict[str, int] = {}
    for idx, (in_path, target_path) in enumerate(zip(input_paths, target_paths)):
        entry = entries[idx]
        tkey = _norm_path_key(target_path)
        if tkey in input_keys:
            msg = "refusing to overwrite input manifest: %s" % target_path
            if msg not in global_errors:
                global_errors.append(msg)
            entry["errors"].append(msg)
            entry["status"] = "error"
        if tkey in seen_targets:
            other = seen_targets[tkey]
            msg = ("output path collision: inputs %s and %s both target %s"
                   % (input_paths[other], in_path, target_path))
            if msg not in global_errors:
                global_errors.append(msg)
            for j in (other, idx):
                if msg not in entries[j]["errors"]:
                    entries[j]["errors"].append(msg)
                entries[j]["status"] = "error"
        else:
            seen_targets[tkey] = idx

    all_manifests_ok = all(
        e["status"] == "ok" and p is not None for e, p in zip(entries, payloads))
    overall_ok = (not catalog_errors) and (not global_errors) and all_manifests_ok

    written_paths: List[Path] = []
    write_errors: List[str] = []
    if overall_ok and not args.dry_run:
        items = [(target, payload) for target, payload in zip(target_paths, payloads)
                 if payload is not None]
        try:
            written_paths = _write_outputs(items)
        except Exception as exc:  # noqa: BLE001 - report disk failures
            write_errors.append("cannot write outputs: %s" % exc)
            overall_ok = False
        else:
            written_keys = {_norm_path_key(p) for p in written_paths}
            for entry, target in zip(entries, target_paths):
                if _norm_path_key(target) in written_keys:
                    entry["written"] = True
    if not overall_ok:
        for entry in entries:
            entry["skipped"] = True
            entry["written"] = False

    report = {
        "tool": "remap_manifest_ids",
        "ok": bool(overall_ok),
        "dry_run": bool(args.dry_run),
        "ref_catalog": str(ref_catalog_path),
        "new_catalog": str(new_catalog_path),
        "new_host_id": args.host_id,
        "ref_catalog_counts": {
            "bar_types": len(ref_maps[KIND_BAR]["id_to_name"]),
            "hook_types": len(ref_maps[KIND_HOOK]["id_to_name"]),
        },
        "new_catalog_counts": {
            "bar_types": len(new_maps[KIND_BAR]["id_to_name"]),
            "hook_types": len(new_maps[KIND_HOOK]["id_to_name"]),
        },
        "errors": list(catalog_errors) + list(global_errors) + list(write_errors),
        "written_outputs": [str(p) for p in written_paths],
        "manifests": entries,
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    try:
        print(text)
    except UnicodeEncodeError:
        print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0 if overall_ok else 1


if __name__ == "__main__":
    sys.exit(main())
