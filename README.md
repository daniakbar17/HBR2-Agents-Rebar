# HBR2-Agents-Rebar (Pipeline Universal v2.1)

**Contract-Driven Multi-Agent Toolkit & Antigravity Plugin** untuk otomasi pembesian (*rebar detailing* LOD 350) struktur Pierhead di **Autodesk Revit 2027** langsung dari **DXF + Bar Bending Schedule (BBS) OLE**.

Dirancang agar **Orchestrator** (mis. Antigravity) dapat mengarahkan **Worker** hemat kuota (mis. OpenCode + DeepSeek / Hermes) secara deterministik tanpa kehilangan kualitas BIM:
- **Native Rebar Set** (`FixedNumber` / `NumberWithSpacing`) & **Native Varying Rebar Set** (`Rebar.CreateFreeForm`) — bukan rebar single massal.
- **Hook 135° Asli Revit 2027** (`Stirrup/Tie Seismic - 135 deg.` & `Standard - 135 deg.`, `RebarTerminationOrientation`, `hook_length_overrides`) — bukan tekukan polyline 90° manual.
- **Bentuk 100% mengikuti Bar Bending Diagram (BBD) DXF** (sudut 135°, 90°, 45°, haunch 10,3°, cranked Z-bar, diagonal X-brace, closed tie `M_T2`).
- **Hard Automated QA Gate (`validate_v21.py`)** yang otomatis menolak (`exit 1`) rebar single massal, hook 135° hilang, varying hilang, `cover_violations > 0`, atau deviasi berat `> ±2%`.

---

## Struktur Repository

```text
HBR2-Agents-Rebar/
├── plugin.json                              # Manifest Antigravity Plugin (v2.1.0)
├── requirements.txt                         # Dependensi Python (ezdxf, olefile, openpyxl)
├── scripts/
│   ├── pier_kit.py                          # Universal BBS OLE parser (XLSX 6/9-dim + EMF + weight_audit)
│   ├── dxf_pier_dump.py                     # Ekstraktor struktur DXF 1-shot (<1 dtk -> dxf_structured.json)
│   ├── extract_bbd_universal.py             # Ekstraktor BBD DXF -> SPEC_BBD.json (kontrak Hook 135° & Varying)
│   ├── validate_v21.py                      # Hard QA Gate anti-single & anti-missing-135-hook (exit 0/1)
│   ├── check_revit_catalog.py               # Audit gap RebarBarType / RebarShape / RebarHookType
│   └── remap_manifest_ids.py                # Remap ElementId katalog antar model Revit
├── revit/
│   └── rebar_universal_exec.cs              # Universal Revit 2027 C# Executor (saved module: rebar_universal_exec_v21)
├── templates/
│   └── OPENCODE_BRIEF_TEMPLATE_V21.md       # Template brief kontrak untuk worker OpenCode/DeepSeek
├── skills/
│   ├── revit-pierhead-rebar/SKILL.md        # SOP pembesian pierhead hemat token & akurat
│   └── revit-multi-agent/SKILL.md           # SOP orkestrasi multi-agent via rvt-broker (FIFO per PID)
└── docs/
    └── PIPELINE_UNIVERSAL_V21.md            # Dokumentasi lengkap arsitektur & pelajaran Revit 2027 API
```

---

## Quick Start

### 1. Instalasi Dependensi Python
```powershell
py -m pip install -r requirements.txt
```

### 2. Ekstraksi Offline (< 5 detik per pier)
```powershell
# 1) Ekstrak BBS kanonik (otomatis XLSX 6/9-dim atau EMF) + audit anomali berat
py scripts/pier_kit.py extract-bbs "<DXF_PATH>" --out work/<PIER>/bbs.json

# 2) Ekstrak struktur potongan, multileader & vektor DXF 1x saja
py scripts/dxf_pier_dump.py "<DXF_PATH>" --out work/<PIER>/dxf_structured.json

# 3) Ekstrak kontrak BBD aktual (deteksi otomatis Hook 135°, Varying & Shape Class)
py scripts/extract_bbd_universal.py --dxf "<DXF_PATH>" --bbs work/<PIER>/bbs.json --out work/<PIER>/SPEC_BBD.json
```

### 3. Eksekusi Revit 2027 via `rebar_universal_exec_v21`
Simpan `revit/rebar_universal_exec.cs` sebagai saved module `rvt-mcp` bernama **`rebar_universal_exec_v21`** (1× saja), lalu setiap batch cukup dipanggil dengan 1 baris C#:
```csharp
return RebarUniversalExec.Run(doc, @"<WORK_DIR>\V2_BATCH1_manifest.json");
```

### 4. Validasi Keras Sebelum Commit / Lapor Selesai
```powershell
# Validasi per batch (dry-run atau commit)
py scripts/validate_v21.py --spec work/<PIER>/SPEC_BBD.json --results work/<PIER>/V2_BATCH1_result.json --allow-partial

# Validasi penuh seluruh batch
py scripts/validate_v21.py --spec work/<PIER>/SPEC_BBD.json --results work/<PIER>/V2_BATCH1_result.json work/<PIER>/V2_BATCH2_result.json work/<PIER>/V2_BATCH3_result.json work/<PIER>/V2_BATCH4_result.json
```

---

## Catatan Penting Revit 2027 API (`CLR 10.0.12`)
- `RebarHookOrientation` diganti menjadi **`RebarTerminationOrientation`** (`BarTerminationsData.TerminationOrientationAtStart/End` & `rb.SetTerminationOrientation`).
- `Rebar.CreateFreeForm(...)` mengembalikan **`RebarFreeFormCreationResult`** — akses instance rebar melalui **`.Rebar`**.
- Filter ketat `RebarHookType.Style == expectedStyle` (`Standard` vs `StirrupTie`) untuk mencegah `An internal error has occurred`.
- Closed tie persegi (`BS*b`) dibuat via `Rebar.CreateFromRebarShape(..., M_T2, ...)` + `ScaleToBox` + `SetHookTypeId(0/1, Stirrup/Tie Seismic - 135 deg.)` + `SetLayoutAsFixedNumber`.
