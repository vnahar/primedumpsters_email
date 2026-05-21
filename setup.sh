#!/usr/bin/env bash
# AP Inbox Automation -- one-shot installer for Cloudways (Ubuntu master SSH, run as root).
# Idempotent: safe to re-run after editing .env or pulling new code.

set -euo pipefail

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "setup.sh must be run as root (sudo bash setup.sh)" >&2
  exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ ! -f "${REPO_DIR}/.env" ]]; then
  echo ".env not found at ${REPO_DIR}/.env -- copy .env.example, fill it in, then re-run." >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "${REPO_DIR}/.env"
set +a

APP_DIR="${APP_DIR:-/opt/ap-pipeline}"
APP_USER="${APP_USER:-ap}"
DB_NAME="${DB_NAME:-ap_pipeline}"
DB_USER="${DB_USER:-ap_pipeline}"
DB_PASSWORD="${DB_PASSWORD:?DB_PASSWORD must be set in .env}"

echo "==> Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
  python3.11 python3.11-venv python3.11-dev \
  postgresql postgresql-contrib \
  supervisor \
  build-essential libpq-dev \
  ca-certificates curl gettext-base

echo "==> Ensuring system user '${APP_USER}' exists"
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --shell /usr/sbin/nologin "${APP_USER}"
fi

echo "==> Provisioning Postgres role + database"
systemctl enable --now postgresql

# Role
ROLE_EXISTS="$(sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='${DB_USER}'" || true)"
if [[ "${ROLE_EXISTS}" != "1" ]]; then
  sudo -u postgres psql -c "CREATE ROLE \"${DB_USER}\" LOGIN PASSWORD '${DB_PASSWORD}';"
else
  sudo -u postgres psql -c "ALTER ROLE \"${DB_USER}\" WITH PASSWORD '${DB_PASSWORD}';"
fi

# DB
DB_EXISTS="$(sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" || true)"
if [[ "${DB_EXISTS}" != "1" ]]; then
  sudo -u postgres createdb -O "${DB_USER}" "${DB_NAME}"
fi

echo "==> Applying schema"
sudo -u postgres psql -d "${DB_NAME}" -v ON_ERROR_STOP=1 -f "${REPO_DIR}/db/schema.sql"
sudo -u postgres psql -d "${DB_NAME}" -c "GRANT ALL ON ALL TABLES IN SCHEMA public TO \"${DB_USER}\";"
sudo -u postgres psql -d "${DB_NAME}" -c "GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO \"${DB_USER}\";"

echo "==> Syncing repo to ${APP_DIR}"
mkdir -p "${APP_DIR}"
# rsync everything except VCS, venv, caches, secrets
rsync -a --delete \
  --exclude='.git/' \
  --exclude='primedump-env/' \
  --exclude='__pycache__/' \
  --exclude='.env' \
  --exclude='credentials/' \
  --exclude='cache/' \
  "${REPO_DIR}/" "${APP_DIR}/"
install -m 600 -o "${APP_USER}" -g "${APP_USER}" "${REPO_DIR}/.env" "${APP_DIR}/.env"
mkdir -p "${APP_DIR}/credentials" "${APP_DIR}/cache" /var/log/supervisor
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"

echo "==> Creating virtualenv 'primedump-env'"
if [[ ! -d "${APP_DIR}/primedump-env" ]]; then
  sudo -u "${APP_USER}" python3.11 -m venv "${APP_DIR}/primedump-env"
fi
sudo -u "${APP_USER}" "${APP_DIR}/primedump-env/bin/pip" install --upgrade pip wheel
sudo -u "${APP_USER}" "${APP_DIR}/primedump-env/bin/pip" install -r "${APP_DIR}/requirements.txt"

echo "==> Installing supervisord config"
APP_DIR="${APP_DIR}" APP_USER="${APP_USER}" \
  envsubst '${APP_DIR} ${APP_USER}' \
  < "${APP_DIR}/supervisor/ap-pipeline.conf" \
  > /etc/supervisor/conf.d/ap-pipeline.conf

systemctl enable --now supervisor
supervisorctl reread
supervisorctl update

cat <<EOF

==> setup.sh complete.

Next steps:
  1. On a workstation with a browser, run:
        python3 scripts/auth_google.py    # produces credentials/google_token.json
        python3 scripts/auth_zoho.py      # produces credentials/zoho_token.json
  2. scp the resulting credentials/ directory to ${APP_DIR}/credentials/ on this server,
     chown to ${APP_USER}:${APP_USER}, chmod 600.
  3. Fill in any missing IDs in ${APP_DIR}/.env:
        DRIVE_HAULER_INVOICES_FOLDER_ID, DRIVE_CREDIT_MEMOS_FOLDER_ID,
        ZOHO_ADD_PAYMENT_REQUEST_TRANSITION_ID, UNKNOWN_HAULER_ID,
        SLACK_WEBHOOK_* etc.
  4. supervisorctl start ap-pipeline:*
  5. tail -F /var/log/supervisor/ap-*.log

EOF
