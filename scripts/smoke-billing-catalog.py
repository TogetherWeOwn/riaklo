"""Verify the repriced catalog on an isolated workers.dev site with Stripe test Checkout."""

import argparse
from contextlib import ExitStack
import hmac
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlencode

from paid_smoke import API, ROOT, Core, Site, Stripe, check, http, revision, run_build


GB = 1_000_000_000
APPS = ["drive", "docs", "sheets"]
OFFERS = {
    "drive": (600, 100, ["drive"]),
    "docs": (500, 10, ["docs"]),
    "sheets": (500, 10, ["sheets"]),
    "bundle": (1200, 250, APPS),
}
JSON_HEADERS = {"Content-Type": "application/json"}
STORAGE = "/billing/v1/storage"
PLAN = "/account/plan"


def verify_offers(core):
    catalog, request_id = core.billing("/billing/v1/offers")
    offers = {
        row["plan"]: (row["monthly_cents"], row["included_storage_bytes"], row["apps"])
        for row in catalog["offers"]
    }
    expected = {plan: (cents, gb * GB, apps) for plan, (cents, gb, apps) in OFFERS.items()}
    check(catalog["currency"] == "usd" and offers == expected, "Unexpected launched USD offers", request_id)
    print(f"Core catalog verified for Drive, Docs, Sheets and the bundle ({request_id})", flush=True)


def buy(core, stripe, plan):
    checkout, request_id = core.billing(
        "/billing/checkout", method="POST", headers=JSON_HEADERS, body=json.dumps({"plan": plan}).encode(),
    )
    stripe.pay(checkout["url"], core.origin, core.email, request_id)
    return stripe.receipt(OFFERS[plan][0], core.email)


def plan_page(core, fields=None, expected=(200,)):
    headers = {"Cookie": f"__Host-session={core.session}"}
    method = "GET"
    if fields is not None:
        method = "POST"
        headers.update({"Origin": core.origin, "Content-Type": "application/x-www-form-urlencoded"})
    body, request_id = http("Core plan page", core.origin + PLAN, method=method, headers=headers,
                            body=urlencode(fields).encode() if fields is not None else None, expected=expected)
    return body.decode(), request_id


def hidden(page, field, request_id):
    match = re.search(rf'name="{field}" value="([A-Za-z0-9_-]+)"', page)
    check(match is not None, f"Plan form is missing {field}", request_id)
    return match[1]


def snapshot(core, sequence, at, retained):
    raw, request_id = http(
        "Core storage snapshot", core.origin + STORAGE + "/snapshots", method="POST",
        token=core.writer, headers=JSON_HEADERS, body=json.dumps({
            "subject": core.subject, "id": f"usage-{sequence}", "at": at,
            "sequence": sequence, "total_bytes": retained,
        }).encode(),
    )
    check(json.loads(raw).get("recorded") is True, "Core did not record the storage balance", request_id)


def verify_metering(core):
    status, request_id = core.billing(STORAGE)
    included = 120 * GB
    retained = 121 * GB
    cap = 3
    limit = included + cap * GB
    start, end = status["period_start"], status["period_end"]
    check(status["storage_limit_bytes"] == included and status["accepted_at"] is None,
          "Extra capacity was available without consent", request_id)
    snapshot(core, 0, start, retained)

    def estimate_cents(at):
        # 5 cents per GB-month, prorated from consent and rounded half up.
        seconds = end - start
        numerator = 5 * (end - at)
        return (2 * numerator + seconds) // (2 * seconds)

    quote, request_id = core.billing(
        STORAGE + "/quote", method="POST", headers=JSON_HEADERS, body=json.dumps({"extra_storage_gb": cap}).encode(),
    )
    projected_at = quote["projection_starts_at"]
    check(quote["currency"] == "usd" and quote["rate_microusd_per_gb_month"] == 50_000
          and quote["included_storage_bytes"] == included and quote["retained_bytes"] == retained
          and quote["storage_limit_bytes"] == limit and quote["extra_storage_gb"] == cap
          and int(quote["gb_month_byte_seconds"]) == GB * (end - start)
          and int(quote["projected_overage_byte_seconds"]) == (retained - included) * (end - projected_at)
          and quote["projected_charge_cents"] == estimate_cents(projected_at)
          and quote["monthly_spend_cap_cents"] == 15,
          "Storage quote did not match the pooled allowance, retained usage and capped estimate", request_id)
    print(f"Core quoted usage and the time-weighted $0.05/GB-month rate ({request_id})", flush=True)

    page, request_id = plan_page(core)
    csrf = hidden(page, "csrf_token", request_id)
    page, request_id = plan_page(core, {"csrf_token": csrf, "action": "quote", "extra_storage_gb": cap})
    check(all(value in page for value in ("Review metered storage", "120 GB", "121 GB", "$0.05", "$0.15",
                 "Projected overage charge", "Confirm and turn on metered storage")),
          "Plan confirmation must show usage, allowance, rate, projection and spend cap", request_id)
    quote_id = hidden(page, "quote_id", request_id)
    pending, request_id = core.billing(STORAGE)
    check(pending["accepted_at"] is None and pending["storage_limit_bytes"] == included,
          "Rendering a quote changed the write limit before confirmation", request_id)
    plan_page(core, {"csrf_token": csrf, "action": "activate", "quote_id": quote_id}, expected=(303,))
    # API clients can safely retry the same confirmation after the form succeeds.
    activation, request_id = core.billing(
        STORAGE + "/activate", method="POST", headers=JSON_HEADERS,
        body=json.dumps({"quote_id": quote_id}).encode(),
    )
    accepted_at = activation["accepted_at"]
    check(projected_at <= accepted_at < end, "Storage quote acceptance was outside the billing window", request_id)
    status, request_id = core.billing(STORAGE)
    check(status["accepted_at"] == accepted_at and status["extra_storage_gb"] == cap and not status["suspended"]
          and status["storage_limit_bytes"] == limit and status["retained_bytes"] == retained
          and status["projected_charge_cents"] == estimate_cents(accepted_at),
          "Active storage status did not match the accepted cap, usage and estimate", request_id)
    print(f"Core returned the accepted 123 GB write limit and current estimate ({request_id})", flush=True)

    baseline, _ = core.billing("/billing/v1/suite")
    for sequence, bytes_used, notice, paused in ((1, 122_400_000_000, 80, False), (2, limit, 100, True)):
        snapshot(core, sequence, accepted_at, bytes_used)
        suite, request_id = core.billing("/billing/v1/suite")
        storage = suite["storage"]
        check(storage["retained_bytes"] == bytes_used and storage["cap_notice_percent"] == notice
              and storage["uploads_paused"] is paused and storage["monthly_spend_cap_cents"] == 15
              and suite["entitlements"] == baseline["entitlements"]
              and suite["launcher"] == baseline["launcher"] and suite["exports"] == baseline["exports"],
              "Cap status must apply only to new uploads", request_id)
        page, request_id = plan_page(core)
        check(f"{notice}% of your storage spend cap reached" in page and "Export from Drive" in page
              and ("New uploads are paused" in page) is paused, "Cap notice is missing on Your plan", request_id)
        print(f"Confirmed {notice}% cap notice and export access ({request_id})", flush=True)


def verify_duplicate_checkout(site, core, stripe):
    before, request_id = core.billing("/billing/v1/suite")
    session, _ = stripe.call("GET", f"/checkout/sessions/{stripe.session}")
    events, request_id = stripe.call("GET", "/events?" + urlencode({
        "type": "checkout.session.completed", "created[gte]": session["created"], "limit": 100,
    }))
    event = next((item for item in events["data"] if item["data"]["object"]["id"] == stripe.session), None)
    check(event is not None and event["livemode"] is False, "Synthetic Checkout event unavailable", request_id)

    def receipt():
        return site.cf("POST", core.query, {"sql": """
            SELECT event.revision, checkout.entitlement_revision FROM billing_entitlement_events AS event
            JOIN billing_checkouts AS checkout ON checkout.id = event.checkout_id
            WHERE event.id = ? AND checkout.stripe_session = ?
        """, "params": [event["id"], stripe.session]})[0]["results"]

    original = receipt()
    check(len(original) == 1, "Original Stripe event must have one entitlement receipt", request_id)
    body = json.dumps(event).encode()
    timestamp = int(time.time())
    mac = hmac.digest(core.webhook_secret.encode(), f"{timestamp}.".encode() + body, "sha256").hex()
    raw, request_id = http("Replay Stripe test Checkout event", core.origin + "/billing/webhook", method="POST",
                           headers={**JSON_HEADERS, "Stripe-Signature": f"t={timestamp},v1={mac}"}, body=body)
    check(raw == b"received" and receipt() == original, "Duplicate event changed the entitlement receipt", request_id)
    after, request_id = core.billing("/billing/v1/suite")
    check(after == before, "Duplicate event changed metering, access or exports", request_id)
    print(f"Duplicate Stripe test event left cap and access intact ({request_id})", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", help="Fresh test-site key, such as pr123 or catalogv2rehearsal")
    args = parser.parse_args()
    if not re.fullmatch(r"(?:pr[1-9][0-9]{0,9}|catalogv2[a-z0-9]{1,18})", args.lane):
        parser.error("Use a PR key or a lowercase row slug beginning with catalogv2")

    sha = revision(ROOT)
    run_build(API, "worker-build", "--release", ".", "--locked")
    run_build(ROOT, "npm", "run", "build")
    with TemporaryDirectory(prefix="billing-catalog-smoke-") as temp, ExitStack() as cleanup:
        site = Site(Path(temp), args.lane, cleanup)
        stripe = Stripe(cleanup)
        core = Core(site, stripe, sha, launched_apps=APPS, metering=True, suite=True)
        core.verify_bad_webhook()
        verify_offers(core)
        core.expect_entitlement("unpaid")
        subscriptions = []
        pool = 0
        for index, app in enumerate(APPS, start=1):
            subscriptions.append(buy(core, stripe, app))
            pool += OFFERS[app][1] * GB
            active = APPS[:index]
            core.expect_plans(active, active, pool, active, f"{app} added to the shared pool")
        verify_metering(core)
        verify_duplicate_checkout(site, core, stripe)
        for subscription in subscriptions:
            stripe.cancel(subscription)
        core.expect_plans([], [], 0, APPS, "standalones canceled with export access")
        status, request_id = core.billing(STORAGE)
        check(status["suspended"] and status["storage_limit_bytes"] == 0,
              "Canceled plans left the old storage cap active", request_id)

        bundle = buy(core, stripe, "bundle")
        core.expect_plans(["bundle"], APPS, 250 * GB, APPS, "bundle with one 250 GB pool")
        stripe.cancel(bundle)
        core.expect_plans([], [], 0, APPS, "bundle canceled with export access")
    print("Billing catalog smoke passed and the isolated site was deleted.", flush=True)


if __name__ == "__main__":
    main()
