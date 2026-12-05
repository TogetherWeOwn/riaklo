import argparse
import unittest

import footprint


def row(query, read, written, runs):
    return {"query": query, "totalRowsRead": read, "totalRowsWritten": written, "numberOfTimesRun": runs}


class FootprintTests(unittest.TestCase):
    def test_classifies_each_journey_step(self):
        cases = {
            "CREATE TABLE accounts (sub TEXT)": "setup",
            "INSERT INTO accounts VALUES ('a', 'b', 1)": "setup",
            "SELECT s.sub FROM access_tokens t JOIN auth_sessions s ON t.session_hash = s.token_hash": "account_session",
            "SELECT delete_after FROM account_closure_windows WHERE sub = ?1\n UNION ALL SELECT closed_at": "account_session",
            "UPDATE refresh_tokens SET rotated_to = ? WHERE token_hash = ?": "token_refresh",
            "INSERT INTO authorization_codes SELECT ?, token_hash": "token_code",
            "INSERT INTO access_tokens SELECT ?, token_hash, ? FROM auth_sessions": "token_code",
            "SELECT d.id, d.device FROM session_details d": "sessions_list",
            "INSERT INTO session_details (session_hash, id, last_seen_at) SELECT token_hash": "session_touch",
            "SELECT 1": "other",
        }
        for query, expected in cases.items():
            self.assertEqual(footprint.classify(query), expected, query)

    def test_attributes_rows_to_steps_and_projects_a_member_month(self):
        args = argparse.Namespace(members=10, app_requests=4, refreshes=2)
        rows = [
            row("SELECT s.sub FROM access_tokens t JOIN auth_sessions s", 1200, 0, 120),
            row("INSERT INTO access_tokens SELECT ?, token_hash", 30, 120, 10),
            row("UPDATE refresh_tokens SET rotated_to = ?", 40, 60, 20),
        ]
        operations, units = footprint.summarize(rows, args)
        self.assertEqual(units["app_requests"], 10 * 4 * 3)
        self.assertEqual(operations["account_session"]["rows_read_per_step"], 10)
        self.assertEqual(operations["token_code"]["rows_written_per_step"], 12)
        self.assertEqual(operations["token_refresh"]["rows_written_per_step"], 3)
        month = footprint.projection(operations)
        expected_read = 10 * footprint.MODEL["app_requests"] + 3 * footprint.MODEL["sign_ins"] + 2 * footprint.MODEL["refreshes"]
        self.assertAlmostEqual(month["rows_read"], expected_read)
        self.assertGreater(month["usd"], 0)

    def test_seed_stays_inside_the_cloud_d1_cap(self):
        cookies, sql = footprint.seed_sql(40)
        self.assertEqual(len(cookies), 40)
        self.assertEqual(sql.count("INSERT INTO"), 120)


if __name__ == "__main__":
    unittest.main()
