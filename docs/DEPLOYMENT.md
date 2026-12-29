# Deployment Guide

## Prerequisites
- Docker Engine & Docker Compose
- NVIDIA Container Toolkit (Optional, for GPU acceleration in the worker)
- 16GB+ RAM (Recommended if using AI conversion)
- 10GB+ Disk Space

## Configuration
Environment variables are managed via `docker-compose.yml`. For production, it is recommended to create a `.env` file (though direct editing of compose args works too).

### Core Variables
| Variable | Description | Default |
|----------|-------------|---------|
| `SECRET_KEY` | Flask session secret. **Required**: the web app refuses to start without it, and in production the placeholders `change-me-in-production`, `insecure-default` and `dev-only` are rejected | none |
| `MASTER_ENCRYPTION_KEY`, `CELERY_SIGNING_KEY` | Encryption master key (files are not yet encrypted at rest, see [ARCHITECTURE.md](ARCHITECTURE.md) §6.3) and Celery signing key. Required when `FLASK_ENV=production` (the default); ephemeral keys are generated otherwise | none |
| `REDIS_PASSWORD`, `MCP_SECRET` | Redis `requirepass` and MCP bearer token, consumed by `docker-compose.yml` | none (set in `.env`) |
| `MAX_CONTENT_LENGTH` | Max file upload size (Bytes), from `config.py` | `209715200` (200 MB) |
| `OCR_MODE` | `on_demand` or `cpu_only` (see step 3) | `on_demand` |
| `REDIS_METADATA_URL` | Redis DB for job tracking | `redis://redis:6379/1` |
| `CELERY_BROKER_URL` | Redis DB for task queue | `redis://redis:6379/0` |

## Production Deployment Steps

1.  **Clone the Repository**
    ```bash
    git clone https://github.com/aerocristobal/DocuFlux.git
    cd DocuFlux
    ```

2.  **Set Secure Secrets**
    Copy `.env.example` to `.env` and set real values (do not leave the `change-me-*` placeholders). Alternatively, edit the `web` service in `docker-compose.yml`:
    ```yaml
    environment:
      - SECRET_KEY=your-super-secure-random-string
    ```

3.  **GPU Configuration (Optional but Recommended)**
    To enable fast PDF conversions with Marker, ensure NVIDIA drivers are installed and the container runtime is configured. Under Marker v2 the worker is a thin client: model weights live in the shared `surya-vlm` inference server, which owns the GPU. The worker attaches via `SURYA_INFERENCE_URL`. See [BUILD.md](../BUILD.md) for GPU vs CPU build profiles.

    By default (`OCR_MODE=on_demand`) the `surya-controller` starts `surya-vlm` when a Marker job needs it and stops it after `SURYA_IDLE_TIMEOUT_MINUTES` (default 15) of inactivity, so an `exited` `surya-vlm` is normal. Set `OCR_MODE=cpu_only` to never load it, and set `ADMIN_API_SECRET` to use the manual load/unload admin API. See [CONFIGURATION.md](CONFIGURATION.md) and ARCHITECTURE §7.3. The lifecycle is Compose-only; Kubernetes keeps `surya-vlm` always-on.
    ```yaml
    # In docker-compose.gpu.yml — the surya-vlm service owns the GPU;
    # the worker also reserves a device for local PDF/SLM processing.
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
    ```

4.  **Start Services**
    ```bash
    docker-compose up -d --build
    ```
    The base file is the GPU topology: it starts `redis`, `web`, `worker` (heavy lane, `gpu` queue), `worker-light` (Pandoc, OCR, metadata, maintenance), `beat`, `mcp-server`, `surya-vlm`, and the Surya lifecycle services `surya-controller` and `docker-socket-proxy`. On a CPU-only host add the CPU overlay, which also sets `OCR_MODE=cpu_only`:
    ```bash
    docker-compose -f docker-compose.yml -f docker-compose.cpu.yml up -d --build
    ```
    The CPU overlay moves `surya-vlm`, `surya-controller` and `docker-socket-proxy` to a never-activated profile, so nothing on a CPU host touches the Docker socket or a GPU.

5.  **Scaling Workers**
    To handle more concurrent jobs, you can scale the worker container:
    ```bash
    docker-compose up -d --scale worker=3
    ```
    *Note: each scaled worker is a thin Marker client, so worker memory stays modest — but all workers share the single `surya-vlm` inference server, so inference throughput and VRAM are the bottleneck for concurrent AI jobs. Stick to 1 GPU worker for AI tasks or size the server accordingly.*

## Apple Silicon Macs

Docker on macOS cannot reach the Apple GPU. `scripts/run-mac.sh` therefore runs the OCR model and `surya-controller` directly on the Mac and everything else in containers (`docker-compose.mac.yml`).

**Requirements:** an Apple Silicon Mac with at least 16 GB of memory (tested on an M1 Max with 32 GB), Docker Desktop with Compose 2.24+, Python 3.11+, and `brew install llama.cpp`.

```bash
# Must be set: REDIS_PASSWORD, SECRET_KEY, MASTER_ENCRYPTION_KEY, CELERY_SIGNING_KEY, MCP_SECRET
op run --env-file=<file> -- ./scripts/run-mac.sh
```

The first run builds the images and downloads about 1.5 GB of weights. The app opens on `http://localhost:5080`, because AirPlay uses port 5000. Keep the terminal open: Ctrl-C stops the OCR engine and prints the command that stops the containers. On-demand loading, idle unload and the dashboard controls work as they do on NVIDIA.

### Speed and limits

Measured on an M1 Max with llama.cpp: about 8 seconds per page for digital PDFs and 12 to 28 for dense scans. There is no page limit: PDFs over 25 pages are converted 25 pages at a time, as separate runs of the same job, so `MARKER_TIME_LIMIT_SECONDS` (45 minutes here) applies to each batch rather than the whole document. Other queued jobs can run between batches. When the batches are joined, tables, paragraphs and code blocks split at a boundary are merged, and headings from a PDF's text layer are ranked again across the whole document. What was found is listed under `batch_boundaries` in `metadata.json`; tables whose column counts differ are left as they are and reported in the job's `batch_warnings`.

Where a PDF has bookmarks that match its headings, heading levels come from the bookmarks instead, for documents of any length.

Marker can keep only the first line of a table cell that holds several paragraphs or bullets. For ruled tables in a PDF with a text layer, the cells are read from the PDF instead, when that keeps every word Marker had and adds text or rejoins a split table. Scanned pages, borderless tables and `force_ocr` jobs are left as Marker wrote them.

A failed batch is retried once. If it fails again, the finished batches are kept for 24 hours, and **Retry** in the web UI continues from the first unfinished one. `MARKER_MODE=fast` is quicker for digital PDFs, but uses the OCR model only where a page has no usable text.

If the engine does not start, check `~/.cache/docuflux/llama-server.log`.

### External inference server (beta, optional)

By default the Mac uses llama.cpp and never contacts another model server. You can opt in to using an [oMLX](https://github.com/jundot/omlx) server you already run. This is beta: it may change, and it is not recommended for documents you rely on.

| `SURYA_ENGINE` | Behavior |
|---|---|
| `llamacpp` (default) | Official GGUF weights, run by a `llama-server` that the controller starts and stops |
| `auto` (beta) | Uses oMLX if it is running, has the model and reads a test page correctly. Otherwise uses llama.cpp and says why |
| `omlx` (beta) | Your oMLX server, or an error if it is not usable |

Set `OMLX_API_KEY` and place an MLX build of `surya-ocr-2` in a folder named `surya-ocr-2` in oMLX's model directory. Only that model is loaded and unloaded; oMLX itself is never stopped.

> **oMLX 0.8.9 does not pass the test page.** Its transformers version decodes this model's accented characters incorrectly, and some pages come back empty. Until an oMLX update fixes this, `auto` uses llama.cpp and `omlx` stops with an error.

## Upgrading

### Breaking upgrade: Ubuntu 26.04 and Python 3.15 workers

The worker images moved from Ubuntu 22.04 to 26.04. Plan this upgrade; do not
just restart into it.

**What changes**

| Change | Effect |
|---|---|
| GPU base image is CUDA 13.5 | A GPU host needs a driver that supports CUDA 13.5 or higher, including hosts already on the earlier 26.04 images (CUDA 13.3). Check the "CUDA Version" that `nvidia-smi` reports **before** upgrading |
| Python 3.15, `torch` 2.16.0 | All images must be rebuilt; anything added on top of the old images needs rebuilding too |
| Pandoc 3.7 (was 2.9) | Most text outputs differ in formatting. GFM inline math is written as ``$`…`$`` |
| `appuser` is fixed at UID and GID 999 | No action if you upgrade from a 22.04 install. See below if you ran an earlier 26.04 build |

**Migration**

1. Let running jobs finish.
2. Get the new code: `git pull`.
3. Stop the stack: `docker compose stop`. Use the same `-f` files (and `-p` name)
   in every command here as you use to run the stack.
4. Rebuild all images: `docker compose build`.
5. Only if you ran an earlier 26.04 build, restore file ownership (next section).
6. Start: `docker compose up -d` (on a Mac, `./scripts/run-mac.sh`).
7. Check that every service is healthy with `docker compose ps`, then convert a
   test file.

**Rolling back:** check out the previous release and rebuild. 22.04 images also
use UID 999, so no ownership change is needed.

### If you ran an earlier 26.04 build

26.04 worker images built before UID 999 was fixed ran as UID 994. The symptom
on an upgraded install was `beat` restarting with `PermissionError` on
`celerybeat-schedule`. Files and volumes written by those images, or changed to
suit them, belong to 994 and must be given back, after step 4 and before step 6.
The services drop Linux capabilities, hence the `--cap-add` flags:

```bash
# beat's schedule volume and ./data
docker compose run --rm --no-deps --user 0 --cap-add CHOWN --cap-add DAC_READ_SEARCH \
  --entrypoint chown beat -R 999:999 /app/celerybeat /app/data

# Apple Silicon only: the model cache volume
docker compose -f docker-compose.yml -f docker-compose.mac.yml run --rm --no-deps --user 0 \
  --cap-add CHOWN --cap-add DAC_READ_SEARCH --entrypoint chown worker -R 999:999 /app/.cache
```

Kubernetes: `deploy/k8s` sets `runAsUser` for the web and worker pods, which
overrides the image's UID, so no ownership change is needed there.

## Keeping cloudflared up to date

`scripts/update-cloudflared.py` upgrades a `cloudflared` container that you
started yourself with `docker run`. It runs on the Docker host, not in a
container.

- It pulls `cloudflare/cloudflared:latest` at most once every 15 days.
- When a newer image is waiting, it upgrades only if no job is queued or running
  and both workers answer. Otherwise it tries again on the next run. Page views
  and downloads do not count as jobs.
- The new connector starts next to the old one, with the same network, user,
  limits, environment and command. The old one is stopped once the new one has
  registered, and kept as `<name>-old` until the next upgrade.
- If the new connector does not register, the old one stays and that release is
  not tried again.
- It refuses a container managed by Compose, or one with settings it would not
  carry over (published ports, capabilities and the like).

On a Linux host with systemd, as a user who can run `docker`:

```bash
python3 scripts/update-cloudflared.py --dry-run --force-check   # changes no container
mkdir -p ~/.config/systemd/user
cp deploy/cloudflare/systemd/* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now docuflux-cloudflared-update.timer
loginctl enable-linger "$USER"   # keep the timer running after you log out
journalctl --user -u docuflux-cloudflared-update   # what it did
```

The service file expects the checkout in `~/projects/DocuFlux`. Use
`--container` and `--project` if your names differ from
`docuflux-cloudflare-tunnel-1` and `docuflux`.

To roll back an upgrade, disable the timer first, or it will upgrade again:

```bash
systemctl --user disable --now docuflux-cloudflared-update.timer
docker rm -f docuflux-cloudflare-tunnel-1
docker rename docuflux-cloudflare-tunnel-1-old docuflux-cloudflare-tunnel-1
docker start docuflux-cloudflare-tunnel-1
```

## Security Considerations
- **Network**: The service listens on port `5000` by default. It is recommended to put this behind a reverse proxy (Nginx/Caddy) with SSL termination. The `docker-compose.cloudflare.yml` tunnel overlay was removed; if you use Cloudflare Tunnel, run `cloudflared` yourself (see `deploy/cloudflare/` and the deprecated [archive/CLOUDFLARE_TUNNEL_SETUP.md](archive/CLOUDFLARE_TUNNEL_SETUP.md)). Set `SESSION_COOKIE_SECURE=true` and `BEHIND_PROXY=true` behind HTTPS.
- **Redis transport**: Redis is on the internal Docker network only, password-protected, plaintext by default. For TLS use the opt-in `docker-compose.tls.yml` overlay (see [CERTIFICATE_MANAGEMENT.md](CERTIFICATE_MANAGEMENT.md)); note it is incomplete and does not work as shipped.
- **Docker socket**: only `docker-socket-proxy` mounts `/var/run/docker.sock` (read-only), on an isolated `internal: true` network shared with `surya-controller`. Its HAProxy allowlist forwards only list and start/stop calls; check it with `deploy/docker-socket-proxy/verify.sh`. It cannot be scoped to a single container, so treat a compromised controller as able to stop or start any container on the host.
- **Data Retention**: Files are automatically cleaned up.
    - Success (Not Downloaded): 1 hour
    - Success (Downloaded): 10 minutes
    - Browser capture (Not Downloaded): 24 hours
    - Browser capture (Downloaded): 1 hour
    - Failure: 5 minutes (browser capture: 1 hour; long PDF that can be resumed: 24 hours)
- **Isolation**: The web and worker images run as a non-root `appuser`, the MCP server as `pwuser` and the controller as UID 10001; services drop all capabilities and set `no-new-privileges`.

## OSCAL Compliance

NIST SP 800-53 Rev 5 compliance artifacts are in `oscal/`:
- `component-definition.json` — Control mappings (AC-2, AC-3, AU-2, SC-8, SC-28)
- `ssp.json` — System Security Plan with implementation evidence

## Health Checks
- **Web UI**: `GET /` (Port 5000)
- **Liveness**: `GET /healthz` — returns `OK` if the process is alive
- **Readiness**: `GET /readyz` — checks Redis connectivity
- **Detailed Health**: `GET /api/health` — component-level status (Redis, disk, GPU, workers)
- **Service Status**: `GET /api/status/services` (JSON)
- **Build Profiles**: See [BUILD.md](../BUILD.md) for GPU/CPU build configuration
