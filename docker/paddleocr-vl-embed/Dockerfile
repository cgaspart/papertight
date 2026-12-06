# The reader image, unchanged (pinned by digest), plus the embedder: llama.cpp b12648, the build production's CPU embed
# server runs, and production's Harrier file, so a rented GPU embeds documents with the CPU's exact weights while it
# reads scans. Built from this file only, never by hand:
#   docker buildx build --push -t ghcr.io/cgaspart/paddleocr-vl:paddleocr3.8-nvidia-gpu-v1-embed-b12648 docker/paddleocr-vl-embed
# then classeur/gpu/recipes.py pins the digest it prints.

# 1. The model, converted by the embed image exactly as docker-compose.yml does on first start.
#    The checksum is production's file (2026-11-29): a different file stops the build.
FROM ghcr.io/ggml-org/llama.cpp:full@sha256:17b7e23a19e3971267cc545f0f3f5e2c5d4cee1840967bddbc7694b4bd9996e4 AS model
ARG REV=f9b9dc8d367d443f2479d27aa5d8d2850c0774ee
RUN SRC=$(python3 -c "from huggingface_hub import snapshot_download; print(snapshot_download('microsoft/harrier-oss-v1-0.6b', revision='$REV'))") \
    && python3 /app/convert_hf_to_gguf.py "$SRC" --outtype q8_0 --outfile /harrier-q8_0.gguf \
    && echo "9a664cf7cc102c7b6e20603a9ee9d16e6fb47976fd457a106e6f4a111d74fa60  /harrier-q8_0.gguf" | sha256sum -c

# 2. llama-server compiled for the cards we rent (RTX 3090 = 8.6, 4090 = 8.9). Ubuntu 22.04's C library is older than
#    the reader's Debian bookworm, so the binary runs there; llama.cpp's own CUDA image is newer and might not.
#    No NCCL (multi-GPU only, and the reader has none): one GPU per rental.
FROM nvidia/cuda:12.8.1-devel-ubuntu22.04@sha256:a99a1860ba8e2916e5c3e73b72ec4c4301653a84586e05bfc9a2aa2d58027e97 AS build
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates cmake g++ git make \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch b12648 https://github.com/ggml-org/llama.cpp /src \
    && test "$(git -C /src rev-parse HEAD)" = 44d50873b56b568c28ef2ad8d6445069feaa9fbd \
    && cmake -S /src -B /src/build -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES="86;89" -DGGML_NATIVE=OFF \
             -DBUILD_SHARED_LIBS=OFF -DLLAMA_CURL=OFF -DGGML_CUDA_NCCL=OFF -DCMAKE_BUILD_TYPE=Release \
    && cmake --build /src/build --target llama-server -j"$(nproc)" \
    && mkdir -p /opt/llama/lib && cp /src/build/bin/llama-server /opt/llama/ \
    && cp -L /usr/local/cuda/lib64/libcudart.so.12 /usr/local/cuda/lib64/libcublas.so.12 \
             /usr/local/cuda/lib64/libcublasLt.so.12 /usr/lib/x86_64-linux-gnu/libgomp.so.1 /opt/llama/lib/
COPY --from=model /harrier-q8_0.gguf /opt/llama/harrier-q8_0.gguf

# 3. Proof on the reader's own OS (python 3.10.22 on bookworm) that every library resolves; libcuda.so.1 comes from
#    the rented host's driver.
FROM python:3.10.22-bookworm@sha256:f72a86806f92fe13a49f49aeca1db0b19ea5cf4a0470b842a01b0e14314945b8 AS check
COPY --from=build /opt/llama /opt/llama
RUN out=$(LD_LIBRARY_PATH=/opt/llama/lib ldd /opt/llama/llama-server 2>&1) && echo "$out" \
    && ! echo "$out" | grep "not found" | grep -v "libcuda.so.1" && touch /ok

FROM ghcr.io/cgaspart/paddleocr-vl@sha256:3750b1abf4acc6baae319b86691b0c495121306a8a411b86299d394deac93388
COPY --from=check /ok /opt/llama/.checked
COPY --from=build /opt/llama /opt/llama
