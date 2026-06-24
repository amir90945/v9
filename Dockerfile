FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Keep image typography identical to local/test output. Font files are installed
# from the Debian repository and are not bundled in this project.
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && addgroup --system vordex \
    && adduser --system --ingroup vordex vordex

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY . .
RUN mkdir -p /app/data/backups /app/logs \
    && chown -R vordex:vordex /app

USER vordex

HEALTHCHECK --interval=30s --timeout=10s --start-period=45s --retries=3 \
  CMD python scripts/healthcheck.py --max-age 120 || exit 1

CMD ["python", "bot.py"]
