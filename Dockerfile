# QA Agent Team web app, for hosting (Azure VM: see docs/azure-deployment.md).
#
# The Playwright base image carries Chromium and its system libraries. Its version must
# match the playwright package in poetry.lock (1.60.0).
#
#   docker build -t qa-agent-team .
#   docker run --rm -p 127.0.0.1:7130:7130 -v "$PWD/.oapw-docker:/data/oapw" qa-agent-team
#
# Secrets are never baked in: they arrive as OAPW_SECRET__* environment variables at start
# (OAPW_SECRET_BACKEND=env), or the file backend under OAPW_HOME.
FROM mcr.microsoft.com/playwright/python:v1.60.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OAPW_HOME=/data/oapw \
    OAPW_WEB_HOST=0.0.0.0 \
    ANONYMIZED_TELEMETRY=False

WORKDIR /app

# Dependencies first, so code changes reuse this layer.
COPY pyproject.toml poetry.lock README.md ./
RUN pip install "poetry==1.8.3" \
 && poetry export --extras cloud --without-hashes -f requirements.txt -o /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt \
 && pip uninstall -y poetry \
 && rm /tmp/requirements.txt

COPY src ./src
RUN pip install --no-deps . \
 && mkdir -p /data/oapw \
 && chown -R pwuser:pwuser /data/oapw

USER pwuser
EXPOSE 7130
VOLUME ["/data/oapw"]

# Binds 0.0.0.0 inside the container only; publish the port to 127.0.0.1 or put a TLS
# proxy in front. Hosted use needs OAPW_WEB_EXTRA_HOSTS (the public host name), which
# also turns the built-in login on.
CMD ["qa-team", "serve", "--no-open", "--port", "7130"]
