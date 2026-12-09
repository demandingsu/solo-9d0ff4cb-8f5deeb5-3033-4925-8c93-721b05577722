FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY wsgi.py .

RUN mkdir -p /data/uploads /data/tmp /data/packages
ENV ARCHIVE_DATA=/data \
    MAX_UPLOAD_MB=512

EXPOSE 8080

# Single worker process so the RSS budget is measured for one Linux process;
# threads keep concurrent downloads responsive while uploads are streaming.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", \
     "--timeout", "600", "wsgi:app"]
