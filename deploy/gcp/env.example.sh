# Copy to deploy/gcp/env.sh (git-ignored) and fill in. One file per client:
# each client gets their own Google Cloud project.

export PROJECT_ID="client-store-agents"        # the client's dedicated project
export REGION="us-east1"                       # Cloud Run, Artifact Registry and Cloud SQL region
export SCHEDULER_REGION="us-east1"             # Cloud Scheduler region
export TIME_ZONE="America/New_York"            # the client's timezone for schedules
export CLIENT_SLUG="demo"                      # short name used in resource names
export CLIENT_CONFIG_FILE="config/client.example.toml"  # baked into the image path below

export REPO="store-agents"                     # Artifact Registry repository
export IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/agents"
export TAG="$(date +%Y%m%d-%H%M)"              # override to deploy a specific build

export SQL_INSTANCE="store-agents-db"
export SQL_DB="store_agents"
export SQL_USER="store_agents"

export STORE_BASE_URL="https://store.example.com"   # the client's store API base URL

# Email (only used when [email] transport = "smtp" in the client config).
# The password goes in Secret Manager as smtp-password, not here.
export SMTP_HOST="smtp.example.com"             # e.g. smtp.sendgrid.net, email-smtp.REGION.amazonaws.com
export SMTP_PORT="587"
export SMTP_USER="apikey-or-username"

# Schedules (cron, in TIME_ZONE)
export SCHEDULE_BRIEFING="0 8 * * *"
export SCHEDULE_SWEEP="15 8 * * *"
export SCHEDULE_RETURNS="0 9,15 * * *"

# Service accounts
export JOBS_SA="agents-jobs@${PROJECT_ID}.iam.gserviceaccount.com"
export WEB_SA="agents-web@${PROJECT_ID}.iam.gserviceaccount.com"
export SCHEDULER_SA="agents-scheduler@${PROJECT_ID}.iam.gserviceaccount.com"
