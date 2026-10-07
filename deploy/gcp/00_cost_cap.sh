#!/usr/bin/env bash
# Hard spending cap for the project. Run this FIRST, right after linking
# billing and before any other script, so nothing billable exists without it.
#   CAP_USD=20 BILLING_ACCOUNT=XXXXXX-XXXXXX-XXXXXX bash deploy/gcp/00_cost_cap.sh
#
# Creates: a Pub/Sub topic, a service account allowed to unlink billing from
# this project only, the cap function, and a budget that notifies the topic.
# Then sends a DRY-RUN over-budget message and checks the function's log says
# it would have disabled billing. Nothing is actually disabled by the test.
set -euo pipefail
source "$(dirname "$0")/env.sh"
: "${CAP_USD:?Set CAP_USD, e.g. CAP_USD=20}"
: "${BILLING_ACCOUNT:?Set BILLING_ACCOUNT to your billing account ID}"
TOPIC="billing-cap"
FN="billing-cap"
FN_SA="billing-cap-fn@${PROJECT_ID}.iam.gserviceaccount.com"
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
step() { echo; echo "==> $*"; }

step "Checking billing is linked (the cap can't be deployed without it)"
[ "$(gcloud billing projects describe "$PROJECT_ID" --format='value(billingEnabled)')" = "True" ] \
  || { echo "Billing is not enabled on $PROJECT_ID. Link it first."; exit 1; }

step "Enabling only the APIs the cap needs"
gcloud services enable cloudbilling.googleapis.com billingbudgets.googleapis.com pubsub.googleapis.com \
  cloudfunctions.googleapis.com run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  eventarc.googleapis.com --project "$PROJECT_ID"

step "Pub/Sub topic $TOPIC"
gcloud pubsub topics create "$TOPIC" --project "$PROJECT_ID" 2>/dev/null || echo "(exists)"

step "Service account for the function, allowed to change billing on this project only"
gcloud iam service-accounts create billing-cap-fn --display-name="Billing cap function" --project "$PROJECT_ID" 2>/dev/null || echo "(exists)"
# Project Billing Manager + Browser on this project let it read and unlink the
# project's billing, without admin rights over the billing account (Google's guide
# uses Billing Admin). Project Billing Manager alone failed the read with a 403;
# adding Browser fixed it (tested 2026-10-07). The dry-run test below re-checks.
for role in roles/billing.projectManager roles/browser; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$FN_SA" \
    --role="$role" --condition=None >/dev/null
done

step "Deploying the cap function"
gcloud functions deploy "$FN" --gen2 --project "$PROJECT_ID" --region "$REGION" \
  --runtime=python312 --source="$(dirname "$0")/cost_cap" --entry-point=stop_billing \
  --trigger-topic="$TOPIC" --service-account="$FN_SA" \
  --set-env-vars="TARGET_PROJECT=$PROJECT_ID" --max-instances=1 --memory=256Mi

# The trigger delivers messages as $FN_SA, which must be allowed to invoke the
# function's Cloud Run service; without this every delivery is refused.
gcloud run services add-iam-policy-binding "$FN" --region "$REGION" --project "$PROJECT_ID" \
  --member="serviceAccount:$FN_SA" --role=roles/run.invoker >/dev/null

step "Budget of \$${CAP_USD} on this project, notifying the cap (alerts at 50/90/100%)"
EXISTING="$(gcloud billing budgets list --billing-account="$BILLING_ACCOUNT" \
  --filter="displayName='${PROJECT_ID} hard cap'" --format='value(name)' 2>/dev/null | head -1)"
if [ -n "$EXISTING" ]; then
  echo "(budget exists: $EXISTING; update it in the console to change the amount)"
else
  gcloud billing budgets create --billing-account="$BILLING_ACCOUNT" \
    --display-name="${PROJECT_ID} hard cap" --budget-amount="${CAP_USD}USD" \
    --filter-projects="projects/${PROJECT_NUMBER}" \
    --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0 \
    --notifications-rule-pubsub-topic="projects/${PROJECT_ID}/topics/${TOPIC}"
fi

step "Testing with a DRY-RUN over-budget message (billing is NOT touched)"
MSG="{\"costAmount\": $((CAP_USD + 1)), \"budgetAmount\": ${CAP_USD}, \"currencyCode\": \"USD\", \"dryRun\": true}"
gcloud pubsub topics publish "$TOPIC" --project "$PROJECT_ID" --message="$MSG" >/dev/null
echo "Waiting for the function to run..."
for i in $(seq 1 24); do
  sleep 10
  if gcloud functions logs read "$FN" --gen2 --project "$PROJECT_ID" --region "$REGION" --limit=20 2>/dev/null \
      | grep -q "DRY RUN: would disable billing"; then
    echo "PASS: the cap function received the message, could read billing, and would have disabled it."
    echo "Billing is still enabled: $(gcloud billing projects describe "$PROJECT_ID" --format='value(billingEnabled)')"
    exit 0
  fi
done
echo "FAIL: no dry-run confirmation in the function logs after 4 minutes. Check:"
echo "  gcloud functions logs read $FN --gen2 --region $REGION --project $PROJECT_ID"
exit 1
