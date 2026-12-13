# trip-api: P2P2027 trip documents for the garbanzo.monster frontend.
FROM python:3.13-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api/ ./api/

# Runs unprivileged. compose.yaml overrides the uid to match the owner of the
# bind-mounted publish directory, whose files sync-trip-docs.sh writes with
# mode 600.
RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 5008

# One worker: this serves two small text files to one or two people.
CMD ["gunicorn", "--bind", "0.0.0.0:5008", "--workers", "1", \
     "--timeout", "30", "--access-logfile", "-", "api:create_app()"]
