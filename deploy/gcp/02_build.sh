#!/usr/bin/env bash
# Build the image in Google Cloud Build (no local Docker needed; builds for
# linux/amd64, which Cloud Run uses) and push it to Artifact Registry.
#   bash deploy/gcp/02_build.sh
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$(dirname "$0")/../.."
gcloud builds submit --project "$PROJECT_ID" --region "$REGION" --tag "${IMAGE}:${TAG}" .
echo "${IMAGE}:${TAG}" > deploy/gcp/.last-image
echo "Built ${IMAGE}:${TAG}. Next: deploy/gcp/03_deploy_web.sh"
