# PaddleOCR-VL 1.8 with vLLM, the serving deps and every model its pipeline names baked in, so a rented GPU
# downloads nothing at start (recipes.py runs it offline). Not built from this file yet: the image in use was put
# together by hand from these steps on a Vast machine (review, 2026-11-23). Build it on a machine you trust: the
# push needs a token that can write packages.
FROM ccr-2vdh3abv-pub.cnc.bj.baidubce.com/paddlepaddle/paddleocr-vl:paddleocr3.8-nvidia-gpu@sha256:ea35369715215d0a7fee1a7b3f0b25ce757d1f4811d5cc329104435060de9e22

# The base runs as `paddleocr`; installing into /opt and /root, and the recipe's /root/engine.* files, need root.
USER root

ENV PADDLE_PDX_CACHE_HOME=/opt/paddle-cache/paddlex \
    HF_HOME=/opt/paddle-cache/huggingface \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True

# 1. vLLM in its own venv (its torch can't clash with Paddle's), PaddleX's serving deps, and the pipeline config
#    pointing at the local vLLM (:8118). `yes` only answers prompts: the step fails if paddlex's install fails.
RUN python -m venv --system-site-packages /opt/genai \
    && /opt/genai/bin/python /usr/local/bin/paddleocr install_genai_server_deps vllm \
    && yes | paddlex --install serving \
    && python -c "import os, yaml, paddlex; \
        p = os.path.join(os.path.dirname(paddlex.__file__), 'configs/pipelines/PaddleOCR-VL-1.8.yaml'); \
        c = yaml.safe_load(open(p)); \
        c['SubModules']['VLRecognition']['genai_config'] = {'backend': 'vllm-server', 'server_url': 'http://127.0.0.1:8118/v1'}; \
        yaml.safe_dump(c, open('/root/paddleocr-vl.yaml', 'w'), sort_keys=False)" \
    && rm -rf /root/.cache/pip /home/paddleocr/.cache/pip /tmp/pip-*

# 2. Every model the pipeline config names, checked on disk: offline at start, a missing one would only show up on
#    a rented GPU, as "engine died".
COPY fetch_models.py /tmp/fetch_models.py
RUN mkdir -p /opt/paddle-cache/paddlex /opt/paddle-cache/huggingface \
    && HF_HUB_OFFLINE=0 TRANSFORMERS_OFFLINE=0 PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=False \
       python /tmp/fetch_models.py /root/paddleocr-vl.yaml \
    && rm /tmp/fetch_models.py
