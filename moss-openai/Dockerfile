# MOSS-Transcribe-Diarize OpenAI-compatible gateway (CUDA only, llama.cpp b12977)
#
# Build from this directory:
#   docker build -t moss-openai:0.1.0 .
#
# Model weights are NOT baked in. Mount a directory with:
#   MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf          (~1.2 GB)
#   mmproj-MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf   (~0.63 GB)
# at /models (read-only) and point MOSS_MODEL_PATH / MOSS_MMPROJ_PATH at them.
# See README.md and download-models.sh.
ARG CUDA_BASE=nvidia/cuda:12.8.0-base-ubuntu24.04
FROM ${CUDA_BASE}

ARG LLAMA_CPP_TAG=b12977
ARG LLAMA_CPP_BASE_URL=https://github.com/ggml-org/llama.cpp/releases/download
# sha256 of llama-b12977-bin-ubuntu-cuda-12.8-x64.tar.gz
ARG LLAMA_CPP_SHA256=894a5a682bf6dd95782b2f3225da8eb042ec99dc1d934b0d6d8ac1088a2b9ef9
ARG PIP_INDEX=https://pypi.org/simple

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PATH=/opt/llama.cpp:${PATH} \
    LD_LIBRARY_PATH=/opt/llama.cpp:/usr/local/lib:/usr/local/cuda/lib64:/usr/local/nvidia/lib:/usr/local/nvidia/lib64

RUN set -eu; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources; do \
      if [ -f "$f" ]; then \
        sed -i 's|http://archive.ubuntu.com/ubuntu|http://mirrors.tuna.tsinghua.edu.cn/ubuntu|g; s|http://security.ubuntu.com/ubuntu|http://mirrors.tuna.tsinghua.edu.cn/ubuntu|g' "$f"; \
      fi; \
    done; \
    apt-get -o Acquire::Retries=10 -o Acquire::http::Timeout=30 update; \
    apt-get -o Acquire::Retries=10 -o Acquire::http::Timeout=30 install -y --no-install-recommends \
        python3 python3-pip ffmpeg ca-certificates curl; \
    rm -rf /var/lib/apt/lists/*

# llama.cpp b12977 runtime: MOSS ctypes loader looks for libggml-base.so,
# libggml.so and libllama.so directly in MOSS_RUNTIME_DIR and discovers
# libggml-cuda.so next to them.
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
    test -f /opt/llama.cpp/libllama.so \
      && test -f /opt/llama.cpp/libggml.so \
      && test -f /opt/llama.cpp/libggml-base.so \
      && test -f /opt/llama.cpp/libggml-cuda.so; \
    echo /opt/llama.cpp > /etc/ld.so.conf.d/llama.cpp.conf; \
    ldconfig; \
    echo "[build] llama.cpp ${LLAMA_CPP_TAG} runtime installed at /opt/llama.cpp"

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN python3 -m pip install --no-cache-dir --index-url ${PIP_INDEX} -r /app/requirements.txt

# cuBLAS 12 runtime for libggml-cuda.so: the cuda "base" flavor ships cudart
# but not cuBLAS; install the wheel and expose it through /usr/local/lib.
RUN python3 -m pip install --no-cache-dir --index-url ${PIP_INDEX} "nvidia-cublas-cu12>=12.8" \
    && CUBLAS_LIB_DIR=$(find /usr -type d -path "*/nvidia/cublas/lib" 2>/dev/null | head -1) \
    && [ -n "${CUBLAS_LIB_DIR}" ] \
    && ln -sf "${CUBLAS_LIB_DIR}/libcublas.so.12" "${CUBLAS_LIB_DIR}/libcublasLt.so.12" /usr/local/lib/ \
    && ldconfig

COPY app.py /app/app.py
COPY moss /app/moss

ENV HOST=0.0.0.0 \
    PORT=8080 \
    MOSS_RUNTIME_DIR=/opt/llama.cpp \
    MOSS_MODEL_PATH=/models/MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf \
    MOSS_MMPROJ_PATH=/models/mmproj-MOSS-Transcribe-Diarize-JA-NSFW-BF16.gguf \
    MOSS_MODEL_NAME=MOSS-Transcribe \
    MOSS_CHUNK_TARGET_S=180 \
    MOSS_N_CTX=8192 \
    MOSS_GPU_DEVICE=0 \
    MOSS_MAX_AUDIO_MB=200 \
    MOSS_PRELOAD=0

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status==200 else 1)" || exit 1

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
