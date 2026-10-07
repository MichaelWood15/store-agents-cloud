#!/usr/bin/env bash
# Deploy the refund confirm page as a Cloud Run service. It is public on
# purpose: an approver opens it from the link in their email, and the link's
# long random token is the credential (hashed in the database, tied to one
# proposal and one approver, expiring). The page has no listing, no login and
# no way to find proposals without a valid token.
#   bash deploy/gcp/03_deploy_web.sh
set -euo pipefail
source "$(dirname "$0")/env.sh"
IMAGE_REF="$(cat "$(dirname "$0")/.last-image")"
SQL_CONN="${PROJECT_ID}:${REGION}:${SQL_INSTANCE}"
SERVICE="agents-approvals"

gcloud run deploy "$SERVICE" --region "$REGION" --image "$IMAGE_REF" \
  --args="web" \
  --service-account "$WEB_SA" \
  --set-cloudsql-instances "$SQL_CONN" \
  --memory 512Mi --cpu 1 --min-instances 0 --max-instances 2 \
  --allow-unauthenticated \
  --set-env-vars "CLIENT_CONFIG=${CLIENT_CONFIG_FILE},STORE_BASE_URL=${STORE_BASE_URL}" \
  --set-secrets "STORE_API_KEY=store-api-key:latest,DATABASE_URL=database-url:latest,WEB_SECRET=web-secret:latest"

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')"
echo "$URL" > "$(dirname "$0")/.web-url"
cat <<EOF

Approvals page deployed at: $URL
(the root path shows only a short message; approvers reach it through emailed links)
Next: deploy/gcp/04_deploy_jobs.sh, which points the emailed links at this URL.
EOF
