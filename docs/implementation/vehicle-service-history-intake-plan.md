# Vehicle service history: intake plan (stage S)

Plan for steps **S1 Receive upload** and **S2 Detect file type** of the target flow. See
[vehicle-service-history-steps.md](vehicle-service-history-steps.md) for every step and
[HLD section 5](../hld/vehicle-service-history-hld.md) for the flow.

**Status:** built (2026-11-26), S1.1–S1.3, S1.5 and S2.1–S2.7. S1.4 (the 25 MB limit) is unchanged. The "Today"
sections describe the code before this change; see "As built" at the end.

## S1: Receive upload

### Today

Code: `_multipart_input` in [workflows.py](../../src/agent_hub/api/routers/workflows.py).

- `POST /v1/workflows/vehicle-service-history/invoke` takes multipart `documents[]`.
- Limits: at most 20 files (`MAX_FILES`; the workflow input also says `maxItems: 20`) and at most **100 MB for the
  whole request** (`max_upload_bytes` in settings, enforced by the body-size middleware).
- Each file is saved to the tenant's file store for 24 hours (`UPLOAD_TTL_S`). The store computes a SHA-256, but
  the file reference passed into the workflow (`file_id, name, content_type, size, kind`) does not include it.
- **One empty or unsupported file rejects the whole request** with HTTP 415, even when the other files are fine.

### Plan

| # | Change | Why |
|---|---|---|
| S1.1 | Add `sha256` to the file reference and return it in `documents[]` | The DB's `source_documents` skips files already processed by this hash |
| S1.2 | The same file twice in one request: process it once, add an info review item | Avoids reading and classifying the same visits twice |
| S1.3 | Per-file failure: an unsupported or empty file gets `status: "unsupported"` and a review error, the rest continue. Reject the request only when no file is usable | One stray file should not block a good DMS export (open decision 1) |
| S1.4 | Keep 25 MB per request as a setting; raise it only if real scan bundles need more | Large photos and scans can reach the limit (open decision 2) |
| S1.5 | Emit the S1 event: files, bytes per file, SHA-256, duplicates, rejected files | Monitoring |

## S2: Detect file type

### Today

Code: `detect()` in [filetypes.py](../../src/agent_hub/documents/filetypes.py).

- Detection is by content (magic bytes), never by the file name alone: PDF, PNG/JPEG/TIFF/WebP, DOCX/XLSX (zip
  contents), XLS (legacy Office container), UTF-8 text.
- **CSV is told apart from plain text only by the `.csv` extension.**
- Detection runs **twice**: in the router and again in `vehicle.read_table`.
- Routing: `xlsx/xls/csv` → spreadsheet path (T); `pdf/docx/image/txt` → document path (D).

### Plan

| # | Change | Why |
|---|---|---|
| S2.1 | Detect once in the router; `read_table` uses the `kind` from the input instead of detecting again | One answer, one place to monitor |
| S2.2 | Flag a mismatch between extension and content (e.g. `report.xls` that is really HTML or zip) as an info review item | Explains odd results |
| S2.3 | Recognise DMS "Excel" exports that are not real Excel: HTML tables saved as `.xls`, and tab-separated text. Route them to the spreadsheet path | Many dealer systems export this way; to be checked against real Maruti/Hyundai samples |
| S2.4 | Recognise CSV by content (consistent delimiters), not only the `.csv` extension | A `.txt` CSV would otherwise go through Docling and the model |
| S2.5 | Clear error for password-protected Office files ("file is password-protected") | Today they show up as a generic "unsupported" |
| S2.6 | Record the routing decision (`path: "T"` or `"D"`) per file | Shows which path every file took |
| S2.7 | Emit the S2 event: kind, content type, extension, mismatch, path | Monitoring |

## Where the S events come from

The router runs before the workflow, so it cannot emit workflow step events. It attaches the intake facts to
each file reference:

```json
{
  "file_id": "fil_…", "name": "Audi.xlsx", "size": 186923, "sha256": "…",
  "kind": "xlsx", "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "extension": "xlsx", "extension_mismatch": false, "path": "T", "duplicate_of": null
}
```

The first workflow step emits the S1 and S2 events from those facts into `trace[]`, and the router writes one log
line per upload with the request id.

## Tests

- One small fixture per type: pdf, docx, xlsx, xls, csv, txt, image.
- Edge cases: HTML saved as `.xls`, tab-separated text, a CSV named `.txt`, a password-protected xlsx, an empty
  file, the same file twice, 21 files, a request over 25 MB.

## As built

- **Router** ([workflows.py](../../src/agent_hub/api/routers/workflows.py)): every file reference carries
  `sha256`, `extension` and `extension_mismatch` as well as `file_id, name, content_type, size, kind`. One
  `workflow_upload` log line per file (request id, tenant, size, SHA-256, kind, mismatch, skip reason).
- **Per-file skip is opt-in.** A workflow whose input declares `skipped_uploads` gets empty, unsupported and
  password-protected files, and repeated copies (same SHA-256 under the same part name), listed there as
  `{name, size, sha256, kind, extension, extension_mismatch, field, reason, duplicate_of}`; they are not stored.
  The request fails with 415 only when no file is usable. Other workflows keep the old 415 on any bad file.
  `vehicle-service-history` opts in.
- **Detection** ([filetypes.py](../../src/agent_hub/documents/filetypes.py)): new kinds `html` and `encrypted`;
  CSV by content; UTF-16 / Windows-1252 text. `extract()` reads HTML tables (one sheet per top-level table) and
  raises `DOCUMENT_ENCRYPTED` for password-protected files.
- **`vehicle.read_table`** takes the router's `kind` (no second detection), sends `html` to the spreadsheet path,
  returns `size, sha256, extension, extension_mismatch, path` and records them, with `detected_by`, in the step's
  audit details. A password-protected or unsupported file given directly by `file_id` fails the step with a clear
  code (`DOCUMENT_ENCRYPTED`, `UNSUPPORTED_TYPE`).
- **Response**: `documents[]` carries `sha256` and `path`; skipped uploads are listed after the others with their
  reason as `status`. Review items: `UPLOAD_SKIPPED` (warning), `UPLOAD_DUPLICATE` (info), `EXTENSION_MISMATCH`
  (info).
- **Tests**: detection cases (TSV and HTML saved as `.xls`, UTF-16, CSV named `.txt`, prose with commas,
  Windows-1252, password-protected), HTML/TSV extraction, router skip and dedupe, `read_table` with and without
  `kind`, skipped uploads in the response.
- **Known gap**: a `txt`, `csv` or `html` file that is not a service-history table goes to `doc.parse`, which reads
  only PDF, DOCX, XLSX and images, so that step fails. Fix with the document path (D) work.
- `trace[]` is not built yet; the S events are the router log lines and the `tables` step's audit details.

## Open decisions

1. One unsupported file: reject the whole request or skip it and continue? **Built as skip (the recommended
   option), opt-in per workflow; confirm.**
2. Is 25 MB per request enough for scan and photo uploads?
3. Sample exports from one or two more brands (Maruti, Hyundai) are needed to check S2.3 against real files.
