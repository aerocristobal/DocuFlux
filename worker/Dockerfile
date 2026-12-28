# syntax=docker/dockerfile:1
# Conditional Dockerfile for GPU or CPU-only builds
# Build with: docker build --build-arg BUILD_GPU=true/false -t worker .
# Or use: ./scripts/build.sh auto

# Build argument to control GPU vs CPU build
ARG BUILD_GPU=true

# uv supplies the Python interpreter: Ubuntu 26.04 ships 3.14, and the web image and CI
# run 3.15.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

# Stage 1: Base image selection (GPU with CUDA or CPU-only Ubuntu)
FROM nvcr.io/nvidia/cuda:13.3.1-cudnn-devel-ubuntu26.04@sha256:ac4f1f98a10e63a6c6fec134f6e234205f92498f794a49ea674fad3192f54a37 AS base-true
FROM ubuntu:26.04 AS base-false
# Apple Silicon: no GPU inside the container; the model server runs on the host.
FROM ubuntu:26.04 AS base-metal

# Select base based on BUILD_GPU argument
FROM base-${BUILD_GPU} AS base

# Avoid interactive prompts during apt installs
ENV DEBIAN_FRONTEND=noninteractive

# Story 2.1a: Tesseract OCR language packs are configurable at build time.
# Space-separated list of tesseract-ocr-<lang> suffixes, e.g.
#   --build-arg TESSERACT_LANGS="eng chi_sim chi_tra jpn".
# 'eng' is always available via the base tesseract-ocr package.
ARG TESSERACT_LANGS="eng"

# Install system dependencies: Pandoc, LaTeX (with XeLaTeX), a C toolchain, Git-LFS,
# Tesseract OCR engine, and OpenCV dependencies.
# poppler-utils provides pdftoppm/pdftocairo, which pdf2image shells out to from
# worker/tasks/conversion.py (convert_from_path). Without it the engine=ocr path fails
# at runtime with PDFInfoNotInstalledError.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y \
    pandoc \
    texlive-latex-base \
    texlive-latex-extra \
    texlive-fonts-recommended \
    texlive-fonts-extra \
    texlive-xetex \
    texlive-lang-chinese \
    fonts-noto-cjk \
    fonts-noto-cjk-extra \
    build-essential \
    libjpeg-dev \
    zlib1g-dev \
    libfreetype-dev \
    liblcms2-dev \
    libopenjp2-7-dev \
    libraqm-dev \
    libtiff-dev \
    libwebp-dev \
    git \
    git-lfs \
    curl \
    libgl1 \
    libglib2.0-0t64 \
    tesseract-ocr \
    poppler-utils \
    ninja-build \
    && git lfs install \
    && fc-cache -fv

# Story 2.1a: Install the configured Tesseract language packs. Done in its own
# layer so changing the language set doesn't rebuild the heavy base layer. Skips
# 'eng' (already provided by tesseract-ocr) and tolerates an empty list.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    set -eux; \
    pkgs=""; \
    for lang in ${TESSERACT_LANGS}; do \
        [ "$lang" = "eng" ] && continue; \
        pkgs="$pkgs tesseract-ocr-$lang"; \
    done; \
    if [ -n "$pkgs" ]; then apt-get update && apt-get install -y $pkgs; fi; \
    tesseract --version; \
    tesseract --list-langs

# Python 3.15 in a virtual environment. It comes first on PATH, so `python`,
# `python3`, `pip3` and `celery` all resolve to it. Pillow<11 (pinned by
# marker-pdf) has no 3.15 wheel and compiles against the image libraries above.
ENV UV_PYTHON_INSTALL_DIR=/opt/python
ENV VIRTUAL_ENV=/opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY --from=uv /uv /usr/local/bin/uv
RUN uv python install 3.15.3 \
    && uv venv --seed --python 3.15.3 "$VIRTUAL_ENV"

WORKDIR /app

# Ensure /app is always importable (Celery solo pool may not inherit cwd in sys.path)
ENV PYTHONPATH=/app

# Pass BUILD_GPU to runtime
ARG BUILD_GPU
ENV BUILD_GPU=${BUILD_GPU}

# Set Hugging Face cache directory to writable location
# This prevents permission errors when Marker downloads models
ENV HF_HOME=/app/.cache/huggingface
ENV TRANSFORMERS_CACHE=/app/.cache/huggingface
ENV HF_DATASETS_CACHE=/app/.cache/huggingface/datasets

# Copy appropriate requirements file based on build mode
COPY worker/requirements-${BUILD_GPU}.txt requirements-build.txt
RUN --mount=type=cache,id=pip-worker-cpython315-ubuntu2604,target=/root/.cache/pip \
    pip3 install --upgrade pip setuptools
# llama-cpp-python publishes no wheel on PyPI, so a plain install compiles llama.cpp from
# source. The CPU build takes its wheel from upstream's CPU index instead, which turns
# minutes of compilation into seconds.
#
# It is installed on its own line because --extra-index-url is not per-requirement: pip
# applies it to every package in the file and picks the highest version across both
# indexes. Applying it to the whole requirements file would therefore change resolution
# for dependencies that have nothing to do with llama.cpp, and would let any name
# published on that index shadow PyPI. Installing it first satisfies the unpinned
# requirement in requirements-build.txt, so the second command resolves everything else
# from PyPI alone.
#
# The GPU build keeps the PyTorch CUDA index untouched: it installs llama-cpp-python[cuda],
# and pointing it at the CPU index would silently resolve a CPU-only build, losing GPU
# acceleration for the SLM. Its CUDA wheel variant has to match this image's CUDA version,
# which is a separate change that needs a real GPU image build to verify.
#
# Source builds need the multiarch include directory named: the uv interpreter does not add
# it, and Pillow would then miss Ubuntu's tiff.h. -Wno-incompatible-pointer-types is for
# Pillow 10.4.0, which GCC 14 and newer otherwise reject.
#
# The metal build takes torch from PyTorch's CPU index first, because PyPI's Linux
# wheels (arm64 included) pull in the multi-gigabyte CUDA toolkit.
RUN --mount=type=cache,id=pip-worker-cpython315-ubuntu2604,target=/root/.cache/pip \
    export CFLAGS="-I/usr/include/$(gcc -print-multiarch) -Wno-incompatible-pointer-types"; \
    if [ "$BUILD_GPU" = "false" ]; then \
        pip3 install --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu \
            llama-cpp-python; \
        pip3 install -r requirements-build.txt; \
    elif [ "$BUILD_GPU" = "metal" ]; then \
        pip3 install --index-url https://download.pytorch.org/whl/cpu torch torchvision; \
        pip3 install -r requirements-build.txt; \
    else \
        pip3 install --extra-index-url https://download.pytorch.org/whl/cu118 \
            -r requirements-build.txt; \
    fi

# Pillow compiled from source silently drops any format whose headers are missing.
RUN python -c "from PIL import features; missing = [f for f in ('jpg', 'zlib', 'freetype2', 'littlecms2', 'jpg_2000', 'libtiff', 'webp', 'raqm') if not features.check(f)]; assert not missing, missing"

# Copy shared root-level modules first, then worker code
COPY config.py .
COPY shared/ .
COPY worker/ .

# Conditional SLM model download (only for GPU builds)
# TEMPORARILY DISABLED: Model download causing build timeouts
# Models will be downloaded on first use instead
# /app/celerybeat is where the beat service mounts its schedule volume. Create
# it here so the recursive chown below gives it to appuser: a named volume
# mounted over a path that does not exist in the image is created root-owned,
# and beat (uid 999) then cannot write its schedule into it.
RUN mkdir -p /app/models /app/celerybeat
# RUN if [ "$BUILD_GPU" = "true" ]; then \
#         echo "Downloading default SLM model for GPU build..."; \
#         mkdir -p /app/models && \
#         git clone https://huggingface.co/TheBloke/TinyLlama-1.1B-Chat-v1.0-GGUF /app/models/TinyLlama-1.1B-Chat-v1.0-GGUF; \
#     else \
#         echo "Skipping SLM model download for CPU-only build"; \
#     fi

# Make entrypoint executable
RUN chmod +x entrypoint.sh

# Epic 21.8: Create non-root user for security
# Create cache directory for Hugging Face models before switching to appuser
# Create home directory for appuser to prevent permission errors
# Create static directory for Marker fonts
# appuser is 999:999 whatever the base image has taken: volumes and ./data files
# keep their owner across upgrades, and the web image writes the same files.
# Ubuntu 26.04 gives group 999 to systemd-journal, which is moved out of the way.
RUN mkdir -p /app/.cache/huggingface && \
    mkdir -p /home/appuser && \
    mkdir -p /opt/venv/lib/python3.15/site-packages/static && \
    if getent group 999 >/dev/null; then groupmod -g 990 "$(getent group 999 | cut -d: -f1)"; fi && \
    groupadd -r -g 999 appuser && useradd -r -u 999 -g appuser appuser && \
    chown -R appuser:appuser /app /home/appuser /opt/venv/lib/python3.15/site-packages/static

# Set HOME to /app to avoid permission issues with /home/appuser
ENV HOME=/app

USER appuser

# Story 3.2: Image-level healthcheck probes Celery itself (not the MCP server),
# so a dead worker is reported unhealthy and restarted. Independent of MCP.
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD celery -A tasks inspect ping -d celery@$HOSTNAME -t 5 >/dev/null 2>&1 || exit 1

# Set entrypoint
ENTRYPOINT ["./entrypoint.sh"]

# Run celery worker (command overridden in docker-compose.yml)
CMD ["celery", "-A", "tasks", "worker", "--loglevel=info", "--pool=solo"]
