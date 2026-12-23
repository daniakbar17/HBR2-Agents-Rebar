# OpenCode / DeepSeek Worker Brief Template — Pierhead Rebar v2.1 (Contract-Driven)

> **Salin dan isi placeholder `<...>` lalu simpan ke `automation\work\<PIER>\BRIEF_<PIER>.md`, lalu jalankan OpenCode dengan `-- "Baca dan eksekusi seluruh instruksi di file <path> secara ketat."`**

---

## 1. Target & Batas Lingkup Keras
- **Pier:** `<PIER_CODE>` (host `FamilyInstance` ID `<HOST_ID>`, `Partition = PIERHEAD-<KODE>`)
- **Revit Target:** `http://127.0.0.1:8787/call` (`rvt-broker`, `target_pid = <PID>`, `expected_document = "<DOC_TITLE>"`)
- **Input Wajib (SUDAH DIEKSTRAK — DILARANG RE-PARSE DXF DARI NOL):**
  - BBS Kanonik: `automation\work\<PIER>\bbs.json`
  - Kontrak BBD Wajib: `automation\work\<PIER>\SPEC_BBD.json`
  - Struktur DXF: `automation\work\<PIER>\dxf_structured.json`
  - Template Emas Referensi (tipe sejenis): `automation\work\<REF_PIER>\build_v2_batch1..4.py`
- **DILARANG:** menyentuh Box Girder / Kolom / Pilecap / PedestalLRB; **DILARANG** memanggil `revit_save_document`.

## 2. Aturan Teknis Mutlak (ANTI-GAGAL QA)
1. **DILARANG MENULIS KODE C# REVIT BARU.** Semua eksekusi rebar wajib memakai saved module **`rebar_universal_exec_v21`**:
   ```csharp
   return RebarUniversalExec.Run(doc, @"C:\Users\Lenovo\Documents\Default Project\automation\work\<PIER>\V2_BATCH<n>_manifest.json");
   ```
   *(Satu-satunya pengecualian: closed tie `BS*b` yang wajib memakai `Rebar.CreateFromRebarShape(..., M_T2, ...)` + `ScaleToBox` + `SetHookTypeId(0/1, Stirrup/Tie Seismic - 135 deg.)` + `SetLayoutAsFixedNumber`.)*
2. **WAJIB NATIVE REBAR SET:**
   - Mark seragam (`qty >= 2`): wajib pakai `"layout": { "rule": "FixedNumber", "qty": N, "array_len_mm": ..., "bars_on_normal_side": true }`.
   - Mark varying (`varying == true` di `SPEC_BBD.json`): wajib pakai `"kind": "freeform_varying"` (`Rebar.CreateFreeForm(...).Rebar`).
   - **Dilarang keras membuat rebar single massal (`elems == qty`).**
3. **WAJIB HOOK 135° ASLI REVIT:**
   - Setiap mark dengan `"requires_hook_135": true` di `SPEC_BBD.json` wajib memakai `hook_start` / `hook_end` = `"Stirrup/Tie Seismic - 135 deg."` (untuk `StirrupTie`) atau `"Standard - 135 deg."` (untuk `Standard`) + `hook_length_overrides` sesuai BBS.
   - **Dilarang menggambar kait 135° sebagai segmen polyline 90° manual.**
4. **EKSEKUSI PER BATCH (DRY-RUN → VALIDATE → COMMIT):**
   - Untuk setiap batch `n = 1..4`:
     1. Generate `V2_BATCH<n>_manifest.json` dengan `"commit": false`.
     2. Jalankan `rebar_universal_exec_v21` via `rvt-broker` → baca `V2_BATCH<n>_result.json`.
     3. Jika `cover_violations > 0`, balik `hook_orient_start/end` (`Left` ↔ `Right`) atau sesuaikan cover hingga `cover_violations == 0`.
     4. Jalankan gate otomatis per batch:
        ```powershell
        py automation\validate_v21.py --spec automation\work\<PIER>\SPEC_BBD.json --results automation\work\<PIER>\V2_BATCH<n>_result.json --allow-partial
        ```
     5. Hanya setelah **`VERDICT: PASS` (exit code 0)**, ubah `"commit": true` dan commit batch `n`.

## 3. Syarat Lapor Selesai (`DONE`)
Sebelum melapor selesai ke Orchestrator, jalankan validasi penuh seluruh batch:
```powershell
py automation\validate_v21.py --spec automation\work\<PIER>\SPEC_BBD.json --results automation\work\<PIER>\V2_BATCH1_result.json automation\work\<PIER>\V2_BATCH2_result.json automation\work\<PIER>\V2_BATCH3_result.json automation\work\<PIER>\V2_BATCH4_result.json
```
Sertakan output **`VERDICT: PASS`** + rentang `ElementId` + total `elems / sets / varying / bars / mass_kg` dalam laporan akhir. Jika **`VERDICT: FAIL`**, perbaiki semua baris `[FAIL]` terlebih dahulu — jangan melapor selesai.
