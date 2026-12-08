#!/usr/bin/env bash
set -o errexit

if [ -z "${DATABASE_URL:-}" ]; then
  echo "ERROR: DATABASE_URL environment variable must be set for scheduled jobs."
  exit 1
fi

python manage.py run_scheduled_tasks
