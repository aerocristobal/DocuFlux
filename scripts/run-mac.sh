#!/usr/bin/env bash
# Run DocuFlux on an Apple Silicon Mac with the OCR model on the Mac's GPU.
#
#   op run --env-file=<file> -- ./scripts/run-mac.sh
#
# Required environment: REDIS_PASSWORD, SECRET_KEY, MASTER_ENCRYPTION_KEY,
#   CELERY_SIGNING_KEY, MCP_SECRET
# Optional:
#   SURYA_ENGINE   llamacpp (default)
#                  BETA, opt-in: omlx (your own oMLX server) | auto (oMLX if it
#                  passes a test page, else llamacpp)
#   Beta only: OMLX_API_KEY, OMLX_URL (http://127.0.0.1:8000), OMLX_MODEL (surya-ocr-2)
#   WEB_PORT (5080), MAC_REDIS_PORT (6390), LLAMA_PORT (8011)
#
# Ctrl-C stops the model server and its controller. The containers keep running;
# stop them with the command printed at exit.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CACHE="$HOME/.cache/docuflux"
WEIGHTS="$CACHE/surya-ocr-2-gguf"
REPO="https://huggingface.co/datalab-to/surya-ocr-2-gguf/resolve/9e84705eba309a1db6799078fb55566bade873c2"
COMPOSE=(docker compose -f "$ROOT/docker-compose.yml" -f "$ROOT/docker-compose.mac.yml")

die() { echo "Error: $*" >&2; exit 1; }

[ "$(uname -sm)" = "Darwin arm64" ] || die "this script is for Apple Silicon Macs."
for var in REDIS_PASSWORD SECRET_KEY MASTER_ENCRYPTION_KEY CELERY_SIGNING_KEY MCP_SECRET; do
  [ -n "${!var:-}" ] || die "$var is not set."
done
docker info >/dev/null 2>&1 || die "Docker is not running."

PYTHON="$(command -v python3.13 || command -v python3.12 || command -v python3.11)" \
  || die "Python 3.11 or newer is required (brew install python@3.12)."
VENV="$CACHE/controller-venv"
[ -x "$VENV/bin/python" ] || "$PYTHON" -m venv "$VENV"
"$VENV/bin/pip" install -q --disable-pip-version-check -r "$ROOT/surya-controller/requirements.txt"

export PYTHONPATH="$ROOT/shared"
controller() { "$VENV/bin/python" "$ROOT/surya-controller/main.py" "$@"; }

SURYA_ENGINE="$(SURYA_ENGINE="${SURYA_ENGINE:-llamacpp}" controller --resolve-engine)" \
  || die "the requested OCR engine is not usable."
export SURYA_ENGINE
echo "OCR engine: $SURYA_ENGINE"

if [ "$SURYA_ENGINE" = "omlx" ]; then
  url="${OMLX_URL:-http://127.0.0.1:8000}"
  url="${url%/}"; url="${url%/v1}"
  export SURYA_HOST_PORT="${url##*:}"
  export SURYA_INFERENCE_BACKEND=vllm
  export SURYA_MODEL_CHECKPOINT="${OMLX_MODEL:-surya-ocr-2}"
else
  command -v llama-server >/dev/null || die "llama-server not found (brew install llama.cpp)."
  fetch() {  # name sha256
    local file="$WEIGHTS/$1"
    [ -f "$file" ] && return
    mkdir -p "$WEIGHTS"
    echo "Downloading $1..."
    curl -fL --progress-bar -C - -o "$file.part" "$REPO/$1"
    echo "$2  $file.part" | shasum -a 256 -c - >/dev/null \
      || die "checksum mismatch for $file.part; delete it and retry."
    mv "$file.part" "$file"
  }
  fetch surya-2.gguf 1f18abe17b1ed8b4e47ee9b1ad0e274c93daf5efbb6b29a04ff1712e37051e05
  fetch surya-2-mmproj.gguf 98c0563673b1657ff6d021d1e5f04af06cbf61bb40c63ac613e8bb71b42fb2c0
  export SURYA_GGUF_MODEL="$WEIGHTS/surya-2.gguf"
  export SURYA_GGUF_MMPROJ="$WEIGHTS/surya-2-mmproj.gguf"
  export LLAMA_PORT="${LLAMA_PORT:-8011}"
  export LLAMA_LOG="$CACHE/llama-server.log"
  export SURYA_HOST_PORT="$LLAMA_PORT"
  export SURYA_INFERENCE_BACKEND=llamacpp
  export SURYA_MODEL_CHECKPOINT=datalab-to/surya-ocr-2
fi
export SURYA_INFERENCE_PARALLEL="${SURYA_INFERENCE_PARALLEL:-8}"

"${COMPOSE[@]}" up -d --build

redis_url="redis://:${REDIS_PASSWORD}@127.0.0.1:${MAC_REDIS_PORT:-6390}"
export REDIS_METADATA_URL="$redis_url/1" CELERY_BROKER_URL="$redis_url/0"
export CONTROLLER_HEARTBEAT_FILE="$CACHE/controller.heartbeat"

echo "DocuFlux: http://localhost:${WEB_PORT:-5080}  (Ctrl-C stops the OCR engine)"
trap 'echo "Containers are still running. Stop them with:"; echo "  docker compose -p ${COMPOSE_PROJECT_NAME:-docuflux} stop"' EXIT
trap : INT TERM HUP
"$VENV/bin/python" "$ROOT/surya-controller/main.py" &
pid=$!
trap 'kill -TERM "$pid" 2>/dev/null || true' INT TERM HUP
status=0
wait "$pid" || status=$?
# A signal interrupts the first wait; wait again so the engine has stopped.
while kill -0 "$pid" 2>/dev/null; do wait "$pid" || true; done
exit "$status"
