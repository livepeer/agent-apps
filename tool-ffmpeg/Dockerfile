# syntax=docker/dockerfile:1
#
# livepeer-tool-ffmpeg: the first tool container (ffprobe, concat, and so on).
# The build context includes the Python tool SDK in tool-sdk/.
# ffmpeg comes from the Debian package repositories for the pinned Python base.
FROM docker.io/library/python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# fonts-noto-cjk: burned captions are drawn by libass with the container's own fonts. The slim
# image ships DejaVu only, which has no Chinese, Japanese or Korean glyphs, so those cues
# rendered as blank boxes. ffmpeg-burn-subtitles picks a Noto Sans CJK face by script (see
# _caption_font in tools.py). Only the Sans faces are used, so the Serif ones (about 54 MB)
# are dropped in the same layer and the font cache rebuilt.
RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends ffmpeg fonts-noto-cjk \
    && rm -f /usr/share/fonts/opentype/noto/NotoSerifCJK* \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# The SDK first, as its own layer.
COPY tool-sdk/pyproject.toml tool-sdk/README.md /tmp/tool-sdk/
COPY tool-sdk/src /tmp/tool-sdk/src
RUN pip install --no-cache-dir /tmp/tool-sdk

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

RUN useradd --system --uid 1000 livepeer \
    && mkdir -p /shared \
    && chown livepeer:livepeer /shared
USER livepeer

# The adapter reaches this container on this port.
ENV PORT=8000
EXPOSE 8000

CMD ["livepeer-tool-ffmpeg"]
