---
name: revit-pierhead-rebar
description: Workflow hemat waktu & token untuk otomasi pembesian (rebar) Pierhead HBR2 di Revit 2027 dari DXF + BBS OLE via rvt-mcp (pipeline pier_kit/rebar_tools, Hairpin HP1 M_S6 / HP2 curved / HP3 capsule, view Wireframe + filter warna per RebarBarType tanpa prefix, Partition PIERHEAD-<KODE>, dan audit berat ±2%). Pakai saat membuat atau merevisi tulangan pierhead baru (P73.S, P91.S, Pxx.S) di Revit.
---

# Revit 2027 — Pierhead Rebar Automation (HBR2, Lean Workflow)

Alur kerja terstandar dan hemat token untuk membuat tulangan pierhead HBR2 di Revit 2027 dari gambar DXF + BBS OLE. Menggabungkan pipeline teruji P73.S/P91.S dengan pagar efisiensi waktu & konteks.

## Lokasi Toolkit & Referensi Utama

| Item | Path Absolut |
| :--- | :--- |
| Root otomasi lokal | `C:\Users\Lenovo\Documents\Default Project\automation` |
| **Pipeline Universal v2.1 (Multi-Tipe)** | `automation\pier_kit.py` (v2: auto-header XLSX 6/9-dim + EMF + `weight_audit`), `automation\dxf_pier_dump.py` (<1 dtk → `dxf_structured.json`), **`automation\extract_bbd_universal.py`** (`→ SPEC_BBD.json`), **`automation\validate_v21.py`** (gate keras anti-single & anti-missing-135°), **`automation\OPENCODE_BRIEF_TEMPLATE_V21.md`**, `automation\revit\rebar_universal_exec.cs` (**v2.1**: Native Rebar Set, Native Varying Set `CreateFreeForm`, Hook 135° `RebarTerminationOrientation`) |
| CLI pipeline & validasi | `automation\pier_kit.py`, `automation\check_revit_catalog.py`, `automation\remap_manifest_ids.py`, `rebar\rebar_tools.py` |
| Runbook & referensi P73.S | `automation\RUNBOOK_NEXT_PIER.md`, `automation\templates\P73S_bbs.json`, `automation\templates\P73S_revit_catalog.json` |
| Template & script P91.S (Vault) | `D:\Otak ke2\Tentang Revit\P91.S - Template & Workflow\` (`template\`, `scripts\`, `reference\`, `reports\`) |
| Panduan lengkap Vault | `D:\Otak ke2\Tentang Revit\16 Workflow & Template P91.S - Pembesian Pierhead HBR2.md` & **`17 Pipeline Universal Pembesian Pierhead Multi-Tipe (v2).md`** |
| Saved modules `rvt-mcp` | **`rebar_universal_exec_v21`** (`RebarUniversalExec.Run(doc, manifestPath)`), `rebar_auto` (`DumpHostInfo`, `VerifyMarks`, `DumpModelSummary`), `rebar_catalog` (`Dump`), `rebar_poly_exec`, `rebar_manifest_exec` |

---

## Pagar Efisiensi Waktu & Token (Wajib)

1. **Jangan pernah membaca gambar PNG/PDF ke main session.** Ekstrak geometri (termasuk kurva tendon/hairpin) langsung dari entitas vektor DXF memakai Python `ezdxf`. Jika inspeksi visual terpaksa dibutuhkan, delegasikan ke subagent khusus agar mengembalikan angka/koordinat teks saja.
2. **Jangan query database sesi lama** (`opencode.db` / transkrip lama). Semua baseline, skema, dan script sudah tersedia di `automation\` dan vault Obsidian di atas.
3. **Hindari eksekusi serial 1 tool/turn:**
   - Gabungkan langkah Python lokal (`init`, `compare-bbs`, `check_revit_catalog`, `remap_manifest_ids`, `validate`) dalam satu eksekusi shell berantai, bukan puluhan panggilan `py` terpisah.
   - Kirim eksekusi Revit per **grup besar** (`rebar_poly_exec` / `rebar_manifest_exec`), bukan 1–2 mark per round-trip.
4. **Disiplin subagent:** ekstraksi DXF & kalkulasi manifest dijalankan via skrip Python deterministik (<10 detik), bukan dilempar ke subagent LLM yang bereksplorasi bebas. Jika memakai subagent, kunci scope & batas waktu agar tidak macet >5–10 menit.
5. **Wajib `compile_only: true`** pada setiap body C# baru sebelum dikirim ke `revit_send_code_to_revit`; gunakan ulang saved module (`rebar_auto`, `rebar_catalog`, `rebar_poly_exec`, `rebar_manifest_exec`) kapan pun tersedia.
6. **Reset/compact konteks antar fase besar** (setelah Fase 1 menyimpan `profile.json` + `manifests/` ke disk, atau sebelum masuk Fase 3 Finishing) agar konteks tidak membengkak >300k token.

---

## Fase 0 — Kunci Spesifikasi di Awal (Stop Rework)

Sebelum eksekusi, pastikan 6 poin ini sudah jelas (tanya 1 kali jika belum disebut user):
1. **Target:** kode pier (`Pxx.S`), path DXF terbaru, dan target Revit (`revit_list_available_targets` → `revit_switch_target(version="pid:<n>", verify=true)` → konfirmasi judul dokumen).
2. **Scope keras:** hanya rebar pierhead (`Pierhead`, `TendonReinforcement`, `Hairpin`, `BurstingSteel`). **Box girder & `PedestalLRB` tidak disentuh.** Jangan save model tanpa izin eksplisit user.
3. **Tendon & Hairpin:** apakah jalur tendon sudah dimodelkan di Revit? Jika **belum**, ekstrak kurva tendon imajiner dari POTONGAN 8 di DXF (`extract_hp1_stations.py`). Konfirmasi shape khusus (default P91.S: `HP1 = M_S6` hook 350 mm, `HP2 = curved` mengikuti HP1, `HP3 = M_00` lurus di level capsule dalam host).
4. **Toleransi & kebijakan clash:** default deviasi berat **±2%** terhadap BBS hitung ulang; bila ada clash posisi minor, geser tanpa mengubah diameter, jumlah, atau shape (atau lapor dulu jika perlu keputusan).
5. **Finishing otomatis (standar default kecuali diminta lain):**
   - View `{3D}` → `Wireframe` + `Fine` + semua rebar `Unobscured`.
   - Filter warna berdasarkan **Rebar Type (`Type Name`)** — **BUKAN diameter** — dengan nama filter **langsung nama RebarBarType TANPA prefix** (mis. `H1-D19`, `HP1-D16`).
   - Parameter `Partition` (`NUMBER_PARTITION_PARAM`) semua rebar = `"PIERHEAD-<KODE>"` (mis. `PIERHEAD-P91S`).
6. **Host check:** pastikan parameter `Can host rebar` aktif pada family `Pierhead Cantilever`.
7. **Standar Kualitas v2.1 (Wajib):** selalu ekstrak vektor **Bar Bending Diagram (BBD)** DXF (jangan menebak shape dari kolom BBS saja), bangun sebagai **Native Rebar Set** (`FixedNumber`/`NumberWithSpacing`) & **Native Varying Rebar Set** (`Rebar.CreateFreeForm(...).Rebar`) — bukan rebar single massal — serta pasang **Hook 135° asli Revit** (`Stirrup/Tie Seismic - 135 deg.` / `Standard - 135 deg.` dengan `RebarTerminationOrientation` + `hook_length_overrides`), bukan tekukan polyline 90° manual.

---

## Fase 1 — Persiapan Lokal & Validasi Offline (Zero Rework di Revit)

Jalankan secara terpadu di `C:\Users\Lenovo\Documents\Default Project`:

```powershell
# 1) Probe BBS OLE terbaru (modified paling baru) + bootstrap workdir + diff vs P73.S
py automation\pier_kit.py init --pier PXX.S --dxf "<DXF_PATH>" --outdir automation\work\PXX.S
py automation\pier_kit.py compare-bbs --ref automation\templates\P73S_bbs.json --new automation\work\PXX.S\bbs.json --out automation\work\PXX.S\bbs_changes.json --md automation\work\PXX.S\bbs_changes.md
```

2. **Profil host (`profile.json`) & Katalog Revit (1–2 panggilan `rvt-mcp`):**
   - Panggil `RebarAuto.DumpHostInfo(doc, hostId, outPath)` dan `RebarCatalog.Dump(doc, outPath)`.
   - Turunkan field profil host-local (mm): `x_min`, `x_soffit_break`, `x_tip`, `x_top_nose`, `z_bottom`, `z_tip`, `z_top`, `soffit_run`, `y_half`, `cover` dari geometri solid aktual/DXF (jangan tebak; `DumpHostInfo` hanya cross-check transform/bbox).
   - Seed bar type/shape/hook yang kurang jika `check_revit_catalog.py` melaporkan gap.
3. **Remap + Regenerasi + Validasi Preflight:**

```powershell
py automation\check_revit_catalog.py --ref automation\templates\P73S_revit_catalog.json --new reports\revit_rebar_catalog_PXX.S.json --out reports\catalog_check_PXX.S.json
py automation\remap_manifest_ids.py --ref-catalog automation\templates\P73S_revit_catalog.json --new-catalog reports\revit_rebar_catalog_PXX.S.json --host-id <HOST_ID> --out-dir automation\work\PXX.S\manifests_remapped rebar\manifest_P73S_<group>.json
# Regenerasi hanya mark CHANGED / ADDED; lalu validasi semua manifest:
py rebar\rebar_tools.py validate automation\work\PXX.S\manifest_<group>.json --profile automation\work\PXX.S\profile.json --json-only
```

---

## Fase 2 — Eksekusi Revit Per Grup + Recipe Khusus

1. **Batch utama (`Pierhead`, `TendonReinforcement`, `BurstingSteel`):**
   - Dry-run `commit=false` untuk pilot/cek bend deduction, lalu commit serial per grup via `rebar_poly_exec` / `rebar_manifest_exec`.
   - Verifikasi setiap grup dengan `RebarAuto.VerifyMarks(doc, hostId, marksCsv)`.
2. **Recipe Khusus yang Sudah Terbukti (Revit 2027):**
   - **`H4c-1` / `H5a-1`:** 6 batang horizontal putus-putus × 2 lapis = **12 `M_00`** per mark (bukan closed loop `M_T1`).
   - **Straight `BS` (`BS1a/2a/3a` `M_00`, `BS4a`):** di dalam cage `M_T2`. **Jangan `MoveElement` pada shape-driven `M_00`** (merusak panjang/geometri) — selalu recreate lalu set parameter `B`.
   - **`HP1` (`M_S6` mengikuti kurva tendon):** ekstrak 25 stasiun tick dari POTONGAN 8 DXF (`extract_hp1_stations.py`; hindari blok orphan & kopi elevasi yang salah). Pakai `Rebar.CreateFromRebarShape(..., M_S6, ...)` → `ScaleToBox(origin, xVec, yVec)` dengan `c = 250 + dia`, `h = tick_len + dia` → `EnableHookLengthOverride(true)` → set `A = 350 mm`, `G = 350 mm`.
   - **`HP2` (corner bars curved mengikuti HP1):** bangun path `p_i = m_i + s_off * u_i` (`build_hp2_curved_layout.py`) + ekor tangent sesuai panjang BBS. Panggil `Rebar.CreateFromCurves` dengan `norm = tr.BasisY` (tegak lurus bidang kurva XZ); bar ke-1 `createNewShape=true, useExistingShapeIfPossible=false`, bar berikutnya `useExistingShapeIfPossible=true` agar semua memakai 1 custom shape yang sama.
   - **`HP3` (lurus di level capsule):** ekstrak level capsule di DXF (`build_hp23_layout.py`); **lewati level di bawah `Z = 0`** (di luar host memicu rollback). Pakai `CreateFromCurves` dengan `norm = tr.BasisZ`.

---

## Fase 3 — Finishing Otomatis & Audit Berat (1 Batch C# + 1 Script Audit)

Jalankan dalam 1–2 panggilan `rvt-mcp` (bukan iterasi bolak-balik):
1. **Visibility & Filter Warna:** pada view `{3D}`, set `DisplayStyle = Wireframe`, `DetailLevel = Fine`, `SetUnobscuredInView(view3d, true)` untuk semua rebar. Buat `ParameterFilterElement` kategori `Structural Rebar`, rule `Type Name equals <RebarBarTypeName>`, nama filter **persis `<RebarBarTypeName>` (tanpa prefix)**, terapkan warna unik (`projectionLineColor`, `surfaceForegroundColor`, `cutLineColor`, `projectionLineWeight = 5`, `transparency = 0`).
2. **Partition:** dalam satu `Transaction`, set `BuiltInParameter.NUMBER_PARTITION_PARAM` = `"PIERHEAD-<KODE>"` pada semua elemen `Rebar` in-scope, lalu read-back jumlah elemen terisi.
3. **Audit Berat Revit vs BBS/DXF:**
   - Hitung **Berat Revit** = `sum(rb.Mass)` semua rebar in-scope.
   - Hitung **Berat BBS hitung ulang** = `sum(qty * length_mm / 1000 * unit_weight)` (D16 `1,58`, D19 `2,22`, D25 `3,85`, D32 `6,31` kg/m) — **jangan pakai kolom `weight_kg` mentah BBS** karena HP1/HP2/HP3 sering bernilai `0`.
   - Laporkan tabel perbandingan per grup (`Pierhead`, `TendonReinforcement`, `Hairpin`, `BurstingSteel`) + total + status (`verified success` / `partial` / `failed`) + catatan bahwa model masih `belum di-save`.
