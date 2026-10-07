#!/usr/bin/env bash
# Create or update one Cloud Run job per agent, then schedule each with Cloud
# Scheduler. Uses the image from 02_build.sh and the page URL from 03_deploy_web.sh.
#   bash deploy/gcp/04_deploy_jobs.sh
set -euo pipefail
source "$(dirname "$0")/env.sh"
HERE="$(dirname "$0")"
IMAGE_REF="$(cat "$HERE/.last-image")"
WEB_URL="$(cat "$HERE/.web-url")"
SQL_CONN="${PROJECT_ID}:${REGION}:${SQL_INSTANCE}"

# Pin secret versions in production (Google recommends it); "latest" keeps the scaffold simple.
SECRETS="ANTHROPIC_API_KEY=anthropic-api-key:latest,STORE_API_KEY=store-api-key:latest,DATABASE_URL=database-url:latest"
if gcloud secrets versions list smtp-password --limit=1 --format='value(name)' 2>/dev/null | grep -q .; then
  SECRETS="${SECRETS},SMTP_PASSWORD=smtp-password:latest"
fi
if gcloud secrets versions list slack-webhook-url --limit=1 --format='value(name)' 2>/dev/null | grep -q .; then
  SECRETS="${SECRETS},SLACK_WEBHOOK_URL=slack-webhook-url:latest"
fi
ENVVARS="CLIENT_CONFIG=${CLIENT_CONFIG_FILE},STORE_BASE_URL=${STORE_BASE_URL},PUBLIC_BASE_URL=${WEB_URL},SMTP_HOST=${SMTP_HOST},SMTP_PORT=${SMTP_PORT},SMTP_USER=${SMTP_USER}"

deploy_job() {  # name, agent, schedule
  local name="agents-$1"
  echo; echo "==> Job $name"
  gcloud run jobs deploy "$name" --region "$REGION" --image "$IMAGE_REF" \
    --args="run,$2" \
    --memory 2Gi --cpu 1 --task-timeout 15m --max-retries 0 \
    --service-account "$JOBS_SA" \
    --set-cloudsql-instances "$SQL_CONN" \
    --set-env-vars "$ENVVARS" \
    --set-secrets "$SECRETS"

  gcloud run jobs add-iam-policy-binding "$name" --region "$REGION" \
    --member="serviceAccount:$SCHEDULER_SA" --role=roles/run.invoker >/dev/null

  local uri="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${name}:run"
  if gcloud scheduler jobs describe "$name" --location "$SCHEDULER_REGION" >/dev/null 2>&1; then
    gcloud scheduler jobs update http "$name" --location "$SCHEDULER_REGION" --schedule="$3" --time-zone="$TIME_ZONE" \
      --uri="$uri" --http-method POST --oauth-service-account-email "$SCHEDULER_SA"
  else
    gcloud scheduler jobs create http "$name" --location "$SCHEDULER_REGION" --schedule="$3" --time-zone="$TIME_ZONE" \
      --uri="$uri" --http-method POST --oauth-service-account-email "$SCHEDULER_SA"
  fi
}

deploy_job briefing briefing "$SCHEDULE_BRIEFING"
deploy_job sweep sweep "$SCHEDULE_SWEEP"
deploy_job returns returns-prep "$SCHEDULE_RETURNS"

cat <<EOF

Jobs deployed and scheduled. Before relying on email, send yourself a test through a job's environment:
  gcloud run jobs execute agents-briefing --region $REGION --wait
Then try the whole refund flow with a real return request in the store.
Logs: Cloud Console > Cloud Run > Jobs > agents-briefing > Logs
EOF
