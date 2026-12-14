FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /app
COPY requirements.txt .
# pst-utils: readpst for importing Outlook .pst files
RUN apt-get update && apt-get install -y --no-install-recommends pst-utils && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --uid 1000 --create-home mailsync \
    && mkdir -p /data && chown mailsync /data
COPY app ./app

USER mailsync
VOLUME /data
EXPOSE 8000
# Single worker on purpose: the job scheduler runs inside the web process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
