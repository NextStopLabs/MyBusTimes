#!/bin/sh
# Run DB migrations on container startup so new tables (e.g. moderation_*)
# exist before gunicorn serves traffic / healthchecks.
# Fail-open: if migrate fails, still start the app - the moderation
# middleware returns EMPTY_STATUS when tables are missing.
set -e

if [ -f /app/manage.py ]; then
  echo "Running migrations..."
  python /app/manage.py migrate --noinput || echo "WARNING: migrate failed, starting app anyway"
else
  echo "WARNING: /app/manage.py not found, skipping migrate"
fi

exec "$@"
