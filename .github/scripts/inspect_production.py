"""Read-only inventory of the production Cloudflare account and zone.

Every request is a GET. The report lists resource names, DNS record types and
hostnames only, never record contents beyond a short public prefix, and never
the token. It feeds the production activation design.
"""

import argparse
import os
import sys

from test_site_sweep import CF, http

LONG_RECORD_TYPES = {"TXT"}


def get(token, path, params=""):
    try:
        status, envelope = http("GET", f"{CF}/{path}{params}", token)
    except OSError as error:
        return 0, None, [{"code": type(error).__name__}], None
    result = envelope.get("result") if isinstance(envelope, dict) else None
    errors = envelope.get("errors") if isinstance(envelope, dict) else None
    info = envelope.get("result_info") if isinstance(envelope, dict) else None
    return status, result, errors, info


def say(line):
    print(line, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            print(line, file=out)


def probe(token, label, path, render, params=""):
    status, result, errors, info = get(token, path, params)
    total = (info or {}).get("total_count")
    say(f"## {label}: HTTP {status}" + (f" (total {total})" if total is not None else ""))
    if status != 200 or result is None:
        codes = [str(e.get("code")) for e in (errors or []) if isinstance(e, dict)]
        say(f"  unavailable (error codes: {','.join(codes) or 'none'})")
        return None
    rows = result if isinstance(result, list) else [result]
    if not rows:
        say("  (none)")
    for row in rows:
        say("  " + render(row))
    return result


def dns_row(row):
    kind = row.get("type", "?")
    content = str(row.get("content", ""))
    if kind in LONG_RECORD_TYPES:
        content = content[:32] + ("..." if len(content) > 32 else "")
    return f"{kind} {row.get('name')} proxied={row.get('proxied')} -> {content}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zone-name", required=True)
    args = parser.parse_args()
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
    if not token or not account:
        sys.exit("Configure the production Cloudflare token secret and CLOUDFLARE_ACCOUNT_ID variable.")
    probe(token, "Token (account-owned)", f"accounts/{account}/tokens/verify",
          lambda r: f"status={r.get('status')}")
    zones = probe(token, "Zone", "zones", lambda r: f"{r.get('name')} status={r.get('status')} "
                  f"account_match={(r.get('account') or {}).get('id') == account} plan={(r.get('plan') or {}).get('name')}",
                  f"?name={args.zone_name}")
    zone = next((z["id"] for z in zones or [] if z.get("name") == args.zone_name), None)
    if zone:
        probe(token, "DNS records", f"zones/{zone}/dns_records", dns_row, "?per_page=200")
        probe(token, "Zone Worker routes", f"zones/{zone}/workers/routes",
              lambda r: f"{r.get('pattern')} -> {r.get('script')}")
        probe(token, "Email Sending subdomains", f"zones/{zone}/email/sending/subdomains",
              lambda r: f"{r.get('name')} enabled={r.get('enabled')} dkim_selector={r.get('dkim_selector')}")
        probe(token, "Email Routing", f"zones/{zone}/email/routing",
              lambda r: f"enabled={r.get('enabled')} status={r.get('status')}")
    else:
        say("The zone was not found or is not readable with this token.")
    probe(token, "Workers", f"accounts/{account}/workers/scripts", lambda r: str(r.get("id")))
    probe(token, "Workers Custom Domains", f"accounts/{account}/workers/domains",
          lambda r: f"{r.get('hostname')} -> {r.get('service')} ({r.get('environment')})")
    probe(token, "workers.dev subdomain", f"accounts/{account}/workers/subdomain",
          lambda r: str(r.get("subdomain")))
    probe(token, "D1 databases", f"accounts/{account}/d1/database",
          lambda r: f"{r.get('name')} {r.get('uuid')}")
    probe(token, "Web Analytics sites", f"accounts/{account}/rum/site_info/list",
          lambda r: f"{r.get('host') or r.get('ruleset', {}).get('zone_name')} auto_install={r.get('auto_install')}",
          "?per_page=100")


if __name__ == "__main__":
    sys.exit(main())
