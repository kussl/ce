FROM python:3.12-slim

# Linux only. iproute2 gives aliases.py its `ip addr add` calls, openssh-client and
# rsync are how the monitor is pushed to the machine under test.
RUN apt-get update && apt-get install -y --no-install-recommends \
        openssh-client rsync iproute2 curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# k6 has no pinned version in the Debian repos, so the official release binary is
# copied in. dpkg --print-architecture prints amd64 or arm64, the same suffix k6
# uses in its release file names, so one Dockerfile builds for both.
ARG K6_VERSION=1.5.0
RUN arch="$(dpkg --print-architecture)" \
    && curl -fsSL "https://github.com/grafana/k6/releases/download/v${K6_VERSION}/k6-v${K6_VERSION}-linux-${arch}.tar.gz" \
        | tar -xz -C /tmp \
    && mv /tmp/k6-v${K6_VERSION}-linux-${arch}/k6 /usr/local/bin/k6 \
    && rm -rf /tmp/k6-v${K6_VERSION}-linux-${arch} \
    && k6 version

WORKDIR /app

COPY traffic/   traffic/
COPY aliases/   aliases/
COPY utilities/ utilities/
COPY manager/   manager/
COPY monitor.py ./
COPY docker/setup.sh ./setup.sh
COPY docker/alias_check.py ./alias_check.py

# numpy/scipy/psutil/PyYAML: the analysis tools and the manager scripts need them.
RUN pip install --no-cache-dir numpy scipy psutil PyYAML \
    && chmod +x setup.sh alias_check.py \
    && python3 -m py_compile monitor.py traffic/tg.py aliases/aliases.py \
        utilities/*.py alias_check.py

CMD ["bash"]
