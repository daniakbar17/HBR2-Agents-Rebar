// Universal Revit 2027 Pierhead Rebar Batch Executor & Read-Back Auditor (v2.1)
// Supports Native Rebar Sets, Native Varying Rebar Sets (CreateFreeForm), and 135-deg Hooks.
//   - kind = "curves"           : Rebar.CreateFromCurves + BarTerminationsData + optional ShapeDriven layout (FixedNumber / NumberWithSpacing)
//   - kind = "freeform_varying" : Rebar.CreateFreeForm(doc, bt, host, IList<IList<Curve>>, style) + hooks + SetTerminationPlaneNormalForBarIndex
//   - kind = "shape"            : Rebar.CreateFromRebarShape + ScaleToBox + optional layout + hook override
//   - hook_length_overrides     : optional per-RebarBarType hook length override (AutoCalcHookLengths=false + SetHookLength)
//   - commit = false            : Dry-run with full Set/Hook/XYZ/Mass/Cover read-back, then Transaction.RollBack()
//   - commit = true             : Commit + ScheduleMark + Comments + Partition + Unobscured in {3D} + full read-back JSON
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using Autodesk.Revit.DB;
using Autodesk.Revit.DB.Structure;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

public static class RebarUniversalExec
{
    private const double FT_PER_MM = 1.0 / 304.8;
    private const double MM_PER_FT = 304.8;

    private static XYZ L2W(Transform tr, double xMm, double yMm, double zMm)
    {
        return tr.Origin
            + tr.BasisX * (xMm * FT_PER_MM)
            + tr.BasisY * (yMm * FT_PER_MM)
            + tr.BasisZ * (zMm * FT_PER_MM);
    }

    private static XYZ DirL2W(Transform tr, double dx, double dy, double dz)
    {
        return (tr.BasisX * dx + tr.BasisY * dy + tr.BasisZ * dz).Normalize();
    }

    private static RebarStyle ParseStyle(string s)
    {
        return (!string.IsNullOrEmpty(s) && s.Equals("StirrupTie", StringComparison.OrdinalIgnoreCase))
            ? RebarStyle.StirrupTie : RebarStyle.Standard;
    }

    private static RebarTerminationOrientation ParseHookOrient(string s)
    {
        return (!string.IsNullOrEmpty(s) && s.Equals("Right", StringComparison.OrdinalIgnoreCase))
            ? RebarTerminationOrientation.Right : RebarTerminationOrientation.Left;
    }

    private static RebarHookType FindHook(List<RebarHookType> allHooks, string name, RebarStyle expectedStyle)
    {
        if (string.IsNullOrEmpty(name)) return null;
        string normTarget = name.Trim().TrimEnd('.').ToLowerInvariant();
        // Exact style match first (prevents Revit internal error when mixing Standard/StirrupTie)
        foreach (var h in allHooks)
        {
            if (h.Style == expectedStyle && h.Name.Trim().TrimEnd('.').ToLowerInvariant() == normTarget)
                return h;
        }
        // Substring fallback with strict style match
        foreach (var h in allHooks)
        {
            if (h.Style == expectedStyle && h.Name.ToLowerInvariant().Contains(normTarget))
                return h;
        }
        return null;
    }

    private static List<Solid> CollectSolids(Element elem)
    {
        var solids = new List<Solid>();
        var opt = new Options { DetailLevel = ViewDetailLevel.Fine, IncludeNonVisibleObjects = false };
        var ge = elem.get_Geometry(opt);
        if (ge == null) return solids;
        var stack = new Stack<GeometryElement>();
        stack.Push(ge);
        while (stack.Count > 0)
        {
            var cur = stack.Pop();
            foreach (GeometryObject obj in cur)
            {
                if (obj is Solid s && s.Volume > 1e-6) solids.Add(s);
                else if (obj is GeometryInstance gi)
                {
                    var ig = gi.GetInstanceGeometry();
                    if (ig != null) stack.Push(ig);
                }
            }
        }
        return solids;
    }

    private static double MinDistanceToFacesMm(XYZ worldPt, List<Face> faces)
    {
        double best = double.MaxValue;
        foreach (var f in faces)
        {
            try
            {
                var ir = f.Project(worldPt);
                if (ir != null && ir.Distance < best) best = ir.Distance;
            }
            catch { }
        }
        return best < double.MaxValue ? best * MM_PER_FT : 9999.0;
    }

    private static void ApplyShapeDrivenLayout(Rebar rb, JObject layout)
    {
        if (rb == null || layout == null) return;
        string rule = (layout.Value<string>("rule") ?? "").Trim();
        if (string.IsNullOrEmpty(rule) || rule.Equals("Single", StringComparison.OrdinalIgnoreCase)) return;

        int qty = layout.Value<int?>("qty") ?? 1;
        if (qty <= 1) return;
        bool onNormal = layout.Value<bool?>("bars_on_normal_side") ?? true;
        bool incFirst = layout.Value<bool?>("include_first") ?? true;
        bool incLast = layout.Value<bool?>("include_last") ?? true;
        var acc = rb.GetShapeDrivenAccessor();

        if (rule.Equals("FixedNumber", StringComparison.OrdinalIgnoreCase))
        {
            double arrLenMm = layout.Value<double>("array_len_mm");
            acc.SetLayoutAsFixedNumber(qty, arrLenMm * FT_PER_MM, onNormal, incFirst, incLast);
        }
        else if (rule.Equals("NumberWithSpacing", StringComparison.OrdinalIgnoreCase))
        {
            double spMm = layout.Value<double>("spacing_mm");
            acc.SetLayoutAsNumberWithSpacing(qty, spMm * FT_PER_MM, onNormal, incFirst, incLast);
        }
    }

    public static string Run(Document doc, string manifestPath)
    {
        var inv = CultureInfo.InvariantCulture;
        var root = JObject.Parse(File.ReadAllText(manifestPath, Encoding.UTF8));
        long hostIdLong = root.Value<long>("host_id");
        bool commit = root.Value<bool?>("commit") ?? false;
        string partition = root.Value<string>("partition") ?? "";
        string outPath = root.Value<string>("out_path") ?? (manifestPath + ".result.json");
        double minCoverReq = root.Value<double?>("min_cover_mm") ?? 50.0;
        bool checkCover = root.Value<bool?>("check_cover") ?? true;

        var host = doc.GetElement(new ElementId(hostIdLong)) as FamilyInstance;
        if (host == null) return "ERROR: host not found id=" + hostIdLong;
        Transform tr = host.GetTransform();
        Transform trInv = tr.Inverse;

        var barTypes = new FilteredElementCollector(doc).OfClass(typeof(RebarBarType)).Cast<RebarBarType>()
            .GroupBy(b => b.Name).ToDictionary(g => g.Key, g => g.First());
        var shapes = new FilteredElementCollector(doc).OfClass(typeof(RebarShape)).Cast<RebarShape>()
            .GroupBy(s => s.Name).ToDictionary(g => g.Key, g => g.First());
        var allHooks = new FilteredElementCollector(doc).OfClass(typeof(RebarHookType)).Cast<RebarHookType>().ToList();
        var hooksById = allHooks.ToDictionary(h => h.Id.Value, h => h.Name);

        View3D view3d = null;
        long? v3Id = root.Value<long?>("view3d_id");
        if (v3Id.HasValue) view3d = doc.GetElement(new ElementId(v3Id.Value)) as View3D;
        if (view3d == null)
        {
            view3d = new FilteredElementCollector(doc).OfClass(typeof(View3D)).Cast<View3D>()
                .FirstOrDefault(v => !v.IsTemplate && v.Name == "{3D}");
        }

        var faces = new List<Face>();
        if (checkCover)
        {
            foreach (var s in CollectSolids(host))
                foreach (Face f in s.Faces) faces.Add(f);
        }

        var barsArr = (JArray)root["bars"];
        var created = new List<Rebar>();
        var errors = new List<string>();
        var sb = new StringBuilder();

        using (var tx = new Transaction(doc, commit ? "RebarUniversalExec Commit" : "RebarUniversalExec DryRun"))
        {
            tx.Start();
            try
            {
                // Optional per-BarType hook length overrides (e.g. D19 Stirrup 135 deg -> 130/150/180 mm)
                if (root["hook_length_overrides"] is JArray ovArr)
                {
                    foreach (JObject ov in ovArr)
                    {
                        string btName = ov.Value<string>("bar_type") ?? "";
                        string hkName = ov.Value<string>("hook_type") ?? "";
                        var st = ParseStyle(ov.Value<string>("style"));
                        double lenMm = ov.Value<double>("length_mm");
                        if (!barTypes.TryGetValue(btName, out var bt))
                        {
                            errors.Add("hook_override missing BarType: " + btName);
                            continue;
                        }
                        var hk = FindHook(allHooks, hkName, st);
                        if (hk == null)
                        {
                            errors.Add("hook_override missing HookType: " + hkName + " (" + st + ")");
                            continue;
                        }
                        bt.SetAutoCalcHookLengths(hk.Id, false);
                        bt.SetHookLength(hk.Id, lenMm * FT_PER_MM);
                    }
                }

                int idx = 0;
                foreach (JObject b in barsArr)
                {
                    idx++;
                    string kind = (b.Value<string>("kind") ?? "curves").ToLowerInvariant();
                    string mark = b.Value<string>("mark") ?? "";
                    string btName = b.Value<string>("bar_type") ?? "";
                    string comments = b.Value<string>("comments") ?? "Pierhead";
                    if (!barTypes.TryGetValue(btName, out var bt))
                    {
                        errors.Add("#" + idx + " (" + mark + ") missing BarType: " + btName);
                        continue;
                    }

                    var style = ParseStyle(b.Value<string>("style"));
                    Rebar rb = null;

                    if (kind == "curves")
                    {
                        var ptsArr = (JArray)b["pts_mm"];
                        var wpts = new List<XYZ>();
                        foreach (JArray p in ptsArr)
                            wpts.Add(L2W(tr, p[0].Value<double>(), p[1].Value<double>(), p[2].Value<double>()));
                        var curves = new List<Curve>();
                        for (int i = 0; i < wpts.Count - 1; i++)
                        {
                            if (wpts[i].DistanceTo(wpts[i + 1]) > 1e-4)
                                curves.Add(Line.CreateBound(wpts[i], wpts[i + 1]));
                        }
                        if (curves.Count == 0) { errors.Add("#" + idx + " (" + mark + ") zero curves"); continue; }

                        XYZ norm;
                        var nTok = b["normal"];
                        if (nTok != null && nTok.Type == JTokenType.Array)
                        {
                            var na = (JArray)nTok;
                            norm = DirL2W(tr, na[0].Value<double>(), na[1].Value<double>(), na[2].Value<double>());
                        }
                        else
                        {
                            norm = null;
                            XYZ d0 = (curves[0].GetEndPoint(1) - curves[0].GetEndPoint(0)).Normalize();
                            for (int k = 1; k < curves.Count; k++)
                            {
                                XYZ dk = (curves[k].GetEndPoint(1) - curves[k].GetEndPoint(0)).Normalize();
                                XYZ cr = d0.CrossProduct(dk);
                                if (cr.GetLength() > 1e-4) { norm = cr.Normalize(); break; }
                            }
                            if (norm == null)
                                norm = Math.Abs(d0.DotProduct(tr.BasisZ)) < 0.9 ? tr.BasisZ : tr.BasisX;
                        }

                        bool useExist = b.Value<bool?>("use_existing_shape") ?? true;
                        bool createNew = b.Value<bool?>("create_new_shape") ?? true;

                        var td = new BarTerminationsData(doc);
                        string hkStart = b.Value<string>("hook_start");
                        string hkEnd = b.Value<string>("hook_end");
                        if (!string.IsNullOrEmpty(hkStart))
                        {
                            var hs = FindHook(allHooks, hkStart, style);
                            if (hs == null) errors.Add("#" + idx + " (" + mark + ") missing hook_start: " + hkStart + " (" + style + ")");
                            else
                            {
                                td.HookTypeIdAtStart = hs.Id;
                                td.TerminationOrientationAtStart = ParseHookOrient(b.Value<string>("hook_orient_start"));
                            }
                        }
                        if (!string.IsNullOrEmpty(hkEnd))
                        {
                            var he = FindHook(allHooks, hkEnd, style);
                            if (he == null) errors.Add("#" + idx + " (" + mark + ") missing hook_end: " + hkEnd + " (" + style + ")");
                            else
                            {
                                td.HookTypeIdAtEnd = he.Id;
                                td.TerminationOrientationAtEnd = ParseHookOrient(b.Value<string>("hook_orient_end"));
                            }
                        }

                        rb = Rebar.CreateFromCurves(doc, style, bt, host, norm, curves, td, useExist, createNew);
                        if (rb != null)
                        {
                            if (b["layout"] is JObject layoutObj)
                                ApplyShapeDrivenLayout(rb, layoutObj);
                            double? rot0 = b.Value<double?>("hook_rot_start_deg");
                            double? rot1 = b.Value<double?>("hook_rot_end_deg");
                            if (rot0.HasValue) rb.SetTerminationRotationAngle(0, rot0.Value * Math.PI / 180.0);
                            if (rot1.HasValue) rb.SetTerminationRotationAngle(1, rot1.Value * Math.PI / 180.0);
                        }
                    }
                    else if (kind == "freeform_varying")
                    {
                        var barCurvesArr = (JArray)b["bar_curves_mm"];
                        var curvesList = new List<IList<Curve>>();
                        foreach (JArray barPts in barCurvesArr)
                        {
                            var wpts = new List<XYZ>();
                            foreach (JArray p in barPts)
                                wpts.Add(L2W(tr, p[0].Value<double>(), p[1].Value<double>(), p[2].Value<double>()));
                            var segs = new List<Curve>();
                            for (int i = 0; i < wpts.Count - 1; i++)
                            {
                                if (wpts[i].DistanceTo(wpts[i + 1]) > 1e-4)
                                    segs.Add(Line.CreateBound(wpts[i], wpts[i + 1]));
                            }
                            if (segs.Count > 0) curvesList.Add(segs);
                        }
                        if (curvesList.Count == 0) { errors.Add("#" + idx + " (" + mark + ") zero freeform bars"); continue; }

                        var ffRes = Rebar.CreateFreeForm(doc, bt, host, curvesList, style);
                        rb = ffRes != null ? ffRes.Rebar : null;
                        if (rb != null)
                        {
                            string hkStart = b.Value<string>("hook_start");
                            string hkEnd = b.Value<string>("hook_end");
                            if (!string.IsNullOrEmpty(hkStart))
                            {
                                var hs = FindHook(allHooks, hkStart, style);
                                if (hs == null) errors.Add("#" + idx + " (" + mark + ") missing hook_start: " + hkStart);
                                else
                                {
                                    rb.SetHookTypeId(0, hs.Id);
                                    rb.SetTerminationOrientation(0, ParseHookOrient(b.Value<string>("hook_orient_start")));
                                }
                            }
                            if (!string.IsNullOrEmpty(hkEnd))
                            {
                                var he = FindHook(allHooks, hkEnd, style);
                                if (he == null) errors.Add("#" + idx + " (" + mark + ") missing hook_end: " + hkEnd);
                                else
                                {
                                    rb.SetHookTypeId(1, he.Id);
                                    rb.SetTerminationOrientation(1, ParseHookOrient(b.Value<string>("hook_orient_end")));
                                }
                            }

                            var nTok = b["termination_normal"];
                            if (nTok != null && nTok.Type == JTokenType.Array)
                            {
                                var na = (JArray)nTok;
                                XYZ termNorm = DirL2W(tr, na[0].Value<double>(), na[1].Value<double>(), na[2].Value<double>());
                                var ffa = rb.GetFreeFormAccessor();
                                for (int bi = 0; bi < curvesList.Count; bi++)
                                {
                                    if (!string.IsNullOrEmpty(hkStart)) ffa.SetTerminationPlaneNormalForBarIndex(0, bi, termNorm);
                                    if (!string.IsNullOrEmpty(hkEnd)) ffa.SetTerminationPlaneNormalForBarIndex(1, bi, termNorm);
                                }
                            }
                        }
                    }
                    else if (kind == "shape")
                    {
                        string shName = b.Value<string>("shape_name") ?? "M_00";
                        if (!shapes.TryGetValue(shName, out var sh))
                        {
                            errors.Add("#" + idx + " (" + mark + ") missing RebarShape: " + shName);
                            continue;
                        }
                        var oArr = (JArray)b["origin_mm"];
                        var xArr = (JArray)b["x_vec_mm"];
                        var yArr = (JArray)b["y_vec_mm"];
                        XYZ origin = L2W(tr, oArr[0].Value<double>(), oArr[1].Value<double>(), oArr[2].Value<double>());
                        XYZ xVec = tr.BasisX * (xArr[0].Value<double>() * FT_PER_MM)
                                 + tr.BasisY * (xArr[1].Value<double>() * FT_PER_MM)
                                 + tr.BasisZ * (xArr[2].Value<double>() * FT_PER_MM);
                        XYZ yVec = tr.BasisX * (yArr[0].Value<double>() * FT_PER_MM)
                                 + tr.BasisY * (yArr[1].Value<double>() * FT_PER_MM)
                                 + tr.BasisZ * (yArr[2].Value<double>() * FT_PER_MM);
                        rb = Rebar.CreateFromRebarShape(doc, sh, bt, host, origin, xVec, yVec);
                        if (rb != null)
                        {
                            rb.GetShapeDrivenAccessor().ScaleToBox(origin, xVec, yVec);
                            if (b["layout"] is JObject layoutObj)
                                ApplyShapeDrivenLayout(rb, layoutObj);
                            double? hkA = b.Value<double?>("hook_override_a_mm");
                            double? hkG = b.Value<double?>("hook_override_g_mm");
                            if (hkA.HasValue || hkG.HasValue)
                            {
                                rb.EnableHookLengthOverride(true);
                                if (hkA.HasValue) rb.LookupParameter("A")?.Set(hkA.Value * FT_PER_MM);
                                if (hkG.HasValue) rb.LookupParameter("G")?.Set(hkG.Value * FT_PER_MM);
                            }
                            if (b["params_mm"] is JObject pObj)
                            {
                                foreach (var kv in pObj)
                                    rb.LookupParameter(kv.Key)?.Set(kv.Value.Value<double>() * FT_PER_MM);
                            }
                        }
                    }

                    if (rb == null)
                    {
                        errors.Add("#" + idx + " (" + mark + ") returned null");
                        continue;
                    }
                    rb.ScheduleMark = mark;
                    rb.get_Parameter(BuiltInParameter.ALL_MODEL_INSTANCE_COMMENTS)?.Set(comments);
                    if (!string.IsNullOrEmpty(partition))
                        rb.get_Parameter(BuiltInParameter.NUMBER_PARTITION_PARAM)?.Set(partition);
                    if (view3d != null)
                        rb.SetUnobscuredInView(view3d, true);
                    created.Add(rb);
                }

                doc.Regenerate();

                // Read-back audit per mark (includes Set/LayoutRule, Varying count, HookType, XYZ, Mass, Cover)
                var byMark = new Dictionary<string, JObject>();
                var markLayouts = new Dictionary<string, HashSet<string>>();
                var markHook0 = new Dictionary<string, HashSet<string>>();
                var markHook1 = new Dictionary<string, HashSet<string>>();
                long minId = long.MaxValue, maxId = 0;
                double totalMass = 0.0;
                int totalBars = 0;
                int totalCoverViol = 0;
                int totalSets = 0;
                int totalVarying = 0;

                foreach (var rb in created)
                {
                    long idv = rb.Id.Value;
                    if (idv < minId) minId = idv;
                    if (idv > maxId) maxId = idv;
                    string mk = rb.ScheduleMark ?? "";
                    int qty = rb.Quantity;
                    totalBars += qty;
                    bool isFreeForm = rb.IsRebarFreeForm();
                    if (qty > 1) totalSets++;
                    if (isFreeForm) totalVarying++;

                    double totalLenMm = rb.TotalLength * MM_PER_FT;
                    double mass = rb.Mass;
                    totalMass += mass;
                    double radiusMm = ((RebarBarType)doc.GetElement(rb.GetTypeId())).BarModelDiameter * MM_PER_FT * 0.5;

                    string layoutName = isFreeForm ? "FreeFormVarying" : rb.LayoutRule.ToString();
                    ElementId hk0Id = rb.GetHookTypeId(0);
                    ElementId hk1Id = rb.GetHookTypeId(1);
                    string hk0Name = (hk0Id != null && hk0Id != ElementId.InvalidElementId && hooksById.TryGetValue(hk0Id.Value, out var n0)) ? n0 : "None";
                    string hk1Name = (hk1Id != null && hk1Id != ElementId.InvalidElementId && hooksById.TryGetValue(hk1Id.Value, out var n1)) ? n1 : "None";

                    double minX = 1e9, maxX = -1e9, minY = 1e9, maxY = -1e9, minZ = 1e9, maxZ = -1e9;
                    double minCov = 9999.0;

                    int nPos = rb.NumberOfBarPositions;
                    var samplePos = new List<int>();
                    if (nPos <= 3)
                    {
                        for (int pi = 0; pi < nPos; pi++) samplePos.Add(pi);
                    }
                    else
                    {
                        samplePos.Add(0);
                        samplePos.Add(nPos / 2);
                        samplePos.Add(nPos - 1);
                    }

                    var sda = isFreeForm ? null : rb.GetShapeDrivenAccessor();
                    foreach (int pi in samplePos)
                    {
                        var cl = rb.GetCenterlineCurves(false, false, false, MultiplanarOption.IncludeOnlyPlanarCurves, pi);
                        Transform barTr = (sda != null) ? sda.GetBarPositionTransform(pi) : Transform.Identity;
                        foreach (var c in cl)
                        {
                            foreach (var rawPt in new[] { c.GetEndPoint(0), c.Evaluate(0.5, true), c.GetEndPoint(1) })
                            {
                                XYZ wpt = barTr.OfPoint(rawPt);
                                XYZ lp = trInv.OfPoint(wpt) * MM_PER_FT;
                                if (lp.X < minX) minX = lp.X; if (lp.X > maxX) maxX = lp.X;
                                if (lp.Y < minY) minY = lp.Y; if (lp.Y > maxY) maxY = lp.Y;
                                if (lp.Z < minZ) minZ = lp.Z; if (lp.Z > maxZ) maxZ = lp.Z;
                                if (checkCover && faces.Count > 0)
                                {
                                    double cov = MinDistanceToFacesMm(wpt, faces) - radiusMm;
                                    if (cov < minCov) minCov = cov;
                                }
                            }
                        }
                    }

                    bool viol = checkCover && minCov < (minCoverReq - 0.5);
                    if (viol) totalCoverViol++;

                    if (!byMark.TryGetValue(mk, out var mo))
                    {
                        mo = new JObject
                        {
                            ["mark"] = mk, ["elems"] = 0, ["qty"] = 0, ["varying_elems"] = 0,
                            ["sum_total_len_mm"] = 0.0, ["mass_kg"] = 0.0,
                            ["minX"] = 1e9, ["maxX"] = -1e9, ["minY"] = 1e9, ["maxY"] = -1e9, ["minZ"] = 1e9, ["maxZ"] = -1e9,
                            ["min_cover_mm"] = 9999.0, ["cover_violations"] = 0
                        };
                        byMark[mk] = mo;
                        markLayouts[mk] = new HashSet<string>();
                        markHook0[mk] = new HashSet<string>();
                        markHook1[mk] = new HashSet<string>();
                    }
                    mo["elems"] = mo.Value<int>("elems") + 1;
                    mo["qty"] = mo.Value<int>("qty") + qty;
                    if (isFreeForm) mo["varying_elems"] = mo.Value<int>("varying_elems") + 1;
                    mo["sum_total_len_mm"] = mo.Value<double>("sum_total_len_mm") + totalLenMm;
                    mo["mass_kg"] = Math.Round(mo.Value<double>("mass_kg") + mass, 4);
                    mo["minX"] = Math.Round(Math.Min(mo.Value<double>("minX"), minX), 1);
                    mo["maxX"] = Math.Round(Math.Max(mo.Value<double>("maxX"), maxX), 1);
                    mo["minY"] = Math.Round(Math.Min(mo.Value<double>("minY"), minY), 1);
                    mo["maxY"] = Math.Round(Math.Max(mo.Value<double>("maxY"), maxY), 1);
                    mo["minZ"] = Math.Round(Math.Min(mo.Value<double>("minZ"), minZ), 1);
                    mo["maxZ"] = Math.Round(Math.Max(mo.Value<double>("maxZ"), maxZ), 1);
                    mo["min_cover_mm"] = Math.Round(Math.Min(mo.Value<double>("min_cover_mm"), minCov), 2);
                    if (viol) mo["cover_violations"] = mo.Value<int>("cover_violations") + 1;
                    markLayouts[mk].Add(layoutName);
                    markHook0[mk].Add(hk0Name);
                    markHook1[mk].Add(hk1Name);
                }

                var marksOut = new JArray();
                foreach (var kv in byMark.OrderBy(k => k.Key))
                {
                    string mk = kv.Key;
                    var mo = kv.Value;
                    int qCnt = mo.Value<int>("qty");
                    mo["avg_bar_len_mm"] = qCnt > 0 ? Math.Round(mo.Value<double>("sum_total_len_mm") / qCnt, 1) : 0.0;
                    mo["layouts"] = new JArray(markLayouts[mk].OrderBy(s => s));
                    mo["hook_start"] = new JArray(markHook0[mk].OrderBy(s => s));
                    mo["hook_end"] = new JArray(markHook1[mk].OrderBy(s => s));
                    marksOut.Add(mo);
                }

                var resObj = new JObject
                {
                    ["commit"] = commit,
                    ["host_id"] = hostIdLong,
                    ["created_elems"] = created.Count,
                    ["created_sets"] = totalSets,
                    ["created_varying_sets"] = totalVarying,
                    ["total_bars"] = totalBars,
                    ["total_mass_kg"] = Math.Round(totalMass, 4),
                    ["cover_violations"] = totalCoverViol,
                    ["min_id"] = created.Count > 0 ? minId : 0,
                    ["max_id"] = created.Count > 0 ? maxId : 0,
                    ["errors"] = new JArray(errors),
                    ["marks"] = marksOut,
                };
                File.WriteAllText(outPath, resObj.ToString(Formatting.Indented), new UTF8Encoding(false));

                if (commit) tx.Commit();
                else tx.RollBack();

                sb.AppendLine(string.Format(inv,
                    "OK commit={0} elems={1} sets={2} varying={3} bars={4} mass={5:F3}kg coverViol={6} errors={7} ids={8}..{9}",
                    commit, created.Count, totalSets, totalVarying, totalBars, totalMass, totalCoverViol, errors.Count,
                    created.Count > 0 ? minId : 0, created.Count > 0 ? maxId : 0));
            }
            catch (Exception ex)
            {
                if (tx.HasStarted()) tx.RollBack();
                sb.AppendLine("EXCEPTION: " + ex.Message);
            }
        }
        return sb.ToString();
    }
}
