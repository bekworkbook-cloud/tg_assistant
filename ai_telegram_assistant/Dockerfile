ARG BUILD_FROM=python:3.11-alpine
FROM ${BUILD_FROM}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MPLCONFIGDIR=/tmp/matplotlib \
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

COPY app ./app
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
