# DocuFlux — Product Requirements Document

**Status:** Living document · **Last updated:** 2026-12-28
**Related docs:** [ARCHITECTURE.md](ARCHITECTURE.md) · [API.md](API.md) · [FORMATS.md](FORMATS.md) · [CONFIGURATION.md](CONFIGURATION.md) · [AI_INTEGRATION.md](AI_INTEGRATION.md)

---

## 1. Product Overview

### 1.1 Pitch

DocuFlux is a **self-hostable, privacy-first document conversion service**. It combines three conversion engines — Pandoc (universal, 20+ formats), Marker AI (deep-learning PDF→Markdown with layout awareness), and a local small language model (SLM) for metadata extraction — behind a REST API, a Material Design web UI, and browser extensions for authenticated web capture. An internal Playwright automation service (`mcp-server`) is also deployed.

### 1.2 Problem Statement

- **Cloud converters leak documents.** Sending contracts, medical records, or internal documentation to a SaaS converter is unacceptable for many individuals and organizations.
- **Local tools lack quality AI conversion.** Pandoc alone produces poor results on scanned or layout-heavy PDFs; high-fidelity PDF→Markdown historically required cloud APIs.
- **Automation surfaces are missing.** Most local converters are CLIs or desktop apps with no job queue, no webhooks, no API keys, and no agent integration.

DocuFlux solves all three: documents never leave the deployment, AI conversion runs on local hardware (GPU-accelerated when available), and every capability is exposed through a versioned API.

### 1.3 Product Principles

1. **Data never leaves the deployment.** No external API calls for conversion or metadata extraction. Models run locally (Marker, TinyLlama via llama-cpp-python).
2. **Encrypted by default (not yet met).** The intent is AES-256-GCM for files and job metadata; the modules exist (`shared/encryption.py`, `shared/redis_encryption.py`) but nothing encrypts on write.
3. **Degrades gracefully across hardware.** Full capability on a single NVIDIA GPU; CPU-only deployments retain Pandoc-based conversion (see §9 for the scanned-PDF gap).
4. **Transient by design.** Outputs auto-expire (10 min after download / 1 hour undownloaded / 5 min for failures). DocuFlux is a converter, not a document store.
5. **API-first.** Every UI action maps to a documented REST endpoint ([openapi.yaml](openapi.yaml)).

---

## 2. Goals and Non-Goals

### 2.1 Goals

| Goal | Mechanism |
|------|-----------|
| High-fidelity document conversion, especially PDF→Markdown | Marker AI + hybrid Pandoc/Marker routing |
| API-first automation | REST API v1, `dk_` API keys, webhooks, WebSocket progress |
| Agent integration | REST API and machine-readable API docs (`GET /api`) |
| Authenticated web content capture | Chrome/Firefox extensions with batch session assembly |
| Compliance-ready security posture | NIST SP 800-53 mappings in `oscal/` (component definition + SSP) |
| Runs on commodity hardware | CPU and GPU Docker Compose profiles, an Apple Silicon overlay, Kubernetes manifests with an autoscaled CPU worker |

### 2.2 Non-Goals

- **Multi-tenant SaaS.** DocuFlux is single-deployment, single-trust-domain software. API keys gate access; there is no tenant isolation model.
- **Document storage/management.** Retention is deliberately transient. No folders, search, or versioning.
- **Real-time collaborative editing.** Output is downloaded, not edited in place.
- **Format authoring.** DocuFlux converts; it does not provide editors for the formats it supports.

---

## 3. Personas

### 3.1 Self-Hoster "Sam"

Runs DocuFlux on a homelab or small-org server via the base `docker-compose.yml` (GPU topology) with the `docker-compose.gpu.yml` or `docker-compose.cpu.yml` overlay.

- **Cares about:** setup friction, hardware requirements, upgrade safety, TLS, resource limits.
- **Pains (current):** Marker requires a GPU with at least 16 GB VRAM (CPU-only hosts use Tesseract OCR via `pdf_ocr` and run with `OCR_MODE=cpu_only`); in the default `on_demand` mode the `surya-vlm` server is stopped when idle, so the first Marker job after an idle period waits about 3 minutes for a cold start; Redis TLS is an opt-in overlay that does not yet cover every service.

### 3.2 API Integrator "Ines"

Calls `POST /api/v1/convert` from backend pipelines using `dk_`-prefixed API keys.

- **Cares about:** predictable JSON contracts, webhook reliability, rate limits, error semantics, job latency.
- **Pains (current):** key usage is visible only as `api_key_audit` log lines and `last_used_at` (keys expire after 90 days by default, `API_KEY_DEFAULT_TTL_DAYS`); degraded conversions complete as `completed-with-warnings` with a quality grade and reason codes in the API response.

### 3.3 Extension User "Eva"

Uses the Chrome/Firefox extension (`extension-src/`) to capture authenticated web content (e.g., Kindle Cloud Reader, Percipio/Skillsoft readers) page-by-page into a single document.

- **Cares about:** one-click capture, batch reliability across hundreds of pages, fidelity of the assembled document.
- **Pains (current):** for pages that are pictures, capture quality depends on OCR of screenshots; no per-page quality feedback; sessions cap at 500 pages.

### 3.4 Agent Consumer "Astra"

An LLM agent using the REST API (described for agents at `GET /api`) to convert documents, often feeding downstream RAG pipelines.

- **Cares about:** structured outputs, reliable tool contracts, metadata quality (title/summary/tags) for indexing.
- **Pains (current):** SLM metadata is sampled to a 2,000-token window — long documents get poorer titles/summaries; engine availability depends on `OCR_MODE` and GPU VRAM (read-only `GET /api/v1/admin/surya` and `/api/v1/admin/ocr-settings` expose `mode` and `surya_supported`).

---

## 4. User Journeys

### 4.1 Sam: Install → First Conversion

1. Clone repo, run `./scripts/build.sh auto` (GPU auto-detection).
2. `docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d` (starts `web`, `worker`, `worker-light`, `beat`, `redis`, `mcp-server`, and the Surya lifecycle services `surya-controller` and `docker-socket-proxy`; `surya-vlm` is started on demand).
3. Open `http://localhost:5000`, upload a PDF, select "PDF (High Accuracy)".
4. Watch real-time progress via WebSocket; download Markdown + extracted images as a zip.
5. (Optional) Enable Redis TLS per [CERTIFICATE_MANAGEMENT.md](CERTIFICATE_MANAGEMENT.md). For HTTPS ingress, put a reverse proxy or a Cloudflare Tunnel in front (the Compose tunnel overlay was removed; the old guide is archived and deprecated at [archive/CLOUDFLARE_TUNNEL_SETUP.md](archive/CLOUDFLARE_TUNNEL_SETUP.md)).

### 4.2 Ines: Key → Convert → Webhook → Download

1. Admin issues a key: `POST /api/v1/auth/keys` (Bearer `ADMIN_API_SECRET`).
2. Pipeline uploads: `POST /api/v1/convert` (multipart, `engine=hybrid`), receives `job_id`.
3. Registers callback: `POST /api/v1/webhooks` with `job_id` + URL (SSRF-validated).
4. On completion, webhook fires with status + download URL; pipeline fetches `GET /api/v1/download/{job_id}`.
5. Output auto-expires per retention policy.

### 4.3 Eva: Extension Capture

1. Installs the extension. It finds a local server on port 5000 or 5080; another address is entered in the side panel. No API key is needed.
2. Opens a paywalled/authenticated reader; chooses "Capture this page" or "Auto-capture".
3. The extension creates a capture session (`POST /api/v1/capture/sessions`), then sends pages (text, images, screenshot) one at a time in capture order.
4. Pages that are pictures are read by the chosen OCR engine (GPU: Marker; Basic: Tesseract). On "Finish" the worker assembles one document with YAML front matter.
5. Eva downloads the assembled document.

### 4.4 Astra: API Call → Conversion → Metadata

1. Agent reads `GET /api` and submits a document with `POST /api/v1/convert`.
2. Worker runs the conversion; after a Marker, hybrid or OCR job it queues `tasks.extract_slm_metadata` for title, summary and tags (currently skipped, see §9.2).
3. Agent polls status and downloads the Markdown.

---

## 5. Functional Requirements

### 5.1 Format Conversion (source of truth: `shared/formats.py`, [FORMATS.md](FORMATS.md))

- **FR-1.1** Convert between 20+ formats via Pandoc: Markdown/GFM, HTML, DOCX, ODT, RTF, EPUB 2/3, LaTeX, reStructuredText, AsciiDoc, BibTeX, MediaWiki, Jira, and others.
- **FR-1.2** Validate uploads by magic bytes (PDF `%PDF`, ZIP-based `PK`) and text encoding, not extension alone (`web/validation.py`).
- **FR-1.3** Enforce limits: 200 MB max upload (`MAX_CONTENT_LENGTH`), 500 MB minimum free disk (`MIN_FREE_SPACE`).

### 5.2 AI PDF→Markdown

- **FR-2.0** `pdf_ocr`: CPU-only Tesseract OCR for scanned PDFs, size-routed like Pandoc (never the `gpu` queue). With `OCR_MODE=cpu_only` the Marker formats (`pdf_marker`, `pdf_hybrid`, `pdf_marker_slm`) are rejected with HTTP 409.
- **FR-2.1** `pdf_marker`: Marker AI conversion with layout awareness, table detection, and image extraction. No page limit; PDFs are converted in 25-page batches, each bounded by `MARKER_TIME_LIMIT_SECONDS`; optional `force_ocr` and `include_images` (`use_llm` is rejected).
- **FR-2.2** `pdf_hybrid`: try Pandoc first; if the Story 1.1 quality scorer rates the output below `HYBRID_QUALITY_THRESHOLD` (default 60), fall back to Marker.
- **FR-2.3** `pdf_marker_slm`: Marker followed by SLM refinement of OCR artifacts in 600-word chunks.
- **FR-2.4** Extracted images are written to an `images/` subdirectory with Markdown references rewritten accordingly; multi-file outputs are zipped on download.

### 5.3 Metadata Extraction (SLM)

- **FR-3.1** After Marker, hybrid or OCR success, automatically extract title, summary, and tags via llama-cpp-python (TinyLlama-1.1B by default; configurable via `SLM_MODEL_PATH`).
- **FR-3.2** Metadata is stored in job metadata and returned by the status endpoint as `slm_metadata`.
- **Known limitation:** context is sampled down to 2,000 tokens (`MAX_SLM_CONTEXT`).

### 5.4 Browser Capture Pipeline

- **FR-4.1** Session lifecycle: create → add pages (≤500/session) → finish → assembled document; pages can be removed. Session TTL 24 h.
- **FR-4.2** Each page carries URL, title, text and images (a base64 data URL or an uploaded reference). Pages under 50 characters of text with a screenshot are read by OCR (`ocr_engine`: `auto`, `gpu`, `basic`), in batches of 8 pages on the GPU, else 50.
- **FR-4.3** CORS restricted to `chrome-extension://` and `moz-extension://` origins on capture endpoints only.

### 5.5 Playwright Automation Service (`mcp-server`)

- **FR-5.1** Internal Node.js service (port 8080) exposing Playwright-driven browser actions, authenticated by `MCP_SECRET` bearer token; reachable only from the workers on the internal network. No web route currently queues a task that uses it.

### 5.6 Job Lifecycle

- **FR-6.1** Every conversion is an async job (UUID v4) with statuses PENDING → PROCESSING → SUCCESS/FAILURE, or REVOKED, progress percentage, and stage description.
- **FR-6.2** Real-time updates via Flask-SocketIO; polling via `GET /api/v1/status/{job_id}`.
- **FR-6.3** Webhooks: registered per-job, fired once on completion/failure (no retries), SSRF-guarded URL validation, optional HTTPS enforcement (`WEBHOOK_REQUIRE_HTTPS`).
- **FR-6.4** Retention: outputs deleted 10 min after download, 1 h if never downloaded, 5 min after failure; longer for browser captures and resumable PDFs (Celery Beat, `worker/tasks/maintenance.py`).
- **FR-6.5** Permanently failed tasks land in a Redis dead-letter queue (`dlq:tasks`).

### 5.7 Administration

- **FR-7.1** API key management: create/revoke `dk_` keys via `/api/v1/auth/keys` (admin bearer auth); keys stored in Redis as `apikey:<key>`.
- **FR-7.2** Configuration via Pydantic Settings (`config.py`): env vars → `.env` → Docker secrets, with `SecretStr` for sensitive values.
- **FR-7.3** Health endpoints: `/healthz` (liveness), `/readyz` (readiness), `/api/health` (detailed: Redis, disk, GPU, workers, model cache).
- **FR-7.4** Surya lifecycle (Compose): `OCR_MODE=on_demand` (default) starts `surya-vlm` for Marker jobs and unloads it after `SURYA_IDLE_TIMEOUT_MINUTES` (default 15) idle; admins can load/unload manually (`POST /api/v1/admin/surya`, `ADMIN_API_SECRET` bearer) and change mode/timeout at runtime (`PUT /api/v1/admin/ocr-settings`). See [ARCHITECTURE.md](ARCHITECTURE.md) §7.3.

---

## 6. Non-Functional Requirements

### 6.1 Performance

| Metric | Target | Current state |
|--------|--------|---------------|
| Pandoc conversion (typical doc) | < 30 s | Met; 500 s subprocess timeout |
| Marker PDF→Markdown | < 20 min hard limit | 1200 s task limit; throughput unmeasured |
| Time-to-first-conversion (cold worker) | < 60 s | Met when `surya-vlm` is already running: workers attach in ~1 s (benchmark: 0.8 s vs 72 s model load on v1). After an idle unload (`on_demand`) the first Marker job pays a vLLM cold start of about 3 minutes (limit `SURYA_COLD_START_TIMEOUT_SECONDS`, default 600) |
| Status endpoint latency | p95 < 200 ms | Per `tests/load/locustfile.py` SLA |
| Conversion request handling | p95 < 2 s (enqueue) | Per locustfile SLA |
| Error rate under load | < 1% | Per locustfile SLA |
| Concurrency | 1 conversion at a time per worker | `pool=solo`; Pandoc/OCR/maintenance run on `worker-light` so Marker no longer blocks them, but Marker jobs queue behind each other on the `gpu` lane |

### 6.2 Security & Privacy

- AES-256-GCM encryption at rest for uploads, outputs, and Redis job metadata. **Not met:** nothing is encrypted on write.
- No outbound calls during conversion (model weights fetched at build/startup only).
- Non-root containers, dropped capabilities, `no-new-privileges`, noexec tmpfs.
- CSRF protection, rate limiting (1000/day, 200/hour defaults; `CONVERT_RATE_LIMIT` `200 per hour` on conversion endpoints), SSRF guards on webhooks.
- The Docker socket is reachable only by `docker-socket-proxy`, which forwards a minimal allowlist (list containers, start/stop) on an isolated `control` network.
- **Known gaps:** Redis TLS is an opt-in overlay that does not work as shipped; nothing encrypted at rest; the socket proxy cannot scope start/stop to a single container (see [ARCHITECTURE.md](ARCHITECTURE.md) §9).

### 6.3 Deployability

- Docker Compose: base (GPU topology), `cpu` overlay (≤3 GB image, no Marker, no Surya services), `gpu` overlay (CUDA 13.5.1, ~15 GB), `tls` overlay (opt-in Redis TLS).
- Kubernetes: namespace, Redis Deployment, web Deployment (2 replicas), CPU (autoscaled 1–10) and GPU workers, beat, NetworkPolicies (`deploy/k8s/`). The manifests are not validated in CI.
- HTTPS ingress is operator-managed (reverse proxy or Cloudflare Tunnel run outside Compose; the Compose tunnel overlay was removed).

### 6.4 Compliance

- NIST SP 800-53 control mappings (AC-2, AC-3, AU-2, SC-8, SC-28) maintained as OSCAL artifacts (`oscal/component-definition.json`, `oscal/ssp.json`), schema-validated in CI (`.github/workflows/oscal-validate.yml`).

### 6.5 Observability

- Prometheus metrics: conversion counts/durations/failures by format, GPU utilization, queue depth (defined in `worker/metrics.py`, not currently served); HTTP metrics on the web `/metrics`; Grafana dashboard ([grafana-dashboard.json](grafana-dashboard.json)); alert rules ([ALERTING.md](ALERTING.md)).
- Structured JSON logging in the web tier (with request-ID correlation) and the worker tier (`shared/logging_config.py`).

---

## 7. Quality Bar: Definition of "Good Conversion"

A conversion is *good* when the output preserves: readable body text (no garbage-character runs), document structure (headings at correct levels), tables (well-formed Markdown pipe tables), images (extracted and referenced), and ordering (no shuffled or dropped pages).

**Current state: measurable since Backlog Epic 1.** Every conversion is scored by `shared/quality.py` (word density, headings, table well-formedness, garbage ratio, empty pages, and — since marker 2 — `excess_output` and `repetitive_output` guards against VLM degeneration). The grade and reason codes are persisted in job metadata and surfaced in API responses and webhooks; degraded jobs complete as `completed-with-warnings` rather than plain success. The scorer also drives hybrid routing (`HYBRID_QUALITY_THRESHOLD`).

---

## 8. Success Metrics

| Metric | Definition | Baseline | Target |
|--------|-----------|----------|--------|
| Conversion success rate | completed / (completed + failed) | Trackable via `docuflux_conversion_total` | > 98% |
| Silent-degradation rate | jobs marked completed whose output scores "poor" | Measurable since Epic 1 (quality grade in job metadata); baseline not yet recorded | < 2% |
| Scanned-PDF support on CPU | scanned PDFs producing readable output on CPU profile | Tesseract `pdf_ocr` shipped; coverage not yet measured | > 90% |
| p95 job latency by engine | enqueue → completed | Unmeasured | Establish, then improve |
| Capture session success rate | sessions assembled without page loss | Untracked | > 99% |
| Security gate coverage | CI gates: lint, SAST, container scan, SBOM | CI runs Bandit (SAST) and generates an SBOM; lint/container-scan status not re-verified | 4 of 4 |

---

## 9. Current State vs Roadmap

### 9.1 Shipped Capabilities

| Capability | Status |
|------------|--------|
| Pandoc conversion, 20+ formats | ✅ Shipped |
| Marker AI PDF→Markdown (GPU) | ✅ Shipped |
| Hybrid Pandoc→Marker routing | ✅ Shipped (quality-score threshold, `HYBRID_QUALITY_THRESHOLD`) |
| CPU OCR (Tesseract, `pdf_ocr`) and `OCR_MODE` | ✅ Shipped |
| On-demand Surya lifecycle (Compose) | ✅ Shipped (`surya-controller` + hardened `docker-socket-proxy`) |
| Light-lane worker (`worker-light`) | ✅ Shipped |
| SLM metadata extraction | ⚠️ Built, not running (model not loaded in the Celery worker) |
| Browser extension capture | ✅ Shipped |
| Playwright automation service | ✅ Deployed; not used by any web route |
| API keys, webhooks, WebSocket progress | ✅ Shipped |
| Encryption at rest | ⚠️ Modules built, not applied |
| Prometheus/Grafana observability | ⚠️ JSON logs and web HTTP metrics shipped; worker metrics not served |
| K8s + Compose deployment | ✅ Shipped |

### 9.2 Known Limitations

1. **Marker needs a 16 GB+ NVIDIA GPU** — CPU-only deployments use Tesseract (`pdf_ocr`, `OCR_MODE=cpu_only`), which is lower fidelity than Marker.
2. **Cold start** — in `on_demand` mode the first Marker job after an idle unload waits about 3 minutes for `surya-vlm`.
3. **On-demand lifecycle is Compose-only** — Kubernetes keeps `surya-vlm` always-on.
4. **Marker jobs are serialized** per GPU worker (`pool=solo`, concurrency 1).
5. **SLM metadata sampled** to 2,000 tokens.
6. **Redis TLS** is an opt-in overlay that does not yet cover `worker-light` or `surya-controller`.
7. **Socket proxy scope** — `docker-socket-proxy` cannot restrict start/stop to one container (availability risk only; see [ARCHITECTURE.md](ARCHITECTURE.md) §9).
8. **Gaps between intent and code** — no encryption at rest, worker metrics not served, SLM not loaded in the Celery worker, web UI OCR checkboxes not sent, webhooks not retried. See [ARCHITECTURE.md](ARCHITECTURE.md) §9.

### 9.3 Roadmap

Open work is tracked with `mote` (`mote ls --ready`). The original six-epic improvement backlog has mostly shipped and is archived at [archive/BACKLOG.md](archive/BACKLOG.md). The on-demand Surya lifecycle is documented in [ARCHITECTURE.md](ARCHITECTURE.md) §7.3.

---

## 10. Open Questions & Risks

| # | Question / Risk | Impact |
|---|-----------------|--------|
| 1 | The worker GPU image is on CUDA 13.5.1 (`worker/Dockerfile`); the `llama-cpp-python[cuda]` wheel variant must keep matching it on any CUDA bump. The PyTorch wheel index in the GPU build is still `cu118`. | SLM GPU acceleration compatibility |
| 2 | Should TinyLlama be replaced by a stronger small model (e.g., Qwen/Phi class) for metadata? | Metadata quality vs CPU/VRAM budget |
| 3 | The SLM cleanup pass rejoins text by words, which loses Markdown line structure. Should it chunk by block? | Tables and headings in SLM output |
| 4 | Marker license/upstream cadence — upgraded to 2.0.0 (v2 client/server model); upgrade policy undefined. | Supply-chain and quality drift |
| 5 | Eventlet is in maintenance mode upstream; Flask-SocketIO async-mode migration may be needed. | Web tier rearchitecture risk |
| 6 | No SLO ownership: metrics exist but no alert thresholds are enforced as commitments. | Operational ambiguity |
