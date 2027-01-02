FROM python:3.12-slim-bookworm AS app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/meeting-minutes
COPY pyproject.toml README.md ./
COPY src/meeting_minutes/ src/meeting_minutes/
RUN python -m pip install --no-cache-dir .

FROM app AS web
USER 10001:10001

FROM app AS asr
RUN python -m pip install --no-cache-dir '.[asr]'

FROM asr AS gpu
RUN python -m pip install --no-cache-dir "nvidia-cublas-cu12" "nvidia-cudnn-cu12==9.*"
ENV LD_LIBRARY_PATH=/usr/local/lib/python3.12/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.12/site-packages/nvidia/cudnn/lib
USER 10001:10001

FROM asr AS cpu
USER 10001:10001
