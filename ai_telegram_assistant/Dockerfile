# Base image is fixed on purpose: Supervisor always passes --build-arg BUILD_FROM
# (ghcr.io/home-assistant/base:latest by default, which has no Python), so it must not be used here.
FROM docker.io/library/python:3.11-alpine

ARG BUILD_VERSION=dev
ENV BUILD_VERSION=${BUILD_VERSION}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MPLCONFIGDIR=/opt/mplcache \
    DATA_DIR=/data

# tzdata: correct local time in reports (matplotlib ships DejaVu Sans with Cyrillic glyphs itself)
RUN apk add --no-cache tzdata

WORKDIR /opt/addon
COPY requirements.txt .
# Prefer prebuilt musllinux wheels; fall back to compiling if a wheel is missing for the arch
RUN pip install --only-binary=numpy,matplotlib,pillow,contourpy,kiwisolver,pydantic-core -r requirements.txt \
    || (apk add --no-cache --virtual .build build-base freetype-dev libpng-dev jpeg-dev zlib-dev \
        && pip install -r requirements.txt \
        && apk del .build)

# Build matplotlib's font cache at image build time (otherwise the first start takes ~10 s)
RUN python -c "import matplotlib.pyplot"

COPY app ./app
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
