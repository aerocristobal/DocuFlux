#!/usr/bin/env bash
# Convert the fixture PDFs in the running worker container, using this checkout's
# code, then check the output. The OCR engine must be up (scripts/run-mac.sh).
# PYTHON picks an interpreter that has tests/requirements.txt and web's installed.
#
#   tests/fixtures/pdf/run.sh [OUTPUT_DIR]     # WORKER=name to pick the container
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
worker="${WORKER:-docuflux-worker-1}"
out="${1:-$(mktemp -d)}"
mkdir -p "$out"
# /tmp is a tmpfs, which docker cp cannot write to: stream through tar instead.
remote="/tmp/marker-fixtures-$$"

# This checkout's shared modules and tasks go in front of the image's own.
export COPYFILE_DISABLE=1
# macOS tar would add attributes the container's tar warns about.
tar() { command tar --no-xattrs "$@"; }
docker exec "$worker" mkdir -p "$remote/code/tasks" "$remote/out"
tar -C "$here" -cf - convert.py figures.pdf links.pdf urls.pdf numbers.pdf letterhead.pdf scan.pdf \
  | docker exec -i "$worker" tar -C "$remote" -xf -
tar -C "$root/shared" --exclude __pycache__ -cf - . | docker exec -i "$worker" tar -C "$remote/code" -xf -
tar -C "$root/worker/tasks" --exclude __pycache__ -cf - . \
  | docker exec -i "$worker" tar -C "$remote/code/tasks" -xf -

docker exec -w "$remote" ${RENDERER:+-e RENDERER="$RENDERER"} -e PYTHONPATH="$remote/code:/app" "$worker" python3 convert.py . out
docker exec "$worker" tar -C "$remote/out" -cf - . | tar -C "$out" -xf -

echo "Output: $out"
cd "$root"
MARKER_FIXTURE_OUTPUT="$out" "${PYTHON:-python}" -m pytest tests/integration/test_marker_fixtures.py -o addopts= -v
