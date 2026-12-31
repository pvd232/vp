# From a trusted VP checkout, build with context vp/scripts, platform linux/amd64.
# Review and approve the resulting digest before configuring any build requests.
FROM mirror.gcr.io/library/ubuntu:24.04
RUN echo 'Acquire::ForceIPv4 "true"; Acquire::http::Timeout "15";' > /etc/apt/apt.conf.d/80-vp
RUN sed -i 's|//archive.ubuntu.com/|//us-central1.gce.archive.ubuntu.com/|g' /etc/apt/sources.list.d/ubuntu.sources
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    bash build-essential ca-certificates curl docker.io git iptables python3 \
    python3-venv zstd && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/gcs && /opt/gcs/bin/pip install --timeout 25 google-cloud-storage==3.4.0 \
    && useradd --create-home --uid 10001 runner
COPY install_uv.sh install_lean.sh cache_builder.py /opt/vp/
RUN bash /opt/vp/install_uv.sh /usr/local/bin/uv
ENV PATH="/opt/gcs/bin:${PATH}"
