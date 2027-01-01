# JavScribe server image — JAV subtitle generation (ASR + ja→zh)
#
# Contents:
#   - ChickenRice v1.9 (TransWithAI, MIT): faster-whisper / CTranslate2 (CUDA)
#     + Whisper-Vad-EncDec-ASMR (ONNX) — the subtitle engine
#   - llama.cpp b12977 runtime (libllama/libggml + llama-server): optional
#     MOSS recognition engine and local Hy-MT3 translation backend
#   - JavScribe (this repo): headless watch + progress API + remote upload service
#
# Model weights are NOT baked into the image. On first boot entrypoint.sh
# downloads them into the /opt/chickenrice/models volume (or place them there
# yourself beforehand). MOSS / Hy-MT3 weights are never downloaded by the
# image; mount them and point moss.model_path / translate.llamacpp.model_path
# at them in the config. See docs/docker.md.
#
# Build (from the repo root):
#   docker build -f docker/Dockerfile -t javscribe:latest .

# Base already present on the target server (no Docker Hub pull needed).
# The `base` flavor only carries the CUDA driver stub; CTranslate2's pip
# wheel (CUDA build) dlopens cuBLAS 12 from the system at inference time,
# so it is installed from PyPI below and linked into the default path.
ARG CUDA_BASE=nvidia/cuda:12.8.0-base-ubuntu24.04
FROM ${CUDA_BASE}

# ChickenRice release to bake in — bump deliberately.
ARG CHICKENRICE_REF=v1.9
# pypi.org is unreachable on the target network; use the TUNA mirror by default.
ARG PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
# llama.cpp runtime for the optional MOSS engine — must stay on this ABI tag
# (MossGgmlEngine checks the b12977 symbol layout at startup).
ARG LLAMA_CPP_TAG=b12977
# GitHub release base URL; override to a mirror / local HTTP server if needed.
ARG LLAMA_CPP_BASE_URL=https://github.com/ggml-org/llama.cpp/releases/download
# sha256 of llama-${LLAMA_CPP_TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz (b12977).
ARG LLAMA_CPP_SHA256=894a5a682bf6dd95782b2f3225da8eb042ec99dc1d934b0d6d8ac1088a2b9ef9

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PATH=/opt/llama.cpp:${PATH} \
    LD_LIBRARY_PATH=/opt/llama.cpp:/usr/local/lib:/usr/local/cuda/lib64:/usr/local/nvidia/lib:/usr/local/nvidia/lib64

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 python3-pip ffmpeg git ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# ---- llama.cpp runtime + llama-server (pinned b12977 ABI) ----
# MOSS (src/jav_scribe/core/moss/ggml_engine.py) loads libggml-base.so,
# libggml.so and libllama.so directly from moss.runtime_dir, then discovers
# the CUDA backend (libggml-cuda.so) in the same directory through
# ggml_backend_load_all_from_path(). The local translator runs llama-server
# from the same directory via translate.llamacpp.server_path.
# CUDA runtime: libcudart.so.12 comes from this base image; libcublas.so.12 /
# libcublasLt.so.12 come from the nvidia-cublas-cu12 wheel installed below,
# symlinked into /usr/local/lib (covered by LD_LIBRARY_PATH).
RUN set -eu; \
    mkdir -p /tmp/llama-dl && cd /tmp/llama-dl; \
    asset="llama-${LLAMA_CPP_TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz"; \
    curl -fsSL --retry 5 --retry-delay 5 -o "$asset" \
        "${LLAMA_CPP_BASE_URL}/${LLAMA_CPP_TAG}/${asset}"; \
    echo "${LLAMA_CPP_SHA256}  ${asset}" | sha256sum -c -; \
    tar -xzf "$asset"; \
    mkdir -p /opt/llama.cpp; \
    cp -a "llama-${LLAMA_CPP_TAG}/." /opt/llama.cpp/; \
    rm -rf /tmp/llama-dl; \
    ln -sf /opt/llama.cpp/llama-server /usr/local/bin/llama-server; \
    test -f /opt/llama.cpp/libllama.so \
      && test -f /opt/llama.cpp/libggml.so \
      && test -f /opt/llama.cpp/libggml-base.so \
      && test -x /opt/llama.cpp/llama-server; \
    echo /opt/llama.cpp > /etc/ld.so.conf.d/llama.cpp.conf; \
    ldconfig; \
    echo "[build] llama.cpp ${LLAMA_CPP_TAG} runtime installed at /opt/llama.cpp"

# ---- ChickenRice (pinned release) ----
WORKDIR /opt
RUN git clone --depth 1 --branch "${CHICKENRICE_REF}" \
        https://github.com/TransWithAI/Faster-Whisper-TransWithAI-ChickenRice.git \
        chickenrice

# ---- JavScribe patches (applied on top of the pinned ChickenRice) ----
# VAD empty-result fallback: without it, batched inference silently
# degrades to single-stream when the enhanced VAD finds no speech.
COPY docker/chickenrice-patches/ /tmp/chickenrice-patches/
RUN for p in /tmp/chickenrice-patches/*.patch; do \
        (cd /opt/chickenrice && git apply -p1 "$p" && echo "[build] applied ${p##*/}"); \
    done && rm -rf /tmp/chickenrice-patches

WORKDIR /opt/chickenrice
# faster-whisper 钉 <1.3：其 audio.py 的 decode_audio 无条件调用
# av.open(..., metadata_errors="ignore")，该关键字 PyAV 12.0.0 加入、
# 19.0.0 移除——fw 1.2.1 + av 19.x 组合下所有转译在解码阶段 TypeError 全灭
# （2026-10-11 127/158 v0.2.10 镜像实锤）。av 钉 <19 与之配套；升级任一项
# 必须重评两者组合。
RUN python3 -m pip install --no-cache-dir --index-url ${PIP_INDEX} \
        "faster-whisper>=1.2.1,<1.3" \
        "av>=12.0.0,<19.0.0" \
        "ctranslate2>=4.5.0" \
        "transformers>=4.30.0" \
        "librosa>=0.10.0" \
        "onnxruntime>=1.17.0" \
        pyjson5 \
        requests

# cuBLAS 12 runtime for CTranslate2's CUDA wheel: the pip package dlopens
# libcublas.so.12 at inference time and does not bundle it (absent from the
# `base` CUDA image flavor). Install from PyPI and link into /usr/local/lib.
RUN python3 -m pip install --no-cache-dir --index-url ${PIP_INDEX} \
        "nvidia-cublas-cu12>=12.8" \
    && CUBLAS_LIB_DIR=$(find /usr -type d -path "*/nvidia/cublas/lib" 2>/dev/null | head -1) \
    && [ -n "${CUBLAS_LIB_DIR}" ] \
    && ln -sf "${CUBLAS_LIB_DIR}/libcublas.so.12" "${CUBLAS_LIB_DIR}/libcublasLt.so.12" /usr/local/lib/ \
    && ldconfig

# ---- JavScribe (this repo; headless path is stdlib-only, no GUI deps) ----
COPY . /opt/JavScribe
WORKDIR /opt/JavScribe
RUN python3 -m pip install --no-cache-dir --index-url ${PIP_INDEX} .

# ---- Runtime files ----
COPY docker/entrypoint.sh /entrypoint.sh
COPY docker/config.server.json /etc/jav-scribe/config.server.json
RUN chmod +x /entrypoint.sh

# Model weights live on a volume (first-boot download or pre-placed files)
VOLUME ["/opt/chickenrice/models"]
EXPOSE 8300

ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve", "--config", "/opt/jav-scribe/config.server.json", "--inbox-dir", "/opt/jav-scribe/inbox"]
