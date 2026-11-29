
ARG IMAGE_REGISTRY=docker.arvancloud.ir

FROM ${IMAGE_REGISTRY}/library/python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Use ArvanCloud Debian mirror
RUN sed -i \
    's|http://deb.debian.org|http://mirror.arvancloud.ir|g' \
    /etc/apt/sources.list.d/debian.sources

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home app \
    && mkdir /state \
    && chown 10001:10001 /state

WORKDIR /srv

COPY requirements.txt /srv/requirements.txt

RUN pip install --no-cache-dir -r /srv/requirements.txt

COPY --chown=10001:10001 app /srv/app

USER 10001:10001

CMD ["python", "-m", "uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-server-header", "--no-access-log"]
