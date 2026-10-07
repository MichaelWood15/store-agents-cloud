"""Hard spending cap: a Cloud Run function (gen 2) triggered by the project's
budget notifications on Pub/Sub. When reported cost exceeds the budget it
removes the billing account from the project, which stops every paid resource
in it. Pattern from Google's "Disable billing usage with notifications" guide.

Caveats (from that guide): cost data arrives with a delay, so spending can
overshoot a little before this runs; and removing billing shuts down all
resources in the project, which may be deleted. Use it on test projects or
where a hard stop matters more than uptime.

A message with "dryRun": true is logged and acted on as if real, except the
billing change itself is skipped. Used by 00_cost_cap.sh to test the wiring.
"""
import base64
import json
import os

import functions_framework
from google.cloud import billing_v1

PROJECT_ID = os.environ["TARGET_PROJECT"]
PROJECT_NAME = f"projects/{PROJECT_ID}"


@functions_framework.cloud_event
def stop_billing(cloud_event) -> None:
    data = json.loads(base64.b64decode(cloud_event.data["message"]["data"]).decode("utf-8"))
    cost = float(data.get("costAmount", 0))
    budget = float(data.get("budgetAmount", 0))
    dry_run = bool(data.get("dryRun"))
    print(json.dumps({"event": "budget_notification", "cost": cost, "budget": budget,
                      "currency": data.get("currencyCode"), "dryRun": dry_run}))

    if budget <= 0 or cost <= budget:
        print(f"No action: cost {cost} is within budget {budget}.")
        return

    client = billing_v1.CloudBillingClient()
    info = client.get_project_billing_info(name=PROJECT_NAME)
    if not info.billing_enabled:
        print(f"Billing already disabled on {PROJECT_ID}.")
        return
    if dry_run:
        print(f"DRY RUN: would disable billing on {PROJECT_ID} (cost {cost} > budget {budget}).")
        return

    client.update_project_billing_info(
        name=PROJECT_NAME, project_billing_info=billing_v1.ProjectBillingInfo(billing_account_name="")
    )
    print(f"Billing DISABLED on {PROJECT_ID}: cost {cost} exceeded budget {budget}.")
