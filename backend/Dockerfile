FROM python:3.11.18-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

WORKDIR /app

# Install system dependencies (no SSH server)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential curl git \
    && rm -rf /var/lib/apt/lists/*

# Exactly the tested versions, checked against their checksums
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

# Install Playwright browsers to a shared path accessible by all users.
# The locked Playwright version decides the browser version.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install chromium && \
    playwright install-deps chromium && \
    chmod -R a+rx /ms-playwright && \
    rm -rf /var/lib/apt/lists/*

# Create non-root user and hand ownership of /app
RUN groupadd -r sutra && useradd -r -g sutra -d /app -s /bin/bash sutra \
    && chown sutra:sutra /app

# .dockerignore keeps keys and local data out of this
COPY --chown=sutra:sutra . .
RUN pip install --no-cache-dir --no-deps --no-build-isolation -e . && chmod +x start.sh

USER sutra

EXPOSE 8000
ENTRYPOINT ["./start.sh"]
