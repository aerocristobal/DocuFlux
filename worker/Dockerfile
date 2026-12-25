# syntax=docker/dockerfile:1
# Conditional Dockerfile for GPU or CPU-only builds
# Build with: docker build --build-arg BUILD_GPU=true/false -t worker .
# Or use: ./scripts/build.sh auto

# Build argument to control GPU vs CPU build
ARG BUILD_GPU=true

# Stage 1: Base image selection (GPU with CUDA or CPU-only Ubuntu)
FROM nvcr.io/nvidia/cuda:12.2.2-cudnn8-devel-ubuntu22.04@sha256:217134b60289ced62b47463be32584329baf35cb55a9ccda6626b91bd59803be AS base-true
FROM ubuntu:22.04 AS base-false
# Apple Silicon: no GPU inside the container; the model server runs on the host.
FROM ubuntu:22.04 AS base-metal

# Select base based on BUILD_GPU argument
FROM base-${BUILD_GPU} AS base

# Avoid interactive prompts during apt installs
ENV DEBIAN_FRONTEND=noninteractive

# Story 2.1a: Tesseract OCR language packs are configurable at build time.
# Space-separated list of tesseract-ocr-<lang> suffixes, e.g.
#   --build-arg TESSERACT_LANGS="eng chi_sim chi_tra jpn".
# 'eng' is always available via the base tesseract-ocr package.
ARG TESSERACT_LANGS="eng"

# Install system dependencies: Pandoc, LaTeX (with XeLaTeX), Python, Git-LFS,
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
    python3 \
    python3-pip \
    git \
    git-lfs \
    curl \
    libgl1 \
    libglib2.0-0 \
    tesseract-ocr \
    poppler-utils \
    ninja-build \
    && git lfs install \
    && ln -s /usr/bin/python3 /usr/bin/python \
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
RUN --mount=type=cache,target=/root/.cache/pip \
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
# The metal build takes torch from PyTorch's CPU index first, because PyPI's Linux
# wheels (arm64 included) pull in the multi-gigabyte CUDA toolkit.
RUN --mount=type=cache,target=/root/.cache/pip \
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
RUN mkdir -p /app/.cache/huggingface && \
    mkdir -p /home/appuser && \
    mkdir -p /usr/local/lib/python3.10/dist-packages/static && \
    groupadd -r appuser && useradd -r -g appuser appuser && \
    chown -R appuser:appuser /app /home/appuser /usr/local/lib/python3.10/dist-packages/static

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
