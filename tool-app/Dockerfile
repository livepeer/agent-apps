# syntax=docker/dockerfile:1
#
# tool-app: the tool adapter as a Live Runner (every "kind: tool" capability registers
# as a runner app and is served at POST /<capability>).
FROM docker.io/library/python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY tool-app/pyproject.toml tool-app/README.md ./
COPY tool-app/src ./src
COPY live-runner /src/live-runner

# Persistent sessions need the gateway's cached session token and stop_session API.
RUN pip install --no-cache-dir /src/live-runner "." \
    "livepeer-gateway @ git+https://github.com/livepeer/livepeer-python-gateway@61061410ce760eee4e680f3447cc6982cae667d7"
RUN python -c "from livepeer_gateway.live_runner import register_runner, LiveRunnerRegistration; assert callable(LiveRunnerRegistration.stop_session); import livepeer_live_runner.sessions"

RUN useradd --system --uid 1000 livepeer && \
    mkdir -p /shared && chown livepeer:livepeer /shared
USER livepeer

EXPOSE 9090
CMD ["livepeer-tool-adapter"]
