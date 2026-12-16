FROM python:3.11-slim

WORKDIR /app

# Install dependencies first so code changes don't bust this layer.
# requirements.txt is the one pinned dependency list (CI installs the same file).
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py main.py ./
COPY bot/ ./bot/

# Database and uploaded media live here - mount a volume to persist them
ENV DATA_DIR=/data
VOLUME ["/data"]

CMD ["python", "main.py"]
