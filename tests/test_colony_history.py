"""One-year PI history contracts, exercised against synthetic ESI snapshots."""
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import colony_history as history, db, esi, esi_data, features, sde

PI = {
    "types": {1: {"name": "Raw", "pi_tier": 0}, 2: {"name": "Refined", "pi_tier": 1}},
    "schematics": {2: {"schematic_id": 10, "output_qty": 20, "cycle_time": 1800,
                       "inputs": [{"type_id": 1, "quantity": 3000}]}},
}
START = 1_800_000_000


def timestamp(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def layout(start=START, qty=1000, stock=0, extract=True):
    pins = [
        {"pin_id": 2, "type_id": 21, "contents": [{"type_id": 1, "amount": stock}]},
        {"pin_id": 3, "type_id": 22, "schematic_id": 10, "last_cycle_start": timestamp(start)},
    ]
    routes = [{"source_pin_id": 2, "destination_pin_id": 3, "content_type_id": 1, "quantity": 3000}]
    if extract:
        pins.append({"pin_id": 1, "type_id": 20, "install_time": timestamp(start),
                     "expiry_time": timestamp(start + 7200), "last_cycle_start": timestamp(start),
                     "extractor_details": {"product_type_id": 1, "cycle_time": 1800, "qty_per_cycle": qty}})
        routes.append({"source_pin_id": 1, "destination_pin_id": 2, "content_type_id": 1, "quantity": qty})
    return {"pins": pins, "links": [], "routes": routes}


def as_series(result):
    return {entry["kind"]: dict(entry["points"]) for entry in result}


class HistoryModel(unittest.TestCase):
    def test_underfed_factory_has_zero_and_full_batches_below_capacity(self):
        state = json.loads(history.observation_state(layout(), PI["schematics"]))
        series = as_series(history.history_series([(START, state)], [], PI, START, START + 7200, 1800))
        self.assertEqual(list(series["capacity"].values()), [20, 20, 20, 20])
        self.assertEqual(set(series["production"].values()), {0, 20})
        self.assertLess(sum(series["production"].values()), sum(series["capacity"].values()))
        self.assertGreater(sum(series["extraction"].values()), 0)

    def test_import_only_stops_estimate_after_known_inventory_runs_out(self):
        state = json.loads(history.observation_state(layout(stock=6000, extract=False), PI["schematics"]))
        series = as_series(history.history_series([(START, state)], [], PI, START, START + 7200, 1800))
        self.assertEqual(list(series["production"].values()), [20, 20])
        self.assertEqual(list(series["capacity"].values()), [20, 20, 20, 20])
        hourly = history.history_series([(START, state)], [], PI, START, START + 5400, 7200)
        production = next(s for s in hourly if s["kind"] == "production")
        self.assertEqual(production["partial"], [START])

    def test_capacity_survives_short_interval_and_expired_programs_are_clipped(self):
        state = json.loads(history.observation_state(layout(), PI["schematics"]))
        series = as_series(history.history_series([(START, state), (START + 900, {})], [],
                                                   PI, START, START + 7200, 1800))
        self.assertEqual(list(series["capacity"].values()), [10])
        self.assertNotIn("production", series)
        self.assertNotIn("extraction", series)


class HistoryPersistence(unittest.TestCase):
    def test_normal_esi_scans_history_privacy_and_retention(self):
        class Response:
            headers = {}
            def __init__(self, value):
                self.value = value

            def raise_for_status(self):
                pass

            def json(self):
                return self.value

        # The app's production database stays outside this test; migrations run on a new file.
        test_postgres = os.environ.get("COLONY_HISTORY_TEST_DSN")
        with tempfile.TemporaryDirectory() as tmp, patch.object(db, "_IS_POSTGRES", bool(test_postgres)), \
                patch.object(db, "DATABASE_URL", test_postgres or ""), \
                patch.object(db, "_SQLITE_PATH", Path(tmp) / "history.sqlite"), \
                patch.object(sde, "load_pi_data", return_value=PI), \
                patch.object(features, "feature_enabled_for", side_effect=lambda _, ctx: ctx != 33), \
                patch.object(esi.esi_http, "client", return_value=nullcontext(None)):
            esi.ensure_char_tables.__wrapped__()
            features.ensure_features_table.__wrapped__()
            with closing(db.get_connection()) as con, con:
                con.execute("INSERT INTO pp_user_contexts (id, created_at) VALUES (11, 'test'), (22, 'test')")
                con.execute("INSERT INTO pp_characters (character_id, character_name, context_id) VALUES (7, 'Mine', 11)")
                con.execute("INSERT INTO solar_systems (system_id, name) VALUES (22, 'Test System')")
                con.execute("INSERT INTO pp_sessions (token, character_id, context_id, created_at) "
                            "VALUES ('owner', 7, 11, 'test'), ('other', 8, 22, 'test')")
            now = int(time.time())
            recent = (now // history.DAY) * history.DAY - 3 * history.DAY
            planet = {"planet_id": 99, "planet_type": "Barren", "solar_system_id": 22,
                      "last_update": timestamp(recent)}
            detail = layout(recent)

            def get(path, **_):
                if path == "characters/7/planets/":
                    return Response([planet])
                if path == "characters/7/planets/99/":
                    return Response(detail)
                self.assertEqual(path, "universe/planets/99/")
                return Response({"name": "Test System IV"})

            with patch.object(esi.esi_http, "get", side_effect=get):
                self.assertEqual(esi._fetch_planets(7, "test")["fetched"], 1)
                self.assertEqual(esi._fetch_planets(7, "test")["fetched"], 1)
                planet["last_update"] = timestamp(recent + 60)
                self.assertEqual(esi._fetch_planets(7, "test")["fetched"], 1)
                detail["pins"][0]["contents"][0]["amount"] = 6000
                self.assertEqual(esi._fetch_planets(7, "test")["fetched"], 1)
                planet["last_update"] = timestamp(recent - 60)
                self.assertEqual(esi._fetch_planets(7, "test")["fetched"], 1)

            with closing(db.get_connection()) as con, con:
                self.assertEqual([r["observed_at"] for r in con.execute(
                    "SELECT observed_at FROM pp_colony_history ORDER BY observed_at")], [recent, recent + 60])
                history.record_observation(con, 7, 100, now - 366 * history.DAY, '{"old":true}')
            history.prune_colony_history()
            with closing(db.get_connection()) as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM pp_colony_history").fetchone()[0], 2)

            result = esi_data.get_colony_history(7, 99, context_id=11)
            self.assertEqual(result["colony"], {"character_name": "Mine", "planet_num": 4, "system": "Test System"})
            self.assertIn("extraction", as_series(result["series"]))
            self.assertIn("production", as_series(result["series"]))
            for context in (22, 33):
                with self.assertRaises(HTTPException) as exc:
                    esi_data.get_colony_history(7, 99, context_id=context)
                self.assertEqual(exc.exception.status_code, 404)

            app = FastAPI()
            app.include_router(esi_data.router)
            path = "/api/characters/7/planets/99/history"
            with TestClient(app) as client:
                self.assertEqual(client.get(path).status_code, 401)
                self.assertEqual(client.get(path, headers={"Cookie": "pp_session=other"}).status_code, 404)
                response = client.get(path + "?days=7", headers={"Cookie": "pp_session=owner"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["step"], 21600)

            with patch.object(esi.esi_http, "get", return_value=Response([])):
                esi._fetch_planets(7, "test")
            with closing(db.get_connection()) as con:
                retired = con.execute("SELECT state FROM pp_colony_history ORDER BY observed_at DESC LIMIT 1").fetchone()
                self.assertEqual(retired["state"], history.EMPTY)


if __name__ == "__main__":
    unittest.main()
