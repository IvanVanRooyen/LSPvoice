# LSPvoice: one image for the voice agent and the dashboard (different commands).
#
#   git archive HEAD | docker build -t lspvoice -     (staff-testing server, from a checkout)
#   docker compose up -d --build                       (production, in a release zip's folder)
#
# Both build from a git archive export (a release zip is one, made by deploy/make_release.py): git
# writes the commit into VERSION, which every call records as the code version. Built straight from
# a checkout, the image works the same but records the version as "unknown".
#
# Secrets, call records and test results are never in the image: they are mounted at /data
# (see compose.yaml, docs/home-server.md and docs/production.md).
# The base image can be pinned to a digest, e.g.
#   docker build --build-arg PYTHON_IMAGE=python:3.14-slim@sha256:<digest> ...
ARG PYTHON_IMAGE=python:3.14-slim
FROM ${PYTHON_IMAGE}

# tzdata: transcripts and tickets use local time (TZ is set in compose.yaml).
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

# Runs as an unprivileged user. The mounted private folder must be owned by this uid
# (10001) with mode 700, and its files 600: the agent refuses credentials others can read.
RUN groupadd --gid 10001 lspvoice \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin lspvoice

WORKDIR /app
COPY voice-agent/requirements.txt voice-agent/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r voice-agent/requirements.txt

# Reviewed knowledge (fingerprinted; .gitattributes keeps it LF), the two shared helpers from
# mock-backend, the documentation shown on the dashboard, and the agent itself.
COPY knowledge knowledge
COPY mock-backend/private_files.py mock-backend/static_inventory.py mock-backend/
COPY docs docs
COPY README.md VERSION RELEASE ./
COPY voice-agent voice-agent

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LSPVOICE_PRIVATE_DIR=/data/private \
    LSPVOICE_RUNS_DIR=/data/runs \
    TZ=Australia/Sydney

WORKDIR /app/voice-agent
USER 10001:10001
EXPOSE 8101

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8101/health', timeout=4)"]

# One worker: call state (sessions, nonces, ticket status) is held in memory.
CMD ["python", "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8101", "--workers", "1", "--no-access-log"]
