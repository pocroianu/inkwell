ARG BASE=python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

FROM ${BASE} AS builder
RUN apt-get update && apt-get install -y --no-install-recommends build-essential
COPY requirements.lock /tmp/
# Every package, including what it depends on, is pinned to a hash
RUN pip install --no-cache-dir --no-compile --require-hashes \
        --prefix=/install -r /tmp/requirements.lock

FROM ${BASE} AS runtime
# libarchive-tools has bsdtar, which reads RAR files
RUN apt-get update && \
    apt-get upgrade -y && \
    apt-get install -y --no-install-recommends libarchive-tools tzdata && \
    rm -rf /var/lib/apt/lists/* && \
    pip uninstall -y pip && \
    groupadd -g 1000 inkwell && \
    useradd -u 1000 -g inkwell -d /nonexistent -M -s /usr/sbin/nologin inkwell && \
    install -d -o inkwell -g inkwell /app/db /app/logs /app/temp_downloads
COPY --from=builder /install /usr/local
WORKDIR /app
COPY . .

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=UTC
# To run as another user, use `user:` of Docker (Compose)
USER 1000:1000
EXPOSE 5656
HEALTHCHECK --interval=60s --timeout=6s --start-period=60s \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5656/api/public', timeout=4)"]
CMD ["python3", "/app/Inkwell.py", "--LogFolder", "/app/logs"]
