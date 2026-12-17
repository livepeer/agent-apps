# prepare.py creates a source-only build context and records every source hash.
FROM docker.io/library/python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates fonts-noto-cjk \
    && rm -f /usr/share/fonts/opentype/noto/NotoSerifCJK* \
    && fc-cache -f && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY live-runner /src/live-runner
COPY tool-sdk /src/tool-sdk
COPY tool-adapter /src/tool-adapter
COPY tool-ffmpeg /src/tool-ffmpeg
RUN pip install --no-cache-dir /src/live-runner /src/tool-sdk /src/tool-adapter /src/tool-ffmpeg 'fal-client>=1.0.3,<2' 'Pillow>=10' 'jsonschema>=4.18,<5' && pip freeze > /app/python-packages.txt
COPY *.py *.json /app/
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["python", "/app/entry.py"]
