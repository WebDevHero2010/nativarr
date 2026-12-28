FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NATIVARR_CONFIG_DIR=/config \
    NATIVARR_CACHE_DIR=/cache \
    NATIVARR_PORT=8484 \
    NATIVARR_FFMPEG=/usr/lib/jellyfin-ffmpeg/ffmpeg \
    NATIVARR_FFPROBE=/usr/lib/jellyfin-ffmpeg/ffprobe \
    NVIDIA_DRIVER_CAPABILITIES=compute,video,utility

# MKVToolNix (mkvmerge) copies MKV tracks ffmpeg doesn't know, such as WebVTT subtitles (S_TEXT/WEBVTT).
# Jellyfin's open-source ffmpeg build ships with the GPU drivers for hardware encoding:
# Intel (VAAPI and Quick Sync), AMD (VAAPI) and NVIDIA (NVENC, with the NVIDIA container toolkit).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
 && mkdir -p /etc/apt/keyrings \
 && curl -fsSL --retry 8 --retry-all-errors --retry-delay 20 https://repo.jellyfin.org/jellyfin_team.gpg.key | gpg --dearmor -o /etc/apt/keyrings/jellyfin.gpg \
 && printf 'Types: deb\nURIs: https://repo.jellyfin.org/debian\nSuites: bookworm\nComponents: main\nArchitectures: %s\nSigned-By: /etc/apt/keyrings/jellyfin.gpg\n' \
      "$(dpkg --print-architecture)" > /etc/apt/sources.list.d/jellyfin.sources \
 && (apt-get update || (sleep 60 && apt-get update)) \
 && (apt-get install -y --no-install-recommends jellyfin-ffmpeg7 || apt-get install -y --no-install-recommends jellyfin-ffmpeg) \
 && "$NATIVARR_FFMPEG" -hide_banner -version | head -1 \
 && apt-get install -y --no-install-recommends mkvtoolnix \
 && mkvmerge --version \
 && apt-get purge -y gnupg && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*

# A second, static ffmpeg used only for the picture quality check: Jellyfin's build lacks VMAF (Netflix's
# perceptual quality score), and SSIM alone judges grainy film far too harshly.
ARG TARGETARCH
ENV NATIVARR_QUALITY_FFMPEG=/opt/vmaf-ffmpeg/ffmpeg
RUN set -eux; \
    apt-get update; apt-get install -y --no-install-recommends xz-utils; \
    arch=$([ "$TARGETARCH" = "arm64" ] && echo linuxarm64 || echo linux64); \
    curl -fsSL --retry 8 --retry-all-errors --retry-delay 15 -o /tmp/ff.tar.xz \
      "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-${arch}-gpl.tar.xz"; \
    mkdir -p /opt/vmaf-ffmpeg /tmp/ff; tar -xJf /tmp/ff.tar.xz -C /tmp/ff --strip-components=1; \
    cp /tmp/ff/bin/ffmpeg /opt/vmaf-ffmpeg/ffmpeg; cp /tmp/ff/LICENSE.txt /opt/vmaf-ffmpeg/ 2>/dev/null || true; \
    rm -rf /tmp/ff /tmp/ff.tar.xz; \
    /opt/vmaf-ffmpeg/ffmpeg -hide_banner -filters | grep -q libvmaf; \
    apt-get purge -y curl xz-utils; apt-get autoremove -y; rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY nativarr ./nativarr
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && mkdir -p /config /cache

EXPOSE 8484
VOLUME ["/config", "/cache"]
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"NATIVARR_PORT\",\"8484\")}/health')" || exit 1
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "nativarr"]
