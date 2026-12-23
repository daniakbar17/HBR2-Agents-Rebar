---
name: revit-multi-agent
description: Orkestrasi multi-agent & swarm untuk mengerjakan banyak project Revit 2027 sekaligus (mis. 5 project struktur Design & Build dari boredpile hingga pierhead) dengan Antigravity sebagai Orchestrator dan OpenCode (DeepSeek) / Hermes / /swarm sebagai Builder melalui rvt-broker (FIFO per PID, isolasi target, Document Guard 409). Pakai saat user meminta paralel beberapa project Revit, pakai OpenCode/DeepSeek sebagai builder Revit, atau menggunakan rvt-broker.
---

# Revit Multi-Agent & Swarm Orchestration (`rvt-broker` + OpenCode/DeepSeek)

Panduan baku menjalankan banyak agent paralel terhadap Autodesk Revit 2027 dengan **Antigravity (AGY) sebagai Orchestrator/Auditor** dan **OpenCode (`opencode-go/deepseek-v4.1-flash`), Hermes, atau `/swarm` sebagai Builder** melalui broker lokal **`rvt-broker`**.

## Lokasi Komponen Utama

| Item | Path Absolut |
| :--- | :--- |
| Root `rvt-broker` | `C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\` |
| Daemon HTTP lokal (`127.0.0.1:8787`) | `C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\broker.py` |
| MCP stdio proxy (OpenCode / Hermes) | `C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\mcp_proxy.py` |
| CLI bridge (`/swarm` & shell) | `C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\rvt-broker.cmd` |
| Suite uji *read-only* | `C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\test_broker.py` |
| Playbook 5 project D&B | `C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\SWARM_PLAYBOOK.md` |
| Config OpenCode aktif | `C:\Users\Lenovo\.config\opencode\opencode.json` (`model: opencode-go/deepseek-v4.1-flash`, MCP `rvt-broker`) |

---

## Arsitektur & Batasan Hardware (RAM 16 GB, i5-13450HX 10C/16T)

- **1 `rvt-mcp.exe --target pid:<n>` per PID Revit:** isolasi penuh target (`revit_switch_target`) dan circuit breaker (~50 s) antar jendela Revit.
- **Strict FIFO Lock per PID:** panggilan ke PID yang sama antre berurutan (nol tabrakan transaksi); panggilan ke PID berbeda berjalan **paralel sejati**.
- **Document Guard (`RVT_EXPECT_DOC` / `--expect-doc`):** sebelum eksekusi, memverifikasi dokumen aktif cocok dengan substring pier target; jika tidak cocok → langsung ditolak **HTTP 409 (`DOCUMENT_MISMATCH`)** tanpa menyentuh model.
- **Aturan RAM 16 GB (Case 2B — Tercepat & Stabil):**
  - **Jangan buka 5 jendela Revit sekaligus** (RAM 16 GB akan penuh → swap SSD → hang/crash).
  - Buka **maksimal 2 jendela Revit** secara bersamaan (atau 1 jendela dengan beberapa tab), sementara **5 Builder OpenCode berjalan paralel penuh di tahap offline** (ekstrak DXF + BBS OLE, hitung variasi Design & Build seperti substitusi `D32 → D25`, generate Manifest JSON, validasi offline).

---

## Prosedur Orkestrasi (AGY sebagai Orchestrator)

### 1. Pastikan Daemon `rvt-broker` Aktif & Cek Target Revit
```powershell
& "C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\rvt-broker.cmd" status
```
Jika belum aktif, jalankan `broker.py` dengan `IsDaemon: true` (`python "C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\broker.py" --host 127.0.0.1 --port 8787`), lalu cek target:
```powershell
& "C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\rvt-broker.cmd" targets
```
**Gate wajib:** tampilkan tabel `PID ↔ File .rvt ↔ DXF` dan pastikan mapping disetujui user sebelum dispatch write.

### 2. Dispatch Builder OpenCode (DeepSeek) Paralel
Default model di `opencode.json` adalah `opencode-go/deepseek-v4.1-flash` (bisa override dengan `--model`).

> **Jebakan Windows PowerShell (Wajib):** selalu pipe string kosong **`"" |`** ke `opencode run`, jika tidak OpenCode CLI akan menggantung menunggu piped stdin!

```powershell
$env:RVT_AGENT="opencode-<pier>"
$env:RVT_PID="<pid>"
$env:RVT_EXPECT_DOC="<kode-pier>"   # mis. "P91.S" -> aktifkan Document Guard 409
"" | opencode run --standalone --auto --archived --title "<kode-pier>" "<brief terstruktur>"
```

Untuk **5 project paralel**, luncurkan tiap worker sebagai background task terpisah (`run_command` dengan `WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 300`) — jangan polling dalam loop, tunggu notifikasi selesai.

### 3. Pagar Wajib di Setiap Brief Builder (Khusus DeepSeek / Design & Build)
Sertakan 6 aturan keras ini di prompt setiap builder:
1. **Gunakan HANYA MCP server `rvt-broker`** (dilarang memanggil `rvt-mcp` langsung agar tidak menabrak antrean FIFO).
2. **Dilarang membaca gambar PNG/PDF ke main context** — ekstrak geometri & BBS OLE langsung via Python `ezdxf`.
3. **Fleksibilitas Design & Build:** pakai pipeline **Manifest JSON + Saved Module** (`hbr_bars`, `rebar_poly_exec`, `rebar_manifest_exec`, `rebar_auto`) — jangan hardcode rumus kaku Add-in agar substitusi diameter/jumlah besi (mis. `D32 → D25`) mengikuti BBS & DXF aktual tiap pier.
4. **C# baru wajib validasi offline dulu:** jalankan `csharp_validate.py` + `compile_only: true` sebelum eksekusi ke Revit.
5. **Dilarang `Save` otomatis:** laporkan hasil dalam file JSON/Markdown (`qty`, `berat Revit vs BBS`, `deviasi %`, `CoverViolations`, rentang `Element ID`, status `model belum di-save`).
6. **Finishing standar:** View `{3D}` Wireframe/Fine/Unobscured, filter warna per `RebarBarType` tanpa prefix, `Partition` sesuai kode pier.

### 4. Audit Final oleh Antigravity (Orchestrator)
Setelah semua builder selesai:
1. Cek telemetri `rvt-broker.cmd status` (`total_calls`, `total_errors`, `queue_depth == 0`).
2. Baca output/laporan tiap builder dan verifikasi angka read-back (qty cocok BBS, deviasi berat `±2%`, `CoverViolations = 0`).
3. Sajikan **1 tabel rekap gabungan** seluruh project kepada user + tandai semua model `belum di-save` agar user bisa review & Ctrl+S.

---

## Mode Alternatif: Antigravity `/swarm` Workers via CLI Bridge
Jika memakai `/swarm` (worker tidak otomatis mendapat mount MCP), arahkan worker memanggil `rvt-broker.cmd`:
```powershell
& "C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\rvt-broker.cmd" call `
  --pid <pid> `
  --expect-doc "<kode-pier>" `
  --agent "swarm-<pier>" `
  --tool revit_get_current_view_info `
  --args "{}"
```

## Verifikasi Cepat (Read-Only Smoke Test)
```powershell
python "C:\Users\Lenovo\.gemini\antigravity\scratch\rvt-broker\test_broker.py"
```
Kriteria lulus: 5/5 concurrent FIFO PASS, Document Guard menolak `WRONG_PIER_999` dengan HTTP `409`, dan `mcp_proxy.py --read-only` meloloskan read serta memblokir write.
