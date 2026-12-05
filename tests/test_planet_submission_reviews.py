"""Submission outcomes survive offline reviews and are visible/dismissible only by their owner.

Run in the application container. All writes use a temporary SQLite database.
"""
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, ".")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import db, planetary


class SubmissionReviewsTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.set_up_database()
        self.ensure_tables = planetary.ensure_tables.__wrapped__
        self.ensure_tables()
        with db.get_connection() as con:
            con.execute("CREATE TABLE system_geo (system TEXT, constellation TEXT)")
            con.commit()
        self.stack.enter_context(patch.object(planetary, "ensure_tables"))
        self.gate = self.stack.enter_context(
            patch.object(planetary, "feature_enabled_for", return_value=True))
        self.app = FastAPI()
        self.app.include_router(planetary.router)
        self.app.dependency_overrides[planetary.require_context] = lambda: 111
        self.client = self.stack.enter_context(TestClient(self.app))

    def set_up_database(self):
        folder = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(db, "_IS_POSTGRES", False))
        self.stack.enter_context(patch.object(db, "_SQLITE_PATH", Path(folder) / "test.db"))
        # Production's Postgres context manager releases its connection. SQLite's
        # commits but leaves it open, so close those test connections on context exit.
        class ClosingConnection(db._TimedSQLiteConnection):
            def __exit__(self, *args):
                try:
                    return super().__exit__(*args)
                finally:
                    self.close()
        self.stack.enter_context(patch.object(db, "_TimedSQLiteConnection", ClosingConnection))

    def seed(self, status="pending", owner=111):
        with db.get_connection() as con:
            return con.execute(
                "INSERT INTO pp_planet_submissions "
                "(context_id, raw_text, planet_count, status, reviewed_at) "
                "VALUES (?, 'private paste', 3, ?, ?) RETURNING id",
                (owner, status, None if status == "pending" else "2026-10-20 12:00:00"),
            ).fetchone()["id"]

    def reviews(self):
        response = self.client.get("/api/planet-submissions/reviews")
        self.assertEqual(response.status_code, 200)
        return response.json()["reviews"]

    def ack(self, sub_id):
        return self.client.post(f"/api/planet-submissions/{sub_id}/acknowledge")

    def test_review_outcomes_remain_until_owner_acknowledges(self):
        self.app.dependency_overrides[planetary.require_admin] = lambda: 999
        row = {"system": "Test", "planet_num": 1, "planet_type": "Barren", "constellation": ""}
        for outcome in ("approved", "rejected"):
            with self.subTest(outcome=outcome):
                sub_id = self.seed()
                self.assertEqual(self.reviews(), [])
                action = "approve" if outcome == "approved" else "reject"
                with patch.object(planetary, "_parse_planet_rows", return_value=([row], 0, [])), \
                        patch.object(planetary, "_invalidate_planetdb_cache"):
                    response = self.client.post(f"/api/planet-submissions/{sub_id}/{action}")
                self.assertEqual(response.status_code, 200, response.text)
                first = self.reviews()
                self.assertEqual(len(first), 1)
                self.assertEqual(first[0]["id"], sub_id)
                self.assertEqual(first[0]["status"], outcome)
                self.assertIsNotNone(first[0]["reviewed_at"])
                self.assertEqual(self.reviews(), first, "reading is not acknowledgment")
                self.assertEqual(self.ack(sub_id).status_code, 200)
                self.assertEqual(self.reviews(), [])
                self.assertEqual(self.ack(sub_id).status_code, 200, "dismissal is idempotent")
                with db.get_connection() as con:
                    stored = con.execute("SELECT status, review_seen_at FROM pp_planet_submissions "
                                         "WHERE id=?", (sub_id,)).fetchone()
                self.assertEqual(stored["status"], outcome)
                self.assertIsNotNone(stored["review_seen_at"])

    def test_only_owner_sees_or_acknowledges_reviews(self):
        own = self.seed("approved")
        other = self.seed("rejected", owner=222)
        pending = self.seed()
        reviews = self.reviews()
        self.assertEqual([r["id"] for r in reviews], [own])
        self.assertNotIn("raw_text", reviews[0])
        self.assertNotIn("context_id", reviews[0])
        for sub_id in (other, pending, 999999):
            self.assertEqual(self.ack(sub_id).status_code, 404)
        with db.get_connection() as con:
            self.assertIsNone(con.execute("SELECT review_seen_at FROM pp_planet_submissions "
                                          "WHERE id=?", (other,)).fetchone()["review_seen_at"])

    def test_requires_login_and_admin_review_remains_protected(self):
        sub_id = self.seed("approved")
        self.app.dependency_overrides.clear()
        self.assertEqual(self.client.get("/api/planet-submissions/reviews").status_code, 401)
        self.assertEqual(self.ack(sub_id).status_code, 401)
        self.assertEqual(self.client.get("/api/planet-submissions").status_code, 403)
        self.assertEqual(self.client.post(f"/api/planet-submissions/{sub_id}/approve").status_code, 403)

    def test_zero_filled_paste_survives_submission_preview_and_approval(self):
        names = sorted({name for resources in planetary.PLANET_P0_MAP.values() for name in resources})
        values = ["42" if name in planetary.PLANET_P0_MAP["Storm"] else "0" for name in names]
        text = "\t".join(["System", "Planet", *names]) + "\n" + "\t".join(["Test", "1", *values])
        with db.get_connection() as con:
            con.execute("INSERT INTO system_geo VALUES ('Test', 'Fixture')")
            con.execute("INSERT INTO pp_planets (system, planet_num, planet_type, constellation) "
                        "VALUES ('Test', 1, 'Storm', 'Fixture')")
            con.commit()
        with patch.object(planetary, "is_admin", return_value=False), \
                patch.object(planetary, "_submitter_name", return_value="Fixture"), \
                patch.object(planetary, "notify_admin_discord"):
            response = self.client.post("/api/planets/import", json={"text": text})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"queued": True, "submitted": 1, "imported": 0,
                                           "unchanged": 0, "skipped": 0, "errors": []})
        with db.get_connection() as con:
            self.assertEqual(con.execute("SELECT suspended_plasma FROM pp_planets").fetchone()[0], 0)
        self.app.dependency_overrides[planetary.require_admin] = lambda: 999
        response = self.client.get("/api/planet-submissions")
        self.assertEqual(response.status_code, 200, response.text)
        submission = response.json()["submissions"][0]
        self.assertEqual(submission["planets"][0]["planet_type"], "Storm")
        with patch.object(planetary, "_invalidate_planetdb_cache"):
            response = self.client.post(f"/api/planet-submissions/{submission['id']}/approve")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"approved": True, "imported": 1, "skipped": 0, "errors": []})
        with db.get_connection() as con:
            row = con.execute("SELECT * FROM pp_planets").fetchone()
            self.assertEqual(row["planet_type"], "Storm")
            self.assertEqual(row["suspended_plasma"], 42)
            self.assertEqual(row["reactive_gas"], 0)

    def contribute(self, text):
        with patch.object(planetary, "is_admin", return_value=False), \
                patch.object(planetary, "_submitter_name", return_value="Fixture"), \
                patch.object(planetary, "notify_admin_discord") as notify, \
                patch.object(planetary, "_invalidate_planetdb_cache") as invalidate:
            response = self.client.post("/api/planets/import", json={"text": text})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json(), notify, invalidate

    def test_new_planets_are_added_immediately_and_duplicates_are_silent(self):
        text = "System,Planet,Type,Density 1,Density 2,Density 3,Density 4,Density 5\nTest,1,Barren,10,20,30,40,50"
        data, notify, invalidate = self.contribute(text)
        self.assertEqual(data, {"queued": False, "submitted": 0, "imported": 1,
                                "unchanged": 0, "skipped": 0, "errors": []})
        notify.assert_called_once_with("New planets added",
                                       "1 new planet(s) added by Fixture. No approval needed.")
        invalidate.assert_called_once()
        data, notify, invalidate = self.contribute(text)
        self.assertEqual((data["imported"], data["unchanged"], data["submitted"]), (0, 1, 0))
        notify.assert_not_called()
        invalidate.assert_not_called()
        with db.get_connection() as con:
            rows = con.execute("SELECT planet_type, aqueous_liquids, noble_metals FROM pp_planets").fetchall()
            self.assertEqual([dict(row) for row in rows],
                             [{"planet_type": "Barren", "aqueous_liquids": 10, "noble_metals": 50}])
            self.assertEqual(con.execute("SELECT COUNT(*) FROM pp_planet_submissions").fetchone()[0], 0)

    def test_new_planet_notification_counts_only_inserted_rows(self):
        self.contribute("Test,1,Barren,,10,20,30,40,50")
        data, notify, _ = self.contribute(
            "Test,1,Barren,,10,20,30,40,50\nTest,2,Barren,,10,20,30,40,50\n"
            "Test,2,Barren,,10,20,30,40,50\nTest,3,Barren,,10,20,30,40,50")
        self.assertEqual((data["imported"], data["unchanged"], data["submitted"]), (2, 2, 0))
        self.assertFalse(data["queued"])
        notify.assert_called_once_with("New planets added",
                                       "2 new planet(s) added by Fixture. No approval needed.")

    def test_contributed_planets_remain_available_as_factory_systems(self):
        from app.planner_algo import _factory_candidates
        from app.planner_models import PlanRequest

        self.contribute("Test,1,Barren,Fixture,10,20,30,40,50\n"
                        "Test,2,Temperate,Fixture,10,20,30,40,50\n"
                        "Other,1,Barren,Fixture,10,20,30,40,50\n"
                        "Other,2,Gas,Fixture,10,20,30,40,50")
        for chosen in ([], ["Test"]):
            with self.subTest(chosen=chosen), db.get_connection() as con:
                req = PlanRequest(type_id=2872, constellations=["Fixture"], chosen_systems=chosen)
                pool, options, capacities = _factory_candidates(con, req, only_bt=True)
                self.assertEqual(capacities, {"Test": 2, "Other": 1})
                self.assertEqual(options, [{"system": "Test", "constellation": "Fixture", "count": 2},
                                           {"system": "Other", "constellation": "Fixture", "count": 1}])
                self.assertEqual(len(pool), 2 if chosen else 3)
                self.assertTrue(all(p["planet_type"] in {"Barren", "Temperate"} for p in pool))

    def test_mixed_paste_adds_new_queues_only_differences_and_approval_never_replays_new_rows(self):
        self.contribute("Test,1,Barren,,10,20,30,40,50")
        data, notify, invalidate = self.contribute(
            "Test,1,Barren,,55,20,30,40,50\nTest,2,Barren,,10,20,30,40,50\nTest,1,Barren,,10,20,30,40,50")
        self.assertEqual((data["imported"], data["submitted"], data["unchanged"]), (1, 1, 1))
        self.assertTrue(data["queued"])
        invalidate.assert_called_once()
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0], "Planet value changes need review")
        self.assertIn("1 existing planet(s) submitted by Fixture", notify.call_args.args[1])
        self.assertIn("1 new planet(s) added immediately", notify.call_args.args[1])
        self.assertIn("Aqueous Liquid: 10 → 55", notify.call_args.args[1])
        with db.get_connection() as con:
            self.assertEqual(con.execute("SELECT aqueous_liquids FROM pp_planets WHERE planet_num=1").fetchone()[0], 10)
            pending = con.execute("SELECT * FROM pp_planet_submissions").fetchone()
            self.assertEqual(pending["planet_count"], 1)
            parsed, skipped, errors = planetary._parse_planet_rows(pending["raw_text"], con)
            self.assertEqual((skipped, errors), (0, []))
            self.assertEqual([r["planet_num"] for r in parsed], [1])
            con.execute("UPDATE pp_planets SET aqueous_liquids=99 WHERE planet_num=2")
            con.commit()
        self.app.dependency_overrides[planetary.require_admin] = lambda: 999
        preview = self.client.get("/api/planet-submissions").json()["submissions"][0]["planets"][0]
        self.assertEqual(preview["changes"], [{"field": "aqueous_liquids", "label": "Aqueous Liquid", "old": 10, "new": 55}])
        with patch.object(planetary, "_invalidate_planetdb_cache"):
            response = self.client.post(f"/api/planet-submissions/{pending['id']}/approve")
        self.assertEqual(response.status_code, 200, response.text)
        with db.get_connection() as con:
            values = [r[0] for r in con.execute("SELECT aqueous_liquids FROM pp_planets ORDER BY planet_num")]
        self.assertEqual(values, [55, 99])

    def test_sparse_paste_keeps_known_values_without_triggering_review(self):
        self.contribute("Test,1,Barren,Fixture,10,20,30,40,50")
        data, notify, _ = self.contribute("Test,1,Barren,,0,20,0,40,0")
        self.assertFalse(data["queued"])
        self.assertEqual(data["unchanged"], 1)
        notify.assert_not_called()
        with db.get_connection() as con:
            row = con.execute("SELECT * FROM pp_planets").fetchone()
        self.assertEqual((row["aqueous_liquids"], row["constellation"]), (10, "Fixture"))

    def test_duplicate_rows_in_one_paste_cannot_overwrite_auto_added_values(self):
        data, notify, _ = self.contribute("Test,1,Barren,,10,20,30,40,50\nTest,1,Barren,,80,20,30,40,50")
        self.assertEqual((data["imported"], data["submitted"]), (1, 1))
        notify.assert_called_once()
        with db.get_connection() as con:
            self.assertEqual(con.execute("SELECT aqueous_liquids FROM pp_planets").fetchone()[0], 10)

    def test_disabled_feature_preserves_unread_results(self):
        sub_id = self.seed("approved")
        self.gate.return_value = False
        self.assertEqual(self.reviews(), [])
        self.assertEqual(self.ack(sub_id).status_code, 404)
        self.gate.return_value = True
        self.assertEqual([r["id"] for r in self.reviews()], [sub_id])

    def test_repeated_dismissal_preserves_first_acknowledgment(self):
        sub_id = self.seed("approved")
        self.assertEqual(self.ack(sub_id).status_code, 200)
        first_seen = "2026-10-20T12:34:56"
        with db.get_connection() as con:
            con.execute("UPDATE pp_planet_submissions SET review_seen_at=? WHERE id=?", (first_seen, sub_id))
        self.assertEqual(self.ack(sub_id).status_code, 200)
        with db.get_connection() as con:
            stored = con.execute("SELECT review_seen_at FROM pp_planet_submissions WHERE id=?", (sub_id,)).fetchone()
        self.assertEqual(stored["review_seen_at"], first_seen)
        self.assertEqual(self.reviews(), [])

    def test_bounded_results_do_not_lose_older_reviews(self):
        ids = [self.seed("approved") for _ in range(21)]
        self.assertEqual([r["id"] for r in self.reviews()], list(reversed(ids[1:])))
        self.ack(ids[-1])
        self.assertIn(ids[0], [r["id"] for r in self.reviews()])

    def test_migration_preserves_existing_reviews_and_dismissals(self):
        sub_id = self.seed("rejected")
        with db.get_connection() as con:
            con.execute("DROP INDEX idx_pp_planet_submission_reviews")
            con.execute("ALTER TABLE pp_planet_submissions DROP COLUMN review_seen_at")
        self.ensure_tables()
        self.assertEqual([r["id"] for r in self.reviews()], [sub_id])
        self.ack(sub_id)
        self.ensure_tables()
        self.assertEqual(self.reviews(), [], "repeated migrations preserve acknowledgment")


if __name__ == "__main__":
    unittest.main()
