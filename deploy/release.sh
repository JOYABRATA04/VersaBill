#!/bin/sh
set -eu
python manage.py check --deploy --fail-level ERROR
python manage.py migrate --plan
python manage.py migrate --noinput
