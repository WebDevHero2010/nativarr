FROM python:3.12-slim-bookworm

ARG TARGETARCH
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DIRECTARR_CONFIG_DIR=/config \
    DIRECTARR_CACHE_DIR=/cache \
    DIRECTARR_PORT=8484

# ffmpeg plus Intel GPU drivers for Quick Sync (VAAPI and QSV) on x86 NAS models.
RUN sed -i 's/^Components: main$/Components: main contrib non-free non-free-firmware/' /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && if [ "$TARGETARCH" = "amd64" ] || [ -z "$TARGETARCH" ]; then \
      for pkg in intel-media-va-driver-non-free i965-va-driver-shaders libmfx1 vainfo; do \
        apt-get install -y --no-install-recommends "$pkg" || echo "Skipping unavailable package $pkg"; \
      done; \
    fi \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY directarr ./directarr
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && mkdir -p /config /cache

EXPOSE 8484
VOLUME ["/config", "/cache"]
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"DIRECTARR_PORT\",\"8484\")}/health')" || exit 1
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "directarr"]
