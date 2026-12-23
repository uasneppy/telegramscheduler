# The official python:3.11-slim image, pulled from Docker's mirror on Amazon ECR Public.
# GitHub's runners keep getting refused by Docker Hub's sign-in service (429 / 401),
# which failed every CI build before any step ran; this mirror needs no sign-in.
FROM public.ecr.aws/docker/library/python:3.15-slim

# The bot runs as this unprivileged user. The entrypoint starts as root only to give
# DATA_DIR to it (older deployments have a root-owned ./data) and then drops root.
# Build with --build-arg APP_UID=... --build-arg APP_GID=... to match a host user.
ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd --gid "${APP_GID}" app \
    && useradd --uid "${APP_UID}" --gid app --create-home --home-dir /home/app \
       --shell /usr/sbin/nologin app

WORKDIR /app

# Install dependencies first so code changes don't bust this layer.
# requirements.txt is the one pinned dependency list (CI installs the same file).
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py main.py docker_entrypoint.py ./
COPY bot/ ./bot/
# /app stays root-owned and read-only for the bot, so compile the bytecode now
RUN python -m compileall -q config.py main.py bot

# Database and uploaded media live here - mount a volume to persist them.
# Owned by the bot user so a fresh named or anonymous volume is writable too.
ENV DATA_DIR=/data
RUN mkdir -p /data && chown app:app /data
VOLUME ["/data"]

# Healthy while the bot's heartbeat (DATA_DIR/heartbeat, rewritten every 30 s from
# the bot's event loop) is at most 180 s old. See bot/heartbeat.py.
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s --retries=3 \
    CMD ["python", "-I", "/app/bot/heartbeat.py"]

ENTRYPOINT ["python", "-I", "/app/docker_entrypoint.py"]
CMD ["python", "main.py"]
