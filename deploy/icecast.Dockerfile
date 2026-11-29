
ARG IMAGE_REGISTRY=docker.arvancloud.ir

FROM ${IMAGE_REGISTRY}/library/debian:bookworm-slim

# Use ArvanCloud Debian mirror
RUN sed -i \
    's|http://deb.debian.org|http://mirror.arvancloud.ir|g' \
    /etc/apt/sources.list.d/debian.sources

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        icecast2 \
        python3 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --no-create-home stream

COPY deploy/icecast_entrypoint.py /usr/local/bin/icecast_entrypoint.py

USER 10001:10001

ENTRYPOINT ["python3", "/usr/local/bin/icecast_entrypoint.py"]
