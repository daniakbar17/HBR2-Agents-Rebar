---
tags:
  - revit
  - rebar
  - pierhead
  - hbr2
  - pipeline
  - universal
  - multi-agent
  - opencode
  - rvt-broker
type: workflow
status: verified — v2.1 live PASS di P60.N (87 Native Rebar Set, 30 Varying, 16 mark Hook 135°, 0 cover viol, saved module rebar_universal_exec_v21)
updated: 2026-12-23
---

# 17 — Pipeline Universal Pembesian Pierhead Multi-Tipe (v2)

> [!IMPORTANT]
> **Untuk semua agent (Antigravity, OpenCode, Hermes):** gunakan pipeline universal v2 ini untuk **setiap tipe pierhead HBR2** (Cantilever 1-sisi, EJ Double Box / U-Girder-to-Steel, Portal, Double Box, dll.).
> Jangan menulis skrip monolitik 1-shot untuk seluruh mark sekaligus dan jangan menulis parser DXF/OLE/C# dari nol di tiap batch.

## Latar Belakang & Pelajaran Sesi P60.N + P61.N (2026-12-22)

1. **Mengapa 1 skrip monolitik gagal:** menghasilkan berat akurat (`−0,01%`) dan `CoverViolations = 0`, tetapi menumpuk tulangan di kotak bawah (`Z 0..2,75 m`) sementara shelf barat (`+3,444 m`) dan back wall (`+4,96..+5,24 m`, `14,3 m`) kosong. Wajib bangun **per batch** + **QA visual close-up Section Box oleh Orchestrator di setiap batch**.
2. **Mengapa proses lama (~2–2,5 jam/pier):** waktu Revit sendiri <15 detik per batch, sedangkan ~85% waktu habis di OpenCode yang mengulang: (a) bikin parser OLE 6-dim / EMF dari nol, (b) re-parse DXF 11 MB berulang-ulang di setiap worker batch baru, dan (c) menulis ulang 200–400 baris C# di setiap batch.

---

## Tiga Komponen Universal Baru (Siap Pakai)

| # | Komponen | Path Absolut | Fungsi & Kecepatan |
| :---: | :--- | :--- | :--- |
| **1** | **Universal BBS Parser (`pier_kit.py` v2)** | `C:\Users\Lenovo\Documents\Default Project\automation\pier_kit.py` | Auto-detect header XLSX (9-dim P73/P91, 6-dim P60.N, kolom Pedestal geser), **fallback otomatis EMF `CONTENTS` (`EMR_EXTTEXTOUTW`, seperti P61.N)**, pengenalan grup `TapperPierhead`, serta `weight_audit` otomatis (deteksi bug autofill `unit_weight` & `weight=0`). Jalan **<5 detik**. |
| **2** | **Universal DXF Extractor (`dxf_pier_dump.py`)** | `C:\Users\Lenovo\Documents\Default Project\automation\dxf_pier_dump.py` | Ekstraksi 1-kali (<1 detik!) seluruh `POTONGAN 1..N`, `DENAH`, `MULTILEADER` (ujung panah + teks mark), polyline layer tulangan, array blok `@150/@100`, serta vektor `tendon`/`ANGKUR` ke 1 file `dxf_structured.json` (~300–400 KB). |
| **3** | **Universal C# Executor (`rebar_universal_exec.cs`)** | `C:\Users\Lenovo\Documents\Default Project\automation\revit\rebar_universal_exec.cs` | 1 skrip C# Revit 2027 terverifikasi (`compile_only=true`, 0 error) yang menerima `manifest.json` berisi `kind="curves"` (`useExistingShapeIfPossible=true` default agar tidak meledakkan jumlah shape) & `kind="shape"` (`M_T2`, `M_S6` + hook override, `M_00`), set `ScheduleMark`/`Comments`/`Partition`/`Unobscured`, **+ read-back per-mark (`qty`, `avgLen`, `Mass`, `minX..maxZ`, `minCover`, `CoverViolations`) otomatis**. |

---

## SOP Eksekusi Cepat Multi-Tipe (35–50 mnt tipe baru · 10–15 mnt tipe sejenis)

### Tahap 1 — Persiapan Otomatis (<30 detik, 100% offline + 1 read-only Revit)
```powershell
Set-Location "C:\Users\Lenovo\Documents\Default Project"
# 1. Ekstrak BBS (XLSX 6/9-dim atau EMF otomatis) + cek weight_audit.anomalies
py automation\pier_kit.py extract-bbs "<DXF_PATH>" --out automation\work\<PIER>\bbs.json
# 2. Ekstrak struktur DXF 1x saja (<1 detik) untuk dipakai semua batch
py automation\dxf_pier_dump.py "<DXF_PATH>" --out automation\work\<PIER>\dxf_structured.json
```
- Lakukan 1 panggilan read-only Revit (`rvt-broker`) untuk dump solid host (`vertices_local_mm`, `volume`, `Can host rebar`, `RebarBarType`/`Shape`/`Hook`).
- Jika katalog model kosong (`0` BarType/Shape/Hook): seed background read-only dari `D:\HARBOUR ROAD 2\DATA BIM\LOD 350\Tulangan Selatan\P91S\STR - LOD 350 STRUKTUR PIER P91.S.rvt` (jangan lupa `srcDoc.Close(false)` di `finally`).

### Tahap 2 — Eksekusi Per Batch (Wajib + Reuse `--session` OpenCode)
Bagi mark menjadi 4 batch logis (mis. **B1:** Sengkang utama `H1*` termasuk shelf & back wall; **B2:** Tulangan memanjang atas/bawah/haunch `H2*`/`H3*`; **B3:** Samping/dowel/hoop ujung `H4*`–`HD*`; **B4:** Khusus `Tapper` / `Tendon` / `Hairpin` / `Bursting`):
1. **Lanjutkan sesi OpenCode yang sama** (`opencode run --session <ID>` atau baca `dxf_structured.json` yang sudah ada) agar worker tidak mem-parse ulang DXF dari nol.
2. Setiap batch menghasilkan `BATCH<n>_manifest.json` lalu memanggil `RebarUniversalExec.Run(doc, manifestPath)` dengan `commit=false` (dry-run kalibrasi ±2%) → lalu `commit=true`.
3. **Gate QA Wajib Orchestrator setelah SETIAP batch:**
   - Cek read-back JSON: `qty == BBS`, `|dev%| <= 2%`, `cover_violations == 0`, dan rentang `X/Y/Z` cocok dengan zona solid (mis. back wall mencapai `Z ~ 5,1 m`, shelf mencapai `Z ~ 3,4 m`).
   - Aktifkan **Section Box ketat di sekitar Pierhead** pada view `{3D}`, ambil `revit_export_image` (`1600 px`), dan **periksa visualnya secara langsung** sebelum mengizinkan lanjut ke batch berikutnya.

### Tahap 3 — Finishing, Audit Final & Save
- View `{3D}`: Wireframe + Fine + Unobscured; `ParameterFilterElement` berdasarkan `Type Name equals <RebarBarTypeName>` **tanpa prefix**; `Partition = PIERHEAD-<KODE>`.
- **Dilarang auto-save.** Tampilkan capture close-up final + tabel audit gabungan ke user; jalankan `revit_save_document` hanya setelah izin eksplisit user, lalu verifikasi `revit_get_document_state` (`is_modified=false`, `in_sync`).

### Strategi Pengelompokan Proyek (Multi-Tipe)
- Kelompokkan daftar pier berdasarkan tipe family solid sebelum mulai (mis. semua `EJ U-Girder-Steel` berurutan, semua `Cantilever` berurutan, semua `Portal` berurutan) agar pier #2 dst. dalam kelompok yang sama cukup menyesuaikan skrip generator pier #1 (~10–15 mnt/pier).
- **Port ke Add-in `HBR 2 Rebar` (`C# .NET 10`)** hanya jika ada 1 tipe pierhead yang muncul **≥10 kali**.

## Skema Ringkas `manifest.json` untuk `RebarUniversalExec.Run`
```json
{
  "host_id": 3071786,
  "commit": false,
  "partition": "PIERHEAD-P60N",
  "min_cover_mm": 50.0,
  "check_cover": true,
  "out_path": "C:/Users/Lenovo/Documents/Default Project/automation/work/P60.N/BATCH1_result.json",
  "bars": [
    {
      "kind": "curves",
      "mark": "H1",
      "bar_type": "H1-D19",
      "comments": "Pierhead",
      "style": "StirrupTie",
      "normal": [0, 1, 0],
      "use_existing_shape": true,
      "create_new_shape": true,
      "pts_mm": [[-1940, 0, 2690], [-1940, 0, 60], [1940, 0, 60], [1940, 0, 2690]]
    },
    {
      "kind": "shape",
      "mark": "BS1b",
      "bar_type": "BS1b-D16",
      "comments": "BurstingSteel",
      "shape_name": "M_T2",
      "origin_mm": [-1418, -5790, 1882],
      "x_vec_mm": [336, 0, 0],
      "y_vec_mm": [0, 0, 336]
    }
  ]
}
```

---

## Pembaruan v2.1 (2026-12-23) — Wajib BBD DXF, Native Rebar Set & Hook 135°

> [!WARNING]
> **Dilarang keras membuat rebar single massal (`elems == bars`) atau menggambar kait 135° sebagai polyline 90° manual!**
> Pada revisi P60.N (2026-12-23), temuan user membuktikan bahwa kecocokan berat ±0,1% dan `CoverViolations = 0` **tidak cukup** bila bentuk tidak mengikuti BBD DXF, tidak memakai Native Rebar Set, dan tidak memakai Hook 135° asli Revit.

### Aturan Tambahan Wajib (v2.1)
1. **Ekstrak Bar Bending Diagram (BBD) DXF sebelum desain manifest:** baca vektor asli setiap mark di area BBD DXF (`extract_bbd_<PIER>.py`) untuk memastikan sudut aktual (`67,5°+67,5°` = **Hook 135°**, `45°+45°` = **90°**, `22,5°+22,5°` = **45°**, kemiringan haunch, cranked Z-bar, diagonal X-brace di potongan). Jangan menebak bentuk dari jumlah kolom dimensi `a..f` BBS.
2. **Wajib Native Rebar Set & Native Varying Rebar Set:**
   - Mark seragam: `kind = "curves"` + `layout: { "rule": "FixedNumber" | "NumberWithSpacing", "qty": N, "array_len_mm" | "spacing_mm": ... }`.
   - Mark varying (haunch / back wall miring): `kind = "freeform_varying"` (`Rebar.CreateFreeForm(...).Rebar` + `SetTerminationPlaneNormalForBarIndex`).
   - Rebar `Single` hanya diizinkan untuk mark dengan `qty = 1` atau batang berpasangan yang arahnya saling berlawanan (mis. `H4b-2`, `TP5`).
3. **Wajib Hook 135° Asli Revit:**
   - Sengkang/stirrup/crosstie (`RebarStyle.StirrupTie`): `Stirrup/Tie Seismic - 135 deg.` (filter ketat `h.Style == expectedStyle` agar tidak memicu internal error).
   - Tulangan utama berkait (`RebarStyle.Standard`): `Standard - 135 deg.` (perhatikan titik akhir di Revit 2027).
   - Gunakan `hook_length_overrides` (`SetAutoCalcHookLengths(false)` + `SetHookLength`) agar panjang kait sesuai BBS (mis. `130/150/180/190 mm`).
   - Revit 2027 API: gunakan **`RebarTerminationOrientation`** (`BarTerminationsData.TerminationOrientationAtStart/End` & `rb.SetTerminationOrientation`) — `RebarHookOrientation` sudah dihapus di Revit 2027.
4. **Pakai Saved Module `rebar_universal_exec_v21`:** eksekusi tiap batch cukup 1 baris C# (`return RebarUniversalExec.Run(doc, manifestPath);` dengan `modules: ["rebar_universal_exec_v21"]`), jalan **~120–440 ms/batch** dan otomatis mengeluarkan audit `created_sets`, `created_varying_sets`, `layouts`, `hook_start`, `hook_end`, `avg_bar_len_mm`, `min_cover_mm`, dan `cover_violations`.
5. **Gate QA Wajib Orchestrator (diperketat):** setiap batch lulus hanya jika: (a) `created_sets` sesuai target (bukan single massal), (b) `hook_start`/`hook_end` memverifikasi 135° pada seluruh mark berkait, (c) bentuk cocok BBD DXF, (d) `|dev%| <= 2%`, dan (e) `cover_violations == 0`.

### Toolkit Contract-Driven Orchestration untuk OpenCode / DeepSeek (v2.1)
Agar worker DeepSeek / OpenCode bekerja seakurat standar v2.1 dan menghemat ~75–80% kuota Antigravity:

| Komponen | Path Absolut | Fungsi |
|---|---|---|
| **Universal BBD Contract Extractor** | `C:\Users\Lenovo\Documents\Default Project\automation\extract_bbd_universal.py` | Ekstrak BBD DXF → `SPEC_BBD.json` (<2 dtk; otomatis deteksi `requires_hook_135`, `varying`, dan `shape_class` per mark). Teruji PASS pada P60.N (`46` mark / `16` hook-135) & P61.N (`61` mark / `21` hook-135). |
| **Hard QA Gate Validator** | `C:\Users\Lenovo\Documents\Default Project\automation\validate_v21.py` | Gate exit-code `0`/`1` yang **otomatis menolak (`VERDICT: FAIL`)** rebar single massal (`NO_REBAR_SET` / `TOO_MANY_SINGLES`), hook 135° hilang (`MISSING_HOOK_135`), varying hilang (`NO_VARYING_SET`), `cover_violations > 0`, atau berat di luar `±2%`. Teruji `VERDICT: PASS` (0 failure) pada P60.N v2.1. |
| **Template Brief OpenCode v2.1** | `C:\Users\Lenovo\Documents\Default Project\automation\OPENCODE_BRIEF_TEMPLATE_V21.md` | Brief siap pakai yang melarang DeepSeek menulis C# Revit baru (wajib pakai `rebar_universal_exec_v21`) dan mewajibkan `validate_v21.py` `PASS` sebelum melapor selesai. |
