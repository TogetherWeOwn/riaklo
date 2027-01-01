"""Capture Core closure evidence outside D1, replay it under maintenance, and verify."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import URLError
from uuid import UUID

_SHARED_SCRIPTS = str(Path(__file__).resolve().parents[1] / ".github/scripts")
if _SHARED_SCRIPTS in sys.path:
    sys.path.remove(_SHARED_SCRIPTS)
sys.path.insert(0, _SHARED_SCRIPTS)

from http_client import open_url


# The last base64url character of a 32-byte value must have zero padding bits.
TOKEN = re.compile(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]\Z")
CLIENT = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
ACCOUNT = re.compile(r"[a-f0-9]{64}\Z")
IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
PAGE = 100
UNKNOWN_PURGE_TIME = 1
MERGED_DATE = "coalesce(account_closed_at, excluded.account_closed_at)"


class D1:
    def __init__(self, database):
        account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
        if not re.fullmatch(r"[a-f\d]{32}", account):
            raise ValueError("Invalid Cloudflare account ID")
        self.database = database
        self.url = f"https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{database}/query"
        self.token = os.environ["CLOUDFLARE_API_TOKEN"]

    def query(self, sql, *params):
        with open_url(
            self.url,
            user_agent="Riaklo-Erasure-Recovery/1.0",
            method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            data=json.dumps({"sql": sql, "params": params}).encode(),
            timeout=30,
        ) as response:
            envelope = json.load(response)
        if not envelope.get("success") or len(envelope["result"]) != 1 or not envelope["result"][0]["success"]:
            raise ValueError("D1 rejected a recovery statement")
        return envelope["result"][0]["results"]


def capture(db):
    rows = []
    after = ""
    while True:
        page = db.query("""
            WITH evidence AS (
              SELECT t.sub, 'erased' AS phase, NULL AS id, NULL AS deadline, NULL AS account_closed_at
                FROM account_tombstones t
                WHERE NOT EXISTS (SELECT 1 FROM account_closures c WHERE c.sub = t.sub)
              UNION ALL
              SELECT c.sub, 'closed', c.id, c.closed_at, c.account_closed_at FROM account_closures c
              UNION ALL
              SELECT w.sub, 'window', w.id, w.delete_after, w.account_closed_at FROM account_closure_windows w
                WHERE NOT EXISTS (SELECT 1 FROM account_closures c WHERE c.sub = w.sub)
                  AND NOT EXISTS (SELECT 1 FROM account_tombstones t WHERE t.sub = w.sub)
            )
            SELECT sub, phase, id, deadline, account_closed_at, (
              SELECT json_group_array(client_id) FROM account_closure_deliveries d
                JOIN account_closures c ON c.id = d.closure_id WHERE c.sub = evidence.sub
            ) AS purge_clients, (
              SELECT json_group_array(client_id) FROM account_closure_window_deliveries d
                JOIN account_closure_windows w ON w.id = d.closure_id WHERE w.sub = evidence.sub
            ) AS window_clients
            FROM evidence WHERE sub > ? ORDER BY sub LIMIT ?
        """, after, PAGE)
        for row in page:
            row["purge_clients"] = json.loads(row["purge_clients"])
            row["window_clients"] = json.loads(row["window_clients"])
        rows.extend(page)
        if len(page) < PAGE:
            return {"version": 1, "source_database": db.database, "captured_at": int(time.time()), "closures": rows}
        after = page[-1]["sub"]


def timestamp(value):
    return type(value) is int and value > 0


def validate(manifest, source):
    if manifest["version"] != 1 or manifest["source_database"] != source or manifest["captured_at"] <= 0:
        raise ValueError("Recovery evidence does not match the source database")
    seen = set()
    for row in manifest["closures"]:
        sub, phase, date = row["sub"], row["phase"], row.get("account_closed_at")
        if not TOKEN.fullmatch(sub) or sub in seen:
            raise ValueError("Invalid or duplicate subject in recovery evidence")
        seen.add(sub)
        if phase == "erased":
            if row["id"] is not None or row["deadline"] is not None or date is not None:
                raise ValueError("Invalid erased subject metadata")
        elif (phase not in {"window", "closed"} or not TOKEN.fullmatch(row["id"])
              or not timestamp(row["deadline"])
              or date is not None and not (timestamp(date) and date <= row["deadline"])):
            raise ValueError("Invalid closure metadata")
        for clients in (row["purge_clients"], row["window_clients"]):
            if not isinstance(clients, list) or not all(CLIENT.fullmatch(client) for client in clients):
                raise ValueError("Invalid consumer in recovery evidence")


def purge_id(sub):
    digest = hashlib.sha256(f"restore-account-closure:{sub}".encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def account_id(issuer, sub):
    issuer = issuer.encode()
    return hashlib.sha256(b"billing-oidc-v1\0" + len(issuer).to_bytes(8, "big") + issuer + sub.encode()).hexdigest()


def needs_purge(row, now):
    return row["phase"] != "window" or row["deadline"] <= now


def replay(db, closures, clients, core_restored, now):
    for row in closures:
        date = row.get("account_closed_at")
        if date is None:
            continue
        stored = db.query("""SELECT account_closed_at FROM account_closures WHERE sub = ?
                             UNION ALL SELECT account_closed_at FROM account_closure_windows WHERE sub = ?""",
                          row["sub"], row["sub"])
        if any(record["account_closed_at"] not in (None, date) for record in stored):
            raise ValueError("Reconcile contradictory closure dates before replay")
    if core_restored:
        db.query("DELETE FROM auth_sessions")
        db.query("DELETE FROM signin_flows")
    for row in closures:
        sub = row["sub"]
        if not needs_purge(row, now):
            db.query(f"""INSERT INTO account_closure_windows (id, sub, delete_after, account_closed_at)
                         VALUES (?, ?, ?, ?) ON CONFLICT(sub) DO UPDATE SET
                           delete_after = min(delete_after, excluded.delete_after),
                           account_closed_at = {MERGED_DATE}""",
                     row["id"], sub, row["deadline"], row.get("account_closed_at"))
            for client in clients | set(row["window_clients"]):
                db.query("""INSERT INTO account_closure_window_deliveries (closure_id, client_id)
                            SELECT id, ? FROM account_closure_windows WHERE sub = ?
                            ON CONFLICT(closure_id, client_id) DO UPDATE SET announced = 0""", client, sub)
            continue

        deliveries = clients | set(row["purge_clients"]) | set(row["window_clients"])
        if deliveries:
            if row["phase"] == "erased" or row["id"] == purge_id(sub):
                date = row.get("account_closed_at")
                db.query("""INSERT INTO account_closures (id, sub, closed_at, account_closed_at)
                            SELECT coalesce(w.id, ?), erased.sub, coalesce(w.delete_after, ?),
                                   coalesce(w.account_closed_at, ?)
                            FROM (SELECT ? AS sub) erased LEFT JOIN account_closure_windows w ON w.sub = erased.sub
                            WHERE true ON CONFLICT(sub) DO UPDATE SET
                              account_closed_at = coalesce(account_closed_at, excluded.account_closed_at),
                              closed_at = CASE WHEN closed_at = 1 THEN coalesce(excluded.account_closed_at, 1) ELSE closed_at END""",
                         purge_id(sub), date or UNKNOWN_PURGE_TIME, date, sub)
            else:
                db.query(f"""INSERT INTO account_closures (id, sub, closed_at, account_closed_at)
                             VALUES (?, ?, ?, ?) ON CONFLICT(sub) DO UPDATE SET
                               closed_at = max(min(closed_at, excluded.closed_at), coalesce({MERGED_DATE}, 1)),
                               account_closed_at = {MERGED_DATE}""",
                         row["id"], sub, row["deadline"], row.get("account_closed_at"))
            for client in deliveries:
                db.query("""INSERT INTO account_closure_deliveries (closure_id, client_id)
                            SELECT id, ? FROM account_closures WHERE sub = ?
                            ON CONFLICT(closure_id, client_id) DO NOTHING""", client, sub)
        db.query("DELETE FROM accounts WHERE sub = ?", sub)
        db.query("INSERT INTO account_tombstones (sub) VALUES (?) ON CONFLICT(sub) DO NOTHING", sub)


def check(db, closures, now, core_restored=False):
    failures = 0
    pending = 0
    if core_restored:
        credentials, = db.query("""
          SELECT EXISTS (SELECT 1 FROM auth_sessions) AS sessions,
                 EXISTS (SELECT 1 FROM signin_flows) AS signins
        """)
        failures = credentials["sessions"] + credentials["signins"]
    for row in closures:
        sub = row["sub"]
        if needs_purge(row, now):
            result, = db.query("""
              SELECT EXISTS (SELECT 1 FROM accounts WHERE sub = ?)
                OR NOT EXISTS (SELECT 1 FROM account_tombstones WHERE sub = ?) AS failed,
                (SELECT count(*) FROM account_closure_deliveries JOIN account_closures c
                  ON c.id = closure_id WHERE c.sub = ?) AS pending
            """, sub, sub, sub)
        else:
            result, = db.query("""
              SELECT NOT EXISTS (SELECT 1 FROM account_closure_windows WHERE sub = ? AND delete_after <= ?)
                AS failed,
                (SELECT count(*) FROM account_closure_window_deliveries JOIN account_closure_windows w
                  ON w.id = closure_id WHERE w.sub = ? AND announced = 0) AS pending
            """, sub, row["deadline"], sub)
        failures += result["failed"]
        pending += result["pending"]
    print(f"Checked {len(closures)} closure records, {failures} Core failures, {pending} unacknowledged deliveries.")
    return not failures and not pending


def capture_dates(app, closures, issuer, now):
    closed = {account_id(issuer, row["sub"]): row.get("account_closed_at") for row in closures}
    dates = []
    after = ""
    while True:
        page = app.query("""
            SELECT account_id, min(account_closed_at) AS account_closed_at, max(account_closed_at) AS latest
            FROM drive_repeat_infringements WHERE account_id > ?
            GROUP BY account_id ORDER BY account_id LIMIT ?
        """, after, PAGE)
        for row in page:
            if row["account_closed_at"] != row.pop("latest"):
                raise ValueError("An account has two closure dates")
            if row["account_id"] in closed:
                if row["account_closed_at"] is not None or closed[row["account_id"]] is None:
                    dates.append(row)
            elif row["account_closed_at"] is not None:
                raise ValueError("The issuer or Core manifest does not match the app's closed accounts")
        if len(page) < PAGE:
            return {"source_database": app.database, "captured_at": now, "dates": dates}
        after = page[-1]["account_id"]


def reconcile_dates(db, evidence, issuer, now):
    dates = {}
    for row in evidence["dates"]:
        account, date = row["account_id"], row["account_closed_at"]
        if not ACCOUNT.fullmatch(account) or account in dates or not timestamp(date) or date > now:
            raise ValueError("Invalid, missing or duplicate closure date")
        dates[account] = date
    found = []
    remaining = 0
    after = ""
    while True:
        page = db.query("""SELECT sub, closed_at, account_closed_at FROM account_closures
                           WHERE sub > ? ORDER BY sub LIMIT ?""", after, PAGE)
        for row in page:
            date = dates.get(account_id(issuer, row["sub"]))
            if date is None:
                remaining += row["account_closed_at"] is None
            elif row["account_closed_at"] is not None and row["account_closed_at"] != date:
                raise ValueError("Evidence contradicts a stored closure date")
            elif row["closed_at"] != UNKNOWN_PURGE_TIME and date > row["closed_at"]:
                raise ValueError("Evidence is later than the stored purge time")
            elif row["account_closed_at"] is None:
                found.append((row["sub"], date))
        if len(page) < PAGE:
            break
        after = page[-1]["sub"]
    for sub, date in found:
        db.query("""UPDATE account_closures SET account_closed_at = ?, closed_at = max(closed_at, ?)
                    WHERE sub = ? AND account_closed_at IS NULL""", date, date, sub)
    print(f"Dated {len(found)} pending closures, {remaining} still have no date.")


def check_deleted_rows(db, receipts):
    if receipts["target_database"] != db.database:
        raise ValueError("Deletion receipts do not match the restored database")
    rows = receipts["deletions"]
    if not isinstance(rows, list):
        raise ValueError("Provide a list of deletion receipts")
    resurrected = 0
    for row in rows:
        table, key = row["table"], row["key"]
        if (not IDENTIFIER.fullmatch(table) or not key or len(key) > 10
                or not all(IDENTIFIER.fullmatch(name) and type(value) in (str, int)
                           for name, value in key.items())):
            raise ValueError("Invalid deletion receipt")
        predicate = " AND ".join(f'record."{name}" = ?' for name in key)
        result, = db.query(f'SELECT EXISTS (SELECT 1 FROM "{table}" AS record WHERE {predicate}) AS present',
                           *key.values())
        resurrected += result["present"]
    print(f"Checked {len(rows)} deletion receipts, {resurrected} restored rows still present.")
    return not resurrected


def write_private(path, value):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["capture", "capture-dates", "replay", "reconcile-dates", "verify", "verify-closures", "verify-deleted"])
    parser.add_argument("--source-db", type=lambda s: str(UUID(s)))
    parser.add_argument("--target-db", type=lambda s: str(UUID(s)))
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--core-manifest", type=Path)
    parser.add_argument("--issuer")
    parser.add_argument("--replay-receipt", type=Path)
    parser.add_argument("--consumer", action="append", default=[])
    parser.add_argument("--core-restored", action="store_true")
    args = parser.parse_args(argv)
    if not all(CLIENT.fullmatch(client) for client in args.consumer):
        parser.error("Provide configured Core closure consumer IDs")
    if args.command == "verify-deleted":
        if not args.target_db:
            parser.error("--target-db is required for deletion receipts")
        return check_deleted_rows(D1(args.target_db), json.loads(args.manifest.read_text()))
    if args.command in ("capture-dates", "reconcile-dates") and not re.fullmatch(r"https://[^/]+", args.issuer or ""):
        parser.error("--issuer is required for closure dates and must be the original issuer origin")
    if args.command == "reconcile-dates":
        if not args.target_db:
            parser.error("--target-db is required to reconcile closure dates")
        reconcile_dates(D1(args.target_db), json.loads(args.manifest.read_text()), args.issuer, int(time.time()))
        return True
    if not args.source_db:
        parser.error("--source-db is required for closure evidence")
    if args.command == "capture-dates":
        if not args.core_manifest:
            parser.error("--core-manifest is required to find missing closure dates")
        core = json.loads(args.core_manifest.read_text())
        validate(core, core["source_database"])
        snapshot = capture_dates(D1(args.source_db), core["closures"], args.issuer, int(time.time()))
        write_private(args.manifest, snapshot)
        missing = sum(row["account_closed_at"] is None for row in snapshot["dates"])
        print(f"Captured {len(snapshot['dates']) - missing} closure dates, {missing} missing.")
        return not missing
    if args.command == "capture":
        snapshot = capture(D1(args.source_db))
        validate(snapshot, args.source_db)
        write_private(args.manifest, snapshot)
        print(f"Captured {len(snapshot['closures'])} closure records.")
        return True
    if not args.replay_receipt:
        parser.error("--replay-receipt is required for replay and verification")
    evidence = args.manifest.read_bytes()
    manifest = json.loads(evidence)
    validate(manifest, args.source_db)
    db = D1(args.target_db or args.source_db)
    now = int(time.time())
    clients = set(args.consumer)
    receipt = {"evidence_sha256": hashlib.sha256(evidence).hexdigest(),
               "target_database": db.database, "consumers": sorted(clients), "core_restored": args.core_restored}
    if args.command == "replay":
        if args.replay_receipt.exists():
            raise ValueError("Provide a new receipt path for each replay")
        replay(db, manifest["closures"], clients, args.core_restored, now)
        write_private(args.replay_receipt, receipt)
        print(f"Replayed {len(manifest['closures'])} closure records.")
        return True
    if json.loads(args.replay_receipt.read_text()) != receipt:
        raise ValueError("Replay receipt does not match the evidence, database and selected consumers")
    return check(db, manifest["closures"], now, args.core_restored and args.command == "verify")


def run(argv=None):
    try:
        return 0 if main(argv) else 1
    except (AttributeError, KeyError, OSError, TypeError, ValueError, URLError) as error:
        return f"Recovery operation failed ({type(error).__name__}). Keep the affected services closed."


if __name__ == "__main__":
    sys.exit(run())
