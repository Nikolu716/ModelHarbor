"""Dynamic station-management API contract tests."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import time
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import GatewayConfig, StationConfig
from app.state import Registry
from app.stations import StationStore
from app.stats import EventLog
from app.web.admin import create_admin_router
from app.visual_tests import VisualTestStore
from app.juice import JuiceRegistry


class RecordingMonitor:
    def __init__(self) -> None:
        self.probes: list[str] = []

    async def probe(self, station) -> None:
        self.probes.append(station.cfg.name)

    async def probe_quota_recovery(self, station, *, manual=False) -> bool:
        self.probes.append(station.cfg.name)
        station.reset_quota()
        return True

    async def discover_models(self, station, *, manual=False):
        self.probes.append(('models', station.cfg.name, manual))
        station.probed_models = {'visible-model'}
        station.models_discovery_status = 'ready'

    async def test_generation(self, station):
        self.probes.append(('generation', station.cfg.name, station.selected_probe_model))
        return {'name': station.cfg.name, 'model': station.selected_probe_model, 'ok': True}


class StationManagementTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.gateway = GatewayConfig(data_dir=self.tempdir.name)
        self.alpha = StationConfig(
            name="alpha",
            base_url="https://alpha.invalid/v1",
            api_key="secret-alpha",
            models=["configured-model"],
            priority=1,
            probe_models=True,
            probe_chat=True,
        )
        self.registry = Registry(self.gateway, [self.alpha])
        self.store = StationStore(self.tempdir.name)
        self.monitor = RecordingMonitor()
        self.log = EventLog(self.tempdir.name)
        self.log.load()
        self.registry.bind_statistics(self.log)
        self.registry.juice_registry = JuiceRegistry(persist_path=str(Path(self.tempdir.name) / "juice.json"))
        app = FastAPI()
        app.include_router(create_admin_router(
            registry=self.registry,
            gateway=self.gateway,
            monitor=self.monitor,
            eventlog=self.log,
            store=self.store,
        ))
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        asyncio.run(self.registry.close_clients())
        self.tempdir.cleanup()

    @staticmethod
    def station_body(name: str = "beta") -> dict:
        return {
            "name": name,
            "base_url": "https://beta.invalid/v1/",
            "api_key": "secret-beta",
            "models": ["model-b", "model-b"],
            "priority": 2,
            "billing": "subscription",
            "probe_models": True,
            "probe_chat": False,
            "enabled": True,
        }

    def test_list_returns_editable_config_without_secrets(self) -> None:
        self.registry.get("alpha").probed_models.add("detected-model")

        response = self.client.get("/admin/stations")

        self.assertEqual(response.status_code, 200)
        station = response.json()[0]
        self.assertEqual(station["models"], ["configured-model"])
        self.assertEqual(station["detected_models"], ["detected-model"])
        self.assertTrue(station["probe_models"])
        self.assertTrue(station["probe_chat"])
        self.assertTrue(station["has_api_key"])
        self.assertNotIn("api_key", station)
        self.assertNotIn("secret-alpha", response.text)

    def test_add_is_immediate_persisted_and_scheduled_for_probe(self) -> None:
        response = self.client.post("/admin/stations", json=self.station_body())

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json(), {
            "name": "beta",
            "ok": True,
            "persisted": True,
            "probe_scheduled": True,
        })
        self.assertEqual(self.monitor.probes, [])
        self.assertIsNotNone(self.registry.get("beta"))
        self.assertEqual(self.registry.get("beta").cfg.models, ["model-b"])
        self.assertEqual(
            [station.name for station in self.store.load()],
            ["alpha", "beta"],
        )

        duplicate = self.client.post(
            "/admin/stations", json=self.station_body("BETA"))
        self.assertEqual(duplicate.status_code, 409)

    def test_update_preserves_key_and_syncs_runtime_enabled_state(self) -> None:
        self.client.post("/admin/stations", json=self.station_body())

        response = self.client.put("/admin/stations/beta", json={
            "base_url": "https://new-beta.invalid",
            "enabled": False,
            "probe_chat": True,
        })

        self.assertEqual(response.status_code, 200)
        station = self.registry.get("beta")
        self.assertFalse(station.enabled)
        self.assertFalse(station.cfg.enabled)
        self.assertEqual(station.cfg.api_key, "secret-beta")
        self.assertEqual(station.cfg.base_url, "https://new-beta.invalid")
        self.assertTrue(station.cfg.probe_chat)
        self.assertEqual(self.monitor.probes, [])
        stored = {item.name: item for item in self.store.load()}
        self.assertFalse(stored["beta"].enabled)
        self.assertEqual(stored["beta"].api_key, "secret-beta")

    def test_new_defaults_and_existing_priority_mode_persist(self):
        body = {'name': 'new-auto', 'base_url': 'https://new.invalid', 'api_key': 'private-key'}
        self.assertEqual(self.client.post('/admin/stations', json=body).status_code, 201)
        new = self.registry.get('new-auto')
        self.assertTrue(new.cfg.priority_auto)
        self.assertTrue(new.cfg.probe_models)
        self.assertFalse(new.cfg.probe_chat)
        self.assertFalse(self.registry.get('alpha').cfg.priority_auto)
        self.assertEqual(self.client.put('/admin/stations/alpha', json={'priority_auto': True}).status_code, 200)
        stored = {s.name: s for s in self.store.load()}
        self.assertTrue(stored['alpha'].priority_auto)
        self.assertEqual(stored['alpha'].priority, 1)
        self.assertEqual(self.client.put('/admin/stations/alpha', json={'priority_auto': 'false'}).status_code, 400)

    def seed_rename_data(self):
        st = self.registry.get("alpha")
        st.probed_models = {"detected-model"}
        st.probed_model_order = ["detected-model"]
        st._persist_state()
        self.registry.ensure_client(st)
        self.log.add("alpha", "configured-model", True, 100, tokens=23, client_ip="192.0.2.1")
        self.registry.model_mappings.save([dict(id="alias", name="alias", enabled=True,
            source_model="requested-model", source_ips=[], target_models=["configured-model"])], self.registry)
        visual = VisualTestStore(self.tempdir.name)
        visual.save_result(st, dict(id="preview-1", station="alpha", model="configured-model", created_at=time.time(),
            ok=True, kind="svg", latency_ms=50, usage=None, http_status=200, artifact='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>'))
        visual.save_schedule("alpha", dict(enabled=False, settings=None, interval_seconds=3600))
        fp = self.registry.juice_registry.get("alpha", "configured-model")
        fp.updated_at = time.time()
        fp.samples = 4
        self.registry.juice_registry.persist()
        self.store.save(self.registry.stations)
        return st, visual

    def test_rename_preserves_state_references_history_and_preview_after_reload(self):
        st, visual = self.seed_rename_data()
        client = st.client
        response = self.client.put("/admin/stations/alpha", json={"name": "My ChatGPT"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["name"], "My ChatGPT")
        self.assertFalse(response.json()["probe_scheduled"])
        self.assertIsNone(self.registry.get("alpha"))
        self.assertIs(self.registry.get("My ChatGPT"), st)
        self.assertIs(st.client, client)
        self.assertEqual(st.probed_models, {"detected-model"})
        self.assertEqual(self.registry.model_mappings.rules[0]["target_models"], ["configured-model"])
        self.assertEqual(self.log.events[-1]["station"], "My ChatGPT")
        self.assertEqual(self.log.events[-1]["tokens"], 23)
        reloaded = EventLog(self.tempdir.name)
        reloaded.load()
        self.assertTrue(reloaded.storage_view()["ok"])
        self.assertEqual(reloaded.events[-1]["station"], "My ChatGPT")
        self.assertIn("My ChatGPT", reloaded._runtime)
        self.assertNotIn("alpha", reloaded._runtime)
        self.assertEqual(self.store.load()[0].name, "My ChatGPT")
        self.assertEqual(visual.result(st)["station"], "My ChatGPT")
        self.assertEqual(visual.result(st)["artifact"], '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>')
        self.assertIn("My ChatGPT", visual.schedules())
        juice = JuiceRegistry(persist_path=self.registry.juice_registry.persist_path)
        self.assertEqual(juice.get("My ChatGPT", "configured-model").samples, 4)
        self.assertFalse((Path(self.tempdir.name) / ".station-rename").exists())

    def test_rename_disk_failure_rolls_back_all_related_data(self):
        st, visual = self.seed_rename_data()
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            response = self.client.put("/admin/stations/alpha", json={"name": "new-name"})
        self.assertEqual(response.status_code, 500)
        self.assertIs(self.registry.get("alpha"), st)
        self.assertEqual(self.log.events[-1]["station"], "alpha")
        self.assertEqual(self.registry.model_mappings.rules[0]["target_models"], ["configured-model"])
        self.assertEqual(visual.result(st)["station"], "alpha")
        self.assertEqual(self.store.load()[0].name, "alpha")
        self.log.add("alpha", "configured-model", True, 20)
        self.assertTrue(self.log.storage_view()["ok"])

    def test_rename_rejects_duplicates_invalid_names_and_live_requests(self):
        self.client.post("/admin/stations", json=self.station_body())
        for value, status in (("BETA", 409), ("", 400), ("x" * 81, 400), ("bad\nname", 400)):
            response = self.client.put("/admin/stations/alpha", json={"name": value})
            self.assertEqual(response.status_code, status)
        route = self.registry.begin_route("alpha", "configured-model")
        try:
            self.assertEqual(self.client.put("/admin/stations/alpha", json={"name": "renamed"}).status_code, 409)
        finally:
            self.registry.end_route(route, "success")

    def test_unfinished_rename_recovers_before_loading_configuration(self):
        from app.station_rename import _prepare, recover_rename
        st, visual = self.seed_rename_data()
        journal = _prepare(self.tempdir.name)
        self.store.path.write_text('{"stations":[]}', encoding="utf-8")
        self.registry.model_mappings.path.write_text('{"rules":[]}', encoding="utf-8")
        visual.delete_result("alpha")
        recover_rename(self.tempdir.name)
        self.assertEqual(self.store.load()[0].name, "alpha")
        self.assertEqual(visual.result(st)["id"], "preview-1")
        self.assertFalse(journal.exists())

    def test_model_refresh_is_separate_from_generation_and_exposes_safe_metadata(self):
        response = self.client.post('/admin/station/alpha/models/refresh')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.monitor.probes, [('models', 'alpha', True)])
        self.assertEqual(response.json()['detected_models'], ['visible-model'])
        station = self.client.get('/admin/stations').json()[0]
        self.assertEqual(station['effective_models'], ['configured-model', 'visible-model'])
        self.assertEqual(station['model_discovery']['status'], 'ready')
        self.assertNotIn('secret-alpha', response.text)
        self.client.post('/admin/station/alpha/toggle')
        self.assertEqual(self.client.post('/admin/station/alpha/models/refresh').status_code, 400)

    def test_probe_model_selection_persists_and_manual_test_does_not_enable_background(self):
        station = self.registry.get('alpha')
        station.probed_models = {'a-second', 'z-first'}
        station.probed_model_order = ['z-first', 'a-second']
        view = self.client.get('/admin/stations').json()[0]
        self.assertEqual(view['probe_model_candidates'][:2], ['z-first', 'a-second'])
        self.assertEqual(view['generation_probe']['model'], 'z-first')
        response = self.client.put('/admin/stations/alpha', json={'probe_chat_model': 'a-second'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.store.load()[0].probe_chat_model, 'a-second')
        response = self.client.post('/admin/station/alpha/generation-probe')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['model'], 'a-second')
        self.assertFalse(self.gateway.generation_probe_enabled)
        self.assertEqual(self.monitor.probes, [('generation', 'alpha', 'a-second')])
        self.client.put('/admin/stations/alpha', json={'probe_chat_model': ''})
        self.assertEqual(self.store.load()[0].probe_chat_model, '')
        self.assertEqual(self.registry.get('alpha').selected_probe_model, 'z-first')
        self.client.post('/admin/station/alpha/toggle')
        self.assertEqual(self.client.post('/admin/station/alpha/generation-probe').status_code, 400)

    def test_invalid_updates_do_not_change_runtime_configuration(self) -> None:
        before = self.registry.get("alpha").cfg
        cases = [
            {"base_url": ""},
            {"models": "not-a-list"},
            {"max_concurrency": 0},
            {"timeout": -1},
            {"enabled": "false"},
            {"unexpected": True},
            {"base_url": "https://user:pass@example.invalid"},
            {"base_url": "https://alpha.invalid/v1?token=leak"},
            {"api_key": "bad\nkey"},
        ]

        for body in cases:
            with self.subTest(body=body):
                response = self.client.put("/admin/stations/alpha", json=body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.registry.get("alpha").cfg, before)

    def test_update_transport_fields_reject_active_requests(self) -> None:
        self.client.post("/admin/stations", json=self.station_body())
        route_id = self.registry.begin_route("beta", "model-b")
        try:
            for body in (
                {"base_url": "https://changed.invalid"},
                {"max_concurrency": 4},
                {"api_key": "new-secret"},
            ):
                with self.subTest(body=body):
                    response = self.client.put("/admin/stations/beta", json=body)
                    self.assertEqual(response.status_code, 409)
            priority = self.client.put("/admin/stations/beta", json={"priority": 4})
            self.assertEqual(priority.status_code, 200)
        finally:
            self.registry.end_route(route_id, "success")

    def test_store_load_rejects_malformed_files(self) -> None:
        malformed = [
            [],
            {},
            {"stations": [None]},
            {"stations": [{
                "name": "alpha", "base_url": "https://a.invalid",
                "api_key": "a", "max_concurrency": 0,
            }]},
            {"stations": [
                {"name": "alpha", "base_url": "https://a.invalid", "api_key": "a"},
                {"name": "ALPHA", "base_url": "https://b.invalid", "api_key": "b"},
            ]},
        ]
        for payload in malformed:
            with self.subTest(payload=payload):
                self.store.path.write_text(json.dumps(payload), encoding="utf-8")
                self.assertIsNone(self.store.load())

    def test_store_preserves_intentionally_empty_account(self):
        self.store.save([])
        self.assertEqual(self.store.load(), [])

    def test_runtime_add_failure_rolls_back_persisted_file(self) -> None:
        original = self.registry.ensure_client

        def fail_client(_station):
            raise RuntimeError("client init failed")

        self.registry.ensure_client = fail_client
        try:
            response = self.client.post("/admin/stations", json=self.station_body())
        finally:
            self.registry.ensure_client = original
        self.assertEqual(response.status_code, 500)
        self.assertEqual([item.name for item in self.store.load()], ["alpha"])
        self.assertIsNone(self.registry.get("beta"))

    def test_toggle_is_persisted(self) -> None:
        response = self.client.post("/admin/station/alpha/toggle")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.registry.get("alpha").enabled)
        self.assertFalse(self.registry.get("alpha").cfg.enabled)
        self.assertFalse(self.store.load()[0].enabled)

    def test_toggle_removes_disabled_key_from_shared_outage_evidence(self):
        from app.errors import UpstreamError
        body = self.station_body() | {"base_url": self.alpha.base_url}
        self.assertEqual(self.client.post("/admin/stations", json=body).status_code, 201)
        self.gateway.fail_threshold = 1
        for st in self.registry.states.values():
            self.registry.note_origin_failure(st, UpstreamError(st.cfg.name, 502, "Bad gateway"))
        origin = self.registry.ensure_origin_limiter(self.registry.get("alpha"))
        self.assertTrue(origin.recovery_required)
        self.assertEqual(self.client.post("/admin/station/beta/toggle").status_code, 200)
        self.assertFalse(origin.recovery_required)
        self.assertEqual(origin.cooldown_until, 0)

    def test_delete_persists_but_rejects_active_or_last_station(self) -> None:
        self.client.post("/admin/stations", json=self.station_body())
        route_id = self.registry.begin_route("beta", "model-b")
        active = self.client.delete("/admin/stations/beta")
        self.assertEqual(active.status_code, 409)
        self.registry.end_route(route_id, "success")

        deleted = self.client.delete("/admin/stations/beta")
        self.assertEqual(deleted.status_code, 200)
        self.assertIsNone(self.registry.get("beta"))
        self.assertEqual([item.name for item in self.store.load()], ["alpha"])

        last = self.client.delete("/admin/stations/alpha")
        self.assertEqual(last.status_code, 409)
        self.assertIsNotNone(self.registry.get("alpha"))

    def test_persistence_failure_never_reports_success_or_mutates_runtime(self) -> None:
        def fail_save(_stations) -> None:
            raise OSError("disk full")

        self.store.save = fail_save

        added = self.client.post("/admin/stations", json=self.station_body())
        self.assertEqual(added.status_code, 500)
        self.assertIsNone(self.registry.get("beta"))

        updated = self.client.put("/admin/stations/alpha", json={"enabled": False})
        self.assertEqual(updated.status_code, 500)
        self.assertTrue(self.registry.get("alpha").enabled)
        self.assertTrue(self.registry.get("alpha").cfg.enabled)


if __name__ == "__main__":
    unittest.main()
