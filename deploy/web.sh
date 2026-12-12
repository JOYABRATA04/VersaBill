#!/bin/sh
set -eu
python manage.py collectstatic --noinput
exec gunicorn VirsaBill.wsgi:application \
  --bind "0.0.0.0:${PORT:-8000}" \
  --worker-class gthread --workers "${MINTY_WEB_WORKERS:-2}" --threads "${MINTY_WEB_THREADS:-2}" \
  --timeout "${MINTY_WEB_TIMEOUT:-30}" --graceful-timeout "${MINTY_GRACEFUL_TIMEOUT:-25}" \
  --no-control-socket --error-logfile -
