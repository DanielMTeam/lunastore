FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV MALLOC_ARENA_MAX=2

WORKDIR /app

RUN apt-get update && apt-get install -y \
    libz-dev \
    libjpeg-dev \
    libfreetype6-dev \
    fonts-dejavu-core \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install -r requirements.txt

COPY . .

# Fail the build if Git LFS left a pointer instead of the GeoIP database.
RUN python -c "import maxminddb; reader = maxminddb.open_database('apps/core/geolocation/geo.mmdb'); reader.close()"

ENV DJANGO_SETTINGS_MODULE=lunastore.settings

EXPOSE 8000

CMD ["gunicorn", "-c", "gunicorn.conf.py", "lunastore.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "4"]
