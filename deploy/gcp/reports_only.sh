#!/usr/bin/env bash
# Phase 1: the morning briefing as one scheduled Cloud Run job that emails the
# report. No Cloud SQL and no confirm page: each run uses a throwaway SQLite
# file in the container, which is fine for reports (the approval queue comes
# with the full deploy). Run after 00_cost_cap.sh.
#   bash deploy/gcp/reports_only.sh
#
# Needs in env.sh: PROJECT_ID, REGION, SCHEDULER_REGION, TIME_ZONE, REPO, IMAGE,
# TAG, STORE_BASE_URL (reachable from the internet), SMTP_HOST, SMTP_PORT,
# SMTP_USER, CLIENT_CONFIG_FILE, SCHEDULE_BRIEFING. Secrets with a value:
# anthropic-api-key, store-api-key, smtp-password.
set -euo pipefail
source "$(dirname "$0")/env.sh"
HERE="$(cd "$(dirname "$0")" && pwd)"
step() { echo; echo "==> $*"; }

case "$STORE_BASE_URL" in
  *REPLACE*|*localhost*|*127.0.0.1*) echo "STORE_BASE_URL ($STORE_BASE_URL) isn't reachable from Google Cloud. Set it first."; exit 1;;
esac

step "APIs for the jobs"
gcloud services enable run.googleapis.com cloudscheduler.googleapis.com artifactregistry.googleapis.com \
  cloudbuild.googleapis.com secretmanager.googleapis.com --project "$PROJECT_ID"

step "Image repository"
gcloud artifacts repositories create "$REPO" --repository-format=docker --location="$REGION" --project "$PROJECT_ID" 2>/dev/null || echo "(exists)"

step "Service accounts"
gcloud iam service-accounts create agents-jobs --display-name="Store agents jobs" --project "$PROJECT_ID" 2>/dev/null || echo "(jobs account exists)"
gcloud iam service-accounts create agents-scheduler --display-name="Store agents scheduler" --project "$PROJECT_ID" 2>/dev/null || echo "(scheduler account exists)"

step "Secrets (values must already be added by you)"
missing=0
for s in anthropic-api-key store-api-key smtp-password; do
  gcloud secrets create "$s" --replication-policy=automatic --project "$PROJECT_ID" 2>/dev/null || true
  gcloud secrets add-iam-policy-binding "$s" --project "$PROJECT_ID" \
    --member="serviceAccount:$JOBS_SA" --role=roles/secretmanager.secretAccessor >/dev/null
  if ! gcloud secrets versions list "$s" --project "$PROJECT_ID" --filter="state=ENABLED" --limit=1 --format='value(name)' | grep -q .; then
    echo "  MISSING a value: $s   ->  gcloud secrets versions add $s --data-file=- --project $PROJECT_ID"; missing=1
  fi
done
[ "$missing" = 0 ] || { echo "Add the missing secret values (paste, then Ctrl-D) and run this again."; exit 1; }

step "Building the image in Cloud Build"
bash "$HERE/02_build.sh"
IMAGE_REF="$(cat "$HERE/.last-image")"

step "Job agents-briefing"
gcloud run jobs deploy agents-briefing --region "$REGION" --project "$PROJECT_ID" --image "$IMAGE_REF" \
  --args="run,briefing" --memory 2Gi --cpu 1 --task-timeout 15m --max-retries 0 \
  --service-account "$JOBS_SA" \
  --set-env-vars "CLIENT_CONFIG=${CLIENT_CONFIG_FILE},STORE_BASE_URL=${STORE_BASE_URL},SMTP_HOST=${SMTP_HOST},SMTP_PORT=${SMTP_PORT},SMTP_USER=${SMTP_USER}" \
  --set-secrets "ANTHROPIC_API_KEY=anthropic-api-key:latest,STORE_API_KEY=store-api-key:latest,SMTP_PASSWORD=smtp-password:latest"
gcloud run jobs add-iam-policy-binding agents-briefing --region "$REGION" --project "$PROJECT_ID" \
  --member="serviceAccount:$SCHEDULER_SA" --role=roles/run.invoker >/dev/null

step "Schedule: ${SCHEDULE_BRIEFING} (${TIME_ZONE})"
URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/agents-briefing:run"
if gcloud scheduler jobs describe agents-briefing --location "$SCHEDULER_REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud scheduler jobs update http agents-briefing --location "$SCHEDULER_REGION" --project "$PROJECT_ID" \
    --schedule="$SCHEDULE_BRIEFING" --time-zone="$TIME_ZONE" --uri="$URI" --http-method POST --oauth-service-account-email "$SCHEDULER_SA"
else
  gcloud scheduler jobs create http agents-briefing --location "$SCHEDULER_REGION" --project "$PROJECT_ID" \
    --schedule="$SCHEDULE_BRIEFING" --time-zone="$TIME_ZONE" --uri="$URI" --http-method POST --oauth-service-account-email "$SCHEDULER_SA"
fi

cat <<EOF

Done. To test now instead of waiting for 8:00:
  gcloud run jobs execute agents-briefing --region $REGION --project $PROJECT_ID --wait
Then check your inbox (and spam) for "Morning briefing · ...".
EOF
