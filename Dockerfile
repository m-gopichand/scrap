FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    TZ=Asia/Kolkata

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl util-linux tzdata \
    && arch="$(dpkg --print-architecture)" \
    && case "$arch" in \
         amd64) sc_arch="amd64" ;; \
         arm64) sc_arch="arm64" ;; \
         *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
       esac \
    && curl -fsSL -o /usr/local/bin/supercronic \
         "https://github.com/aptible/supercronic/releases/download/v0.2.52/supercronic-linux-${sc_arch}" \
    && chmod 755 /usr/local/bin/supercronic \
    && supercronic -version \
    && ln -sf /usr/share/zoneinfo/Asia/Kolkata /etc/localtime \
    && printf '%s\n' Asia/Kolkata > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir "httpx>=0.28" "minio>=7.2"

COPY main.py download_pdfs.py download_index.py storage.py run_sync.py /app/
COPY crontab entrypoint.sh sync.sh /app/

RUN chmod 755 /app/entrypoint.sh /app/sync.sh \
    && useradd --create-home --uid 10001 downloader \
    && chown -R downloader:downloader /app

USER downloader

ENTRYPOINT ["/app/entrypoint.sh"]
