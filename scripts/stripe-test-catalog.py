#!/usr/bin/env python3
"""Verify or provision the Milestone 3 catalog in the Stripe sandbox."""

import argparse
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
from urllib.parse import urlencode

CATALOG = Path(__file__).resolve().parents[1] / "crates/core/tests/fixtures/billing-test-mode.json"
PREFIX = "suite_catalog_v2_"
STRIPE_VERSION = "2025-02-24.acacia"
MICROUSD_PER_CENT = 10_000


def stripe(secret, path, form=None):
    headers = {"Authorization": f"Bearer {secret}", "Stripe-Version": STRIPE_VERSION}
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Idempotency-Key"] = form["lookup_key"]
    connection = HTTPSConnection("api.stripe.com", timeout=20)
    try:
        connection.request(
            "GET" if form is None else "POST",
            f"/v1/{path}",
            None if form is None else urlencode(form),
            headers,
        )
        response = connection.getresponse()
        if response.status != 200:
            raise SystemExit(f"Stripe sandbox request failed (HTTP {response.status}).")
        return json.load(response)
    finally:
        connection.close()


def catalog_prices(catalog, app_name):
    for key, label, offer in [
        ("bundle", "Suite bundle", catalog["bundle"]["offer"]),
        ("drive", "Drive", catalog["standalone"]["drive"]),
        ("docs", "Docs", catalog["standalone"]["docs"]),
        ("sheets", "Sheets", catalog["standalone"]["sheets"]),
        ("drive_evaluation", "Drive invite evaluation", catalog["drive_evaluation"]),
    ]:
        metadata = {"included_storage_gb": str(offer["storage_gb"])}
        if key == "bundle":
            metadata["bundle_apps"] = ",".join(catalog["bundle"]["apps"])
        yield key, f"{app_name} {label}", offer["monthly_cents"], True, metadata
    cents, remainder = divmod(catalog["payg_microusd_per_gb_month"], MICROUSD_PER_CENT)
    if remainder:
        raise SystemExit("The sandbox settlement price must be an exact number of cents.")
    yield "extra_storage", f"{app_name} Extra shared storage", cents, False, {
        "unit": "gb_month", "settlement": "arrears",
    }


def find_price(secret, lookup_key):
    query = urlencode({"lookup_keys[]": lookup_key, "expand[]": "data.product"})
    result = stripe(secret, f"prices?{query}")
    if result["has_more"] or len(result["data"]) > 1:
        raise SystemExit(f"Ambiguous Stripe sandbox price for {lookup_key}.")
    return next(iter(result["data"]), None)


def sync_price(secret, offer, apply):
    key, name, cents, monthly, metadata = offer
    lookup_key = PREFIX + key
    price = find_price(secret, lookup_key)
    if price is None and apply:
        form = {
            "lookup_key": lookup_key, "currency": "usd", "unit_amount": cents,
            "product_data[name]": name,
            **{f"product_data[metadata][{key}]": value for key, value in metadata.items()},
        }
        if monthly:
            form["recurring[interval]"] = "month"
        stripe(secret, "prices", form)
        price = find_price(secret, lookup_key)
    if price is None:
        raise SystemExit(f"Missing Stripe sandbox price for {lookup_key}.")
    product = price["product"]
    recurring = price["recurring"]
    cadence_matches = (
        recurring is not None and recurring["interval"] == "month"
        and recurring["interval_count"] == 1 and recurring["usage_type"] == "licensed"
    ) if monthly else recurring is None
    if not (
        price["livemode"] is False and product["livemode"] is False
        and price["active"] and product["active"] and price["lookup_key"] == lookup_key
        and price["currency"] == "usd" and price["unit_amount"] == cents and cadence_matches
        and product["name"] == name and product["metadata"] == metadata
    ):
        raise SystemExit(f"Stripe sandbox product or price differs from the catalog for {lookup_key}.")
    print(f"{lookup_key} {product['id']} {price['id']} {cents} USD cents")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Create missing sandbox prices.")
    args = parser.parse_args()
    secret = os.environ.get("STRIPE_TEST_SECRET_KEY", "")
    app_name = os.environ.get("APP_NAME", "").strip()
    if not re.fullmatch(r"(sk|rk)_test_[A-Za-z0-9]+", secret) or not app_name:
        parser.error("Set APP_NAME and provide a sandbox STRIPE_TEST_SECRET_KEY.")
    for offer in list(catalog_prices(json.loads(CATALOG.read_text()), app_name)):
        sync_price(secret, offer, args.apply)


if __name__ == "__main__":
    main()
