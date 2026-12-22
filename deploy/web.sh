#!/bin/sh
set -eu
python manage.py collectstatic --noinput
export DJANGO_DB_CONN_MAX_AGE=0
exec gunicorn VirsaBill.asgi:application \
  --bind "0.0.0.0:${PORT:-8000}" \
  --worker-class asgi --workers "${MINTY_WEB_WORKERS:-1}" --asgi-lifespan on \
  --timeout "${MINTY_WEB_TIMEOUT:-30}" --graceful-timeout "${MINTY_GRACEFUL_TIMEOUT:-25}" \
  --no-control-socket --error-logfile -
