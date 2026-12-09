# Fal proxy runner for a Livepeer orchestrator.
FROM docker.io/library/python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Gateway session-token caching and registration.stop_session work with Node v1.0.5.
COPY live-runner /src/live-runner
RUN pip install --no-cache-dir /src/live-runner \
    "fal-client>=1.0.3,<2" \
    "livepeer-gateway @ git+https://github.com/livepeer/livepeer-python-gateway@61061410ce760eee4e680f3447cc6982cae667d7"

RUN python -c "import livepeer_live_runner.routes; from livepeer_gateway.live_runner import register_runner, LiveRunnerRegistration; assert callable(LiveRunnerRegistration.stop_session); from fal_client import submit_async"

WORKDIR /app
COPY fal-app/app.py fal-app/size_variants.py fal-app/variants.json ./
# The bundled per-model catalog. Operators can supply another via LR_MODELS_FILE.
COPY fal-app/models.json ./

RUN useradd --system --uid 1000 livepeer
USER livepeer

EXPOSE 8990

# FAL_KEY, ORCH_SECRET and LR_PRICE_OVERRIDE come from the container environment.
ENTRYPOINT ["python", "app.py", "--host=0.0.0.0"]
