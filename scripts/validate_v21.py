r"""Hard Automated QA Gate for Pierhead Rebar v2.1 (Anti-Single, Anti-Missing-135-Hook, Cover, Weight).

Workers (OpenCode/DeepSeek) MUST pass this gate with EXIT CODE 0 before reporting DONE.

Usage:
    py automation\validate_v21.py --spec "<SPEC_BBD.json>" --results "<B1_result.json>" "<B2_result.json>" ...
"""
import argparse
import json
import sys
from pathlib import Path


def main():
    ap = argparse.ArgumentParser(description="Hard QA Gate v2.1 for Pierhead Rebar read-back JSONs")
    ap.add_argument("--spec", required=True, help="Path to SPEC_BBD.json from extract_bbd_universal.py")
    ap.add_argument("--results", nargs="+", required=True, help="One or more RebarUniversalExec v2.1 result JSON files")
    ap.add_argument("--weight-tol-pct", type=float, default=2.0, help="Allowed weight deviation % (default 2.0)")
    ap.add_argument("--allow-partial", action="store_true", help="Validate only marks present in --results (per-batch gate)")
    args = ap.parse_args()

    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    spec_by_mark = {m["mark"]: m for m in spec["marks"]}

    # Merge read-back marks across all result files
    rb_by_mark = {}
    total_elems = 0
    total_bars = 0
    total_cover_viol = 0
    total_mass = 0.0
    total_errors = []

    for rp in args.results:
        d = json.loads(Path(rp).read_text(encoding="utf-8"))
        total_errors.extend(d.get("errors") or [])
        for m in d.get("marks") or []:
            mk = m["mark"]
            if mk not in rb_by_mark:
                rb_by_mark[mk] = {
                    "elems": 0, "qty": 0, "varying_elems": 0, "mass_kg": 0.0,
                    "cover_violations": 0, "min_cover_mm": 9999.0,
                    "layouts": set(), "hook_start": set(), "hook_end": set(),
                }
            rec = rb_by_mark[mk]
            rec["elems"] += int(m.get("elems", 0))
            rec["qty"] += int(m.get("qty", 0))
            rec["varying_elems"] += int(m.get("varying_elems", 0))
            rec["mass_kg"] += float(m.get("mass_kg", 0.0))
            rec["cover_violations"] += int(m.get("cover_violations", 0))
            rec["min_cover_mm"] = min(rec["min_cover_mm"], float(m.get("min_cover_mm", 9999.0)))
            rec["layouts"].update(m.get("layouts") or [])
            rec["hook_start"].update(m.get("hook_start") or [])
            rec["hook_end"].update(m.get("hook_end") or [])

    failures = []
    if total_errors:
        failures.append(f"EXEC_ERRORS: {len(total_errors)} errors in executor output: {total_errors[:3]}")

    checked_marks = sorted(rb_by_mark.keys()) if args.allow_partial else sorted(spec_by_mark.keys())
    bbs_mass_checked = 0.0

    for mk in checked_marks:
        sp = spec_by_mark.get(mk)
        rb = rb_by_mark.get(mk)
        if not sp:
            failures.append(f"UNKNOWN_MARK {mk}: present in Revit read-back but not in SPEC_BBD")
            continue
        if not rb:
            failures.append(f"MISSING_MARK {mk}: expected qty={sp['qty']}")
            continue

        total_elems += rb["elems"]
        total_bars += rb["qty"]
        total_cover_viol += rb["cover_violations"]
        total_mass += rb["mass_kg"]
        bbs_mass_checked += sp["recalc_weight_kg"]

        # 1. Exact Qty check
        if rb["qty"] != sp["qty"]:
            failures.append(f"QTY_MISMATCH {mk}: revit={rb['qty']} != bbs={sp['qty']}")

        # 2. Cover Violations check
        if rb["cover_violations"] > 0:
            failures.append(f"COVER_VIOL {mk}: violations={rb['cover_violations']} (min_cover={rb['min_cover_mm']:.2f} mm)")

        # 3. Anti-Single Massal check (for any mark with qty >= 3, elems MUST be strictly less than qty!)
        if sp["qty"] >= 3 and rb["elems"] >= rb["qty"]:
            failures.append(f"NO_REBAR_SET {mk}: elems={rb['elems']} == qty={rb['qty']} (all Single! Must use FixedNumber or FreeFormVarying)")

        # 4. Native Varying Set check (for varying marks with qty >= 3)
        if sp.get("varying") and sp["qty"] >= 3 and rb["varying_elems"] == 0:
            failures.append(f"NO_VARYING_SET {mk}: varying mark has varying_elems=0 (layouts={sorted(rb['layouts'])})")

        # 5. Mandatory Hook 135-deg check
        if sp.get("requires_hook_135"):
            all_hooks = rb["hook_start"] | rb["hook_end"]
            if not any("135" in h for h in all_hooks):
                failures.append(f"MISSING_HOOK_135 {mk}: expected 135-deg hook ({sp['recommended_hook']}), got start={sorted(rb['hook_start'])} end={sorted(rb['hook_end'])}")

    # 6. Global Weight Audit (+-2%)
    dev_pct = ((total_mass - bbs_mass_checked) / bbs_mass_checked * 100.0) if bbs_mass_checked > 0 else 0.0
    if abs(dev_pct) > args.weight_tol_pct:
        failures.append(f"WEIGHT_OUT_OF_TOL: revit={total_mass:.3f} kg vs bbs={bbs_mass_checked:.3f} kg ({dev_pct:+.2f}%, limit +-{args.weight_tol_pct}%)")

    # 7. Global Set Ratio check (elems must be <= 35% of bars)
    if total_bars >= 20 and total_elems > 0.35 * total_bars:
        failures.append(f"TOO_MANY_SINGLES: elems={total_elems} vs bars={total_bars} ({100.0*total_elems/total_bars:.1f}% > 35% limit)")

    print(f"=== VALIDATE v2.1 ({'PARTIAL/BATCH' if args.allow_partial else 'FULL'}) ===")
    print(f"Marks checked : {len(checked_marks)}")
    print(f"Elems / Bars  : {total_elems} elems / {total_bars} bars")
    print(f"Mass Revit/BBS: {total_mass:.3f} kg / {bbs_mass_checked:.3f} kg ({dev_pct:+.3f}%)")
    print(f"Cover Viol    : {total_cover_viol}")
    print(f"Failures      : {len(failures)}")
    for f in failures[:25]:
        print("  [FAIL]", f)
    if len(failures) > 25:
        print(f"  ... (+{len(failures) - 25} more)")

    if failures:
        print("VERDICT: FAIL")
        sys.exit(1)
    print("VERDICT: PASS")
    sys.exit(0)


if __name__ == "__main__":
    main()
