"""Synthetic failed-renewal journey on an isolated workers.dev site (Stripe test mode).

Pays a synthetic Drive plan, then delivers signed `invoice.payment_failed` and `invoice.paid`
events for its real test invoice. D1 backdating moves the cycle through the grace, read-only
and lapsed windows. Prints request IDs only and deletes the site, webhook and customer.
"""

import argparse
from contextlib import ExitStack
import hmac
import json
from pathlib import Path
import re
import secrets
from tempfile import TemporaryDirectory
import time

from paid_smoke import API, ROOT, Core, Site, Stripe, check, http, revision, run_build

DAY = 86_400
JSON_HEADERS = {"Content-Type": "application/json"}
ENTITLEMENTS = "/billing/v1/entitlements"
SUITE = "/billing/v1/suite"


def deliver(core, kind, invoice, subscription, created):
    event = {
        "id": f"evt_{secrets.token_hex(12)}", "type": kind, "livemode": False, "created": created,
        "data": {"object": {"id": invoice, "livemode": False, "subscription": subscription,
                            "attempt_count": 1, "billing_reason": "subscription_cycle",
                            "created": created}},
    }
    body = json.dumps(event).encode()
    stamp = int(time.time())
    mac = hmac.digest(core.webhook_secret.encode(), f"{stamp}.".encode() + body, "sha256").hex()
    raw, request_id = http(f"Deliver {kind}", core.origin + "/billing/webhook", method="POST",
                           headers={**JSON_HEADERS, "Stripe-Signature": f"t={stamp},v1={mac}"}, body=body)
    check(raw == b"received", f"Webhook did not accept {kind}", request_id)
    return event, body, request_id


def replay(core, body):
    stamp = int(time.time())
    mac = hmac.digest(core.webhook_secret.encode(), f"{stamp}.".encode() + body, "sha256").hex()
    raw, request_id = http("Replay webhook", core.origin + "/billing/webhook", method="POST",
                           headers={**JSON_HEADERS, "Stripe-Signature": f"t={stamp},v1={mac}"}, body=body)
    check(raw == b"received", "Replay was rejected", request_id)


def rows(site, core, sql, params=()):
    return site.cf("POST", core.query, {"sql": sql, "params": list(params)})[0]["results"]


def expect(core, access, code, label):
    view, request_id = core.billing(ENTITLEMENTS)
    notice = view.get("dunning")
    check(view.get("access") == access and (notice or {}).get("code") == code, f"{label}: unexpected access", request_id)
    if notice:
        check(notice["request_id"] == request_id and notice["exports_kept"] is True
              and "in_" not in json.dumps(notice), f"{label}: notice lacks its request ID or leaks", request_id)
        page, page_id = core.billing(SUITE)
        check(page["entitlements"].get("dunning", {}).get("code") == code, f"{label}: suite view differs", page_id)
    print(f"{label}: access {access or 'unchanged'} ({request_id})", flush=True)
    return view


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", help="Fresh test-site key, such as pr123 or dunning")
    args = parser.parse_args()
    if not re.fullmatch(r"(?:pr[1-9][0-9]{0,9}|dunning[a-z0-9]{0,18})", args.lane):
        parser.error("Use a PR key or a lowercase slug beginning with dunning")
    sha = revision(ROOT)
    run_build(API, "worker-build", "--release", ".", "--locked")
    run_build(ROOT, "npm", "run", "build")
    with TemporaryDirectory(prefix="dunning-journey-") as temp, ExitStack() as cleanup:
        site = Site(Path(temp), args.lane, cleanup)
        stripe = Stripe(cleanup)
        core = Core(site, stripe, sha, launched_apps=["drive"], metering=True, suite=True, dunning=True)
        core.verify_bad_webhook()
        checkout, request_id = core.billing("/billing/checkout", method="POST", headers=JSON_HEADERS,
                                            body=json.dumps({"plan": "drive"}).encode())
        stripe.pay(checkout["url"], core.origin, core.email, request_id)
        subscription = stripe.receipt(core.cents, core.email)
        session, request_id = stripe.call("GET", f"/checkout/sessions/{stripe.session}")
        invoice = session["invoice"]
        core.expect_entitlement("paid")
        baseline = expect(core, None, None, "Paid account has no notice")
        now = int(time.time())

        first, body, _ = deliver(core, "invoice.payment_failed", invoice, subscription, now - DAY)
        view = expect(core, "full", "payment_failed_retrying", "Failed renewal keeps access during retries")
        check(view["apps"] == baseline["apps"] and view["export_apps"] == baseline["export_apps"],
              "Retrying changed apps or exports", "unavailable")
        replay(core, body)
        replay(core, body)
        receipts = rows(site, core, "SELECT COUNT(*) AS n FROM billing_dunning_events WHERE id = ?", [first["id"]])
        check(receipts[0]["n"] == 1, "Replayed event stored more than one receipt", "unavailable")
        stale, _, _ = deliver(core, "invoice.payment_failed", invoice, subscription, now - 3 * DAY)
        cycle = rows(site, core, "SELECT version, first_failed_at, last_event_id FROM billing_dunning")
        check(len(cycle) == 1 and cycle[0]["first_failed_at"] == now - DAY and cycle[0]["last_event_id"] == first["id"]
              and stale["id"] != first["id"], "A stale failure changed the cycle", "unavailable")
        expect(core, "full", "payment_failed_retrying", "Stale and replayed events changed nothing")
        deliver(core, "invoice.paid", "in_otherinvoice", subscription, now)
        expect(core, "full", "payment_failed_retrying", "Payment of another invoice does not recover")

        for days, access, code in ((8, "read_only", "payment_failed_read_only"), (22, "suspended", "payment_failed_lapsed")):
            rows(site, core, "UPDATE billing_dunning SET first_failed_at = ?, last_failed_at = ?, last_event_at = ?",
                 [now - days * DAY] * 3)
            view = expect(core, access, code, f"Failed {days} days ago")
            suite, request_id = core.billing(SUITE)
            check(suite["exports"] == [] or all(link["app"] == "drive" for link in suite["exports"]),
                  "Unexpected export links", request_id)
            check(view["export_apps"] == baseline["export_apps"], "Export rights changed", request_id)
            if access == "read_only":
                check(suite["storage"]["uploads_paused"] is True and view["active_plans"] == ["drive"],
                      "Read-only must pause writes and keep the plan", request_id)
            else:
                check(view["active_plans"] == [] and suite["launcher"] == [],
                      "Lapsed access must end paid apps", request_id)

        deliver(core, "invoice.paid", invoice, subscription, int(time.time()))
        recovered, request_id = core.billing(ENTITLEMENTS)
        check("dunning" not in recovered and "access" not in recovered and recovered["active_plans"] == ["drive"],
              "Payment did not restore access", request_id)
        print(f"Payment restored full access ({request_id})", flush=True)
        deliver(core, "invoice.payment_failed", invoice, subscription, int(time.time()) - 5)
        core.expect_entitlement("paid")
        print("A failure created before the payment stayed ignored", flush=True)
        stripe.cancel(subscription)
    print("Dunning journey passed and the isolated site was deleted.", flush=True)


if __name__ == "__main__":
    main()
