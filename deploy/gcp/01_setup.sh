#!/usr/bin/env bash
# One-time setup of a client's Google Cloud project: APIs, image repository,
# service accounts, Cloud SQL and empty secrets. Run from the project root:
#   bash deploy/gcp/01_setup.sh
# Each step prints what it's about to do. Re-running is mostly safe; existing
# resources produce "already exists" errors that you can ignore.
set -euo pipefail
source "$(dirname "$0")/env.sh"
step() { echo; echo "==> $*"; }

gcloud config set project "$PROJECT_ID"

step "Enabling APIs"
gcloud services enable run.googleapis.com cloudscheduler.googleapis.com artifactregistry.googleapis.com \
  cloudbuild.googleapis.com secretmanager.googleapis.com sqladmin.googleapis.com

step "Artifact Registry repository $REPO"
gcloud artifacts repositories create "$REPO" --repository-format=docker --location="$REGION" || true

step "Service accounts (jobs, web, scheduler)"
gcloud iam service-accounts create agents-jobs --display-name="Store agents jobs" || true
gcloud iam service-accounts create agents-web --display-name="Store agents approvals page" || true
gcloud iam service-accounts create agents-scheduler --display-name="Store agents scheduler" || true
for sa in "$JOBS_SA" "$WEB_SA"; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$sa" --role=roles/cloudsql.client --condition=None
done

step "Cloud SQL Postgres instance $SQL_INSTANCE (smallest tier; takes several minutes)"
gcloud sql instances create "$SQL_INSTANCE" --database-version=POSTGRES_16 --region="$REGION" \
  --edition=enterprise --tier=db-f1-micro --storage-size=10 || true
gcloud sql databases create "$SQL_DB" --instance="$SQL_INSTANCE" || true
DB_PASS="$(openssl rand -base64 24 | tr -d '/+=')"
gcloud sql users create "$SQL_USER" --instance="$SQL_INSTANCE" --password="$DB_PASS" || true
DATABASE_URL="postgresql+psycopg://${SQL_USER}:${DB_PASS}@/${SQL_DB}?host=/cloudsql/${PROJECT_ID}:${REGION}:${SQL_INSTANCE}"

step "Secrets (values for the API keys are added by you, not this script)"
create_secret() { gcloud secrets create "$1" --replication-policy=automatic 2>/dev/null || true; }
for s in anthropic-api-key store-api-key smtp-password slack-webhook-url web-secret database-url; do create_secret "$s"; done
printf '%s' "$DATABASE_URL" | gcloud secrets versions add database-url --data-file=-
openssl rand -base64 32 | tr -d '\n' | gcloud secrets versions add web-secret --data-file=-
for s in anthropic-api-key store-api-key smtp-password slack-webhook-url database-url; do
  gcloud secrets add-iam-policy-binding "$s" --member="serviceAccount:$JOBS_SA" --role=roles/secretmanager.secretAccessor >/dev/null
done
for s in store-api-key web-secret database-url; do
  gcloud secrets add-iam-policy-binding "$s" --member="serviceAccount:$WEB_SA" --role=roles/secretmanager.secretAccessor >/dev/null
done

cat <<EOF

Setup done. Now add the secret values yourself (paste when prompted, then Ctrl-D):
  gcloud secrets versions add anthropic-api-key --data-file=-
  gcloud secrets versions add store-api-key --data-file=-
  gcloud secrets versions add smtp-password --data-file=-        # only if the email transport is smtp
  gcloud secrets versions add slack-webhook-url --data-file=-    # only if delivery is slack
Then run deploy/gcp/02_build.sh.
EOF
