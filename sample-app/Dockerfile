FROM python:3.11-alpine@sha256:da9a76d02c65b0c36a747267b4fb1947b7809e36fb777451979671f624980db2

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Apply signed Alpine updates available after the pinned base release.
RUN apk add --no-cache --upgrade apk-tools=3.0.12-r0 libapk=3.0.12-r0 libffi=3.8.3-r0 \
    && addgroup -S -g 10001 app \
    && adduser -S -D -H -u 10001 -G app -s /sbin/nologin app

WORKDIR /app
COPY requirements.lock .
RUN python -m pip uninstall -y setuptools wheel \
    && python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.lock \
    && python -m pip check \
    && python -m pip uninstall -y pip

COPY --chmod=0444 app.py .
USER 10001:10001
EXPOSE 8080
STOPSIGNAL SIGTERM
CMD ["gunicorn", "--no-control-socket", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "2", "--worker-tmp-dir", "/tmp", "--graceful-timeout", "10", "--access-logfile", "-", "--error-logfile", "-", "app:app"]
