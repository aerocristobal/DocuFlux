# DocuFlux API Reference (AI Agent Optimized)

Machine-readable API documentation for AI coding agents.
Base URL: `{{ base_url }}`

## Quick Start

1. **Create an API key** → `POST /api/v1/auth/keys`
2. **Submit a conversion** → `POST /api/v1/convert` (multipart: file + to_format)
3. **Poll for completion** → `GET /api/v1/status/<job_id>` (or register a webhook)
4. **Download the result** → `GET /api/v1/download/<job_id>`

## Authentication

Conversion, download, webhook and metadata endpoints use the `X-API-Key` header; key management and admin writes use `Authorization: Bearer <ADMIN_API_SECRET>`. Status, formats, capture and health endpoints are open (IP-rate-limited).

```
X-API-Key: dk_...
```

### Create a key

```
POST /api/v1/auth/keys
Content-Type: application/json

{"label": "my-integration", "expires_in_days": 30}
```

This call needs `Authorization: Bearer <ADMIN_API_SECRET>`. `expires_in_days` is optional (default 90).

Response (201):
```json
{"api_key": "dk_...", "created_at": "1709000000.0", "label": "my-integration", "expires_at": "1711592000.0"}
```

Store the key — it is not shown again.

### Revoke a key

```
DELETE /api/v1/auth/keys/<key>
```

## Endpoint Reference

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| POST | `/api/v1/auth/keys` | Admin | Create API key |
| DELETE | `/api/v1/auth/keys/<key>` | Admin | Revoke API key |
| POST | `/api/v1/convert` | API key | Submit conversion job |
| GET | `/api/v1/status/<job_id>` | No | Poll job status |
| GET | `/api/v1/download/<job_id>` | API key | Download result |
| GET | `/api/v1/formats` | No | List supported formats |
| POST | `/api/v1/webhooks` | API key | Register webhook for job notifications |
| GET | `/api/v1/webhooks/<job_id>` | API key | Get registered webhook for a job |
| POST | `/api/v1/jobs/<job_id>/extract-metadata` | API key | Trigger SLM metadata extraction (currently ends `SKIPPED`) |
| POST | `/api/v1/capture/sessions` | No | Create browser capture session |
| POST | `/api/v1/capture/sessions/<id>/pages` | No | Submit captured pages |
| POST | `/api/v1/capture/sessions/<id>/images` | No | Upload a capture image |
| POST | `/api/v1/capture/sessions/<id>/finish` | No | Finish session, queue conversion |
| GET | `/api/v1/capture/sessions/<id>/status` | No | Capture session status |
| DELETE | `/api/v1/capture/sessions/<id>/pages/<page_sequence>` | No | Remove a captured page |
| GET | `/api/v1/capture/health` | No | Reachability check |
| GET | `/api/v1/admin/dlq` | Admin | Dead letter queue contents |
| GET | `/api/v1/admin/captures` | Admin | Global capture index |
| GET | `/api/v1/admin/surya` | No | Surya VLM lifecycle state |
| POST | `/api/v1/admin/surya` | Admin | Load (pin) or unload Surya: `{"action": "load"|"unload"}` |
| GET | `/api/v1/admin/ocr-settings` | No | OCR mode and idle timeout |
| PUT | `/api/v1/admin/ocr-settings` | Admin | Update `{"mode": "cpu_only"|"on_demand", "idle_timeout_min": int>=1}` |
| GET | `/healthz`, `/readyz`, `/api/health`, `/api/status/services` | No | Health and service status |

Admin = `Authorization: Bearer <ADMIN_API_SECRET>` (401 missing, 403 wrong, 503 if unset). API key = `X-API-Key`.

### OCR mode and Surya

Marker conversions (`engine=marker`, `hybrid`, `marker_slm`) need the Surya VLM (GPU, >= 16 GB VRAM). In `cpu_only` mode they return `409` (`AI engine disabled (OCR mode is cpu_only); use the OCR engine instead`). In `on_demand` mode (default) they are accepted and request a Surya load; it is unloaded after `idle_timeout_min` of inactivity unless pinned by `POST /api/v1/admin/surya {"action":"load"}`. That call returns `202` with `{state, desired, pinned, surya_supported, mode, idle_timeout_min}`; `409` if the host lacks a supported GPU or the mode is `cpu_only`. State (`stopped|starting|running|stopping|error`) is also in `GET /api/status/services` as `surya_state` (plus `ocr_mode`, `idle_timeout_min`, `surya_supported`) and pushed on the `surya_state_update` Socket.IO event.

### POST /api/v1/convert

Multipart form data:

| Field | Required | Description |
|-------|----------|-------------|
| file | Yes | The document file |
| to_format | Yes | Target format key (e.g. `markdown`, `docx`, `pdf`) |
| from_format | No | Source format key (auto-detected from extension if omitted) |
| engine | No | `pandoc` (default); for PDF input also `marker`, `hybrid`, `marker_slm` or `ocr` (Tesseract) |
| force_ocr | No | `true` forces OCR in the Marker engines (default: false) |
| include_images | No | Keep images extracted by the Marker engines (default: true) |
| pandoc_options | No | JSON object of Pandoc options (engine=pandoc only). See [Pandoc Options](#pandoc-options-reference) |

Response (202):
```json
{
  "job_id": "550e8400-e29b-41d4-a716-446655440000",
  "status": "queued",
  "status_url": "/api/v1/status/550e8400-e29b-41d4-a716-446655440000",
  "created_at": "2026-02-01T19:42:10Z"
}
```

### GET /api/v1/status/<job_id>

Response (200):
```json
{
  "job_id": "...",
  "status": "success",
  "progress": 100,
  "filename": "document.pdf",
  "from_format": "pdf_marker",
  "metadata": {"pages": 3, "images_extracted": 2, "tables_detected": 1},
  "to_format": "markdown",
  "engine": "marker",
  "created_at": "...",
  "download_url": "/api/v1/download/...",
  "is_multifile": false,
  "file_count": 1
}
```

### GET /api/v1/download/<job_id>

Returns the converted file directly. Multi-file outputs are returned as a ZIP archive.

### GET /api/v1/formats

Returns a JSON object with `input_formats`, `output_formats` and `conversions`.

### POST /api/v1/webhooks

```json
{"job_id": "<uuid>", "webhook_url": "https://example.com/hook"}
```

When the job completes (SUCCESS or FAILURE), DocuFlux POSTs a JSON payload (`job_id`, `status`, `timestamp`, plus `download_url` or `error`) to the registered URL once, with no retries.

## Supported Formats

### Input formats
{% for f in formats_in %}
- `{{ f }}`
{% endfor %}

### Output formats
{% for f in formats_out %}
- `{{ f }}`
{% endfor %}

## Status Values

| Status | Meaning |
|--------|---------|
| `pending` | Job accepted, waiting for worker (the submit response says `queued`) |
| `processing` | Conversion in progress |
| `success` | Done — download available |
| `completed-with-warnings` | Done, but the output scored `poor`; see `quality` |
| `revoked` | Cancelled |
| `capturing` | Browser capture still receiving pages |
| `failure` | Conversion failed — `error` field has details |

## Rate Limits

- **1000 requests/day** per IP
- **200 requests/hour** per IP
- API key creation: **10/hour**
- Key revocation: **30/hour**
- Webhook registration: **60/hour**
- Admin Surya/OCR-settings: reads **60/minute**, writes **30/minute**

## Curl Examples

```bash
# 1. Create an API key
curl -s -X POST {{ base_url }}/api/v1/auth/keys \
  -H "Authorization: Bearer $ADMIN_API_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"label": "ai-agent"}'

# 2. Convert a PDF to Markdown
curl -s -X POST {{ base_url }}/api/v1/convert \
  -H "X-API-Key: dk_..." \
  -F "file=@document.pdf" \
  -F "engine=marker" \
  -F "to_format=markdown"

# 3. Poll status (replace JOB_ID)
curl -s {{ base_url }}/api/v1/status/JOB_ID

# 4. Download result
curl -s -OJ -H "X-API-Key: dk_..." {{ base_url }}/api/v1/download/JOB_ID

# 5. Convert DOCX to HTML
curl -s -X POST {{ base_url }}/api/v1/convert \
  -H "X-API-Key: dk_..." \
  -F "file=@report.docx" \
  -F "to_format=html"

# 6. Register a webhook instead of polling
curl -s -X POST {{ base_url }}/api/v1/webhooks \
  -H "X-API-Key: dk_..." \
  -H "Content-Type: application/json" \
  -d '{"job_id": "JOB_ID", "webhook_url": "https://example.com/hook"}'

# 7. List supported formats
curl -s {{ base_url }}/api/v1/formats
```

## Pandoc Options Reference

When using `engine=pandoc`, you can pass a `pandoc_options` JSON object to control Pandoc behavior. For PDF output, CJK font defaults (`xelatex`, `Noto Sans CJK SC`) apply automatically unless overridden.

| Key | Pandoc Flag | Type | Constraint |
|-----|-------------|------|------------|
| `pdf_engine` | `--pdf-engine` | enum | `xelatex`, `lualatex`, `pdflatex`, `tectonic`, `wkhtmltopdf` |
| `toc` | `--toc` | bool | |
| `toc_depth` | `--toc-depth` | int | 1–6 |
| `number_sections` | `--number-sections` | bool | |
| `highlight_style` | `--highlight-style` | enum | `pygments`, `tango`, `espresso`, `zenburn`, `kate`, `monochrome`, `breezedark`, `haddock` |
| `listings` | `--listings` | bool | |
| `dpi` | `--dpi` | int | 72–600 |
| `columns` | `--columns` | int | 1–200 |
| `standalone` | `--standalone` | bool | |
| `wrap` | `--wrap` | enum | `auto`, `none`, `preserve` |
| `strip_comments` | `--strip-comments` | bool | |
| `shift_heading_level_by` | `--shift-heading-level-by` | int | -5 to 5 |
| `variables` | `--variable` | object | Keys: `mainfont`, `CJKmainfont`, `monofont`, `fontsize`, `geometry`, `linestretch`, `margin-left`, `margin-right`, `margin-top`, `margin-bottom`, `papersize`, `documentclass` |
| `metadata` | `--metadata` | object | Keys: `title`, `author`, `date`, `lang`, `subject`, `description` |

### Example with Pandoc options

```bash
curl -s -X POST {{ base_url }}/api/v1/convert \
  -H "X-API-Key: dk_..." \
  -F "file=@report.md" \
  -F "to_format=pdf" \
  -F 'pandoc_options={"toc": true, "number_sections": true, "variables": {"fontsize": "11pt", "geometry": "margin=0.75in"}}'
```

**Security note:** Options like `--filter`, `--lua-filter`, `--template`, and `--include-*` are deliberately excluded to prevent arbitrary file reads or code execution.

## Error Responses

All errors return JSON with an `error` field:
```json
{"error": "description of what went wrong"}
```

Common HTTP status codes: 400 (bad request), 404 (not found), 410 (expired), 401/403 (missing, expired or invalid key), 409 (OCR mode cpu_only / state conflict), 422 (unsupported format), 429 (rate limited), 507 (storage full).
