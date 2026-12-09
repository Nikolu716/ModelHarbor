"""Regression tests for shared upstream admission across stations."""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from app.config import GatewayConfig, StationConfig
from app.errors import UpstreamError
from app.proxy import OpenAIProxy
from app.router import Router
from app.state import Registry, StationState, STATUS_DOWN
from app.stats import EventLog


class OriginAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.gateway = GatewayConfig(
            data_dir=self.temp.name,
            origin_max_concurrency=2,
            cool_down=0.01,
        )
        self.registry = Registry(self.gateway, [
            StationConfig("key-a", "https://provider.example/v1", "a", models=["m"], max_concurrency=4),
            StationConfig("key-b", "https://provider.example/v1", "b", models=["m"], max_concurrency=4),
        ])
        self.router = Router(self.registry, self.gateway)

    async def asyncTearDown(self) -> None:
        await self.registry.close_clients()
        self.temp.cleanup()

    async def test_same_origin_has_one_total_concurrency_budget(self) -> None:
        a = self.registry.get("key-a")
        b = self.registry.get("key-b")
        permits = await asyncio.gather(*(
            self.router.acquire(st) for st in (a, b, a, b)
        ))

        held = [permit for permit in permits if permit is not None]
        self.assertEqual(len(held), 2)
        limiter = self.registry.ensure_origin_limiter(a)
        self.assertEqual(limiter.active, 2)
        self.assertEqual(limiter.semaphore._value, 0)

        for station, permit in zip((a, b, a, b), permits):
            if permit is not None:
                self.router.release(station, permit)
        self.assertEqual(limiter.active, 0)
        self.assertEqual(limiter.semaphore._value, 2)
        self.assertFalse(self.registry.ensure_semaphore(a).locked())
        self.assertFalse(self.registry.ensure_semaphore(b).locked())

    async def test_origin_full_is_local_capacity_and_does_not_count_failure(self) -> None:
        self.gateway.origin_max_concurrency = 1
        a = self.registry.get("key-a")
        b = self.registry.get("key-b")
        permit = await self.router.acquire(a)
        self.assertIsNotNone(permit)
        before = (a.failures, b.failures)
        self.assertEqual(self.router.unavailable_reason(b), "共享上游并发已满")
        self.assertIsNone(await self.router.acquire(b))
        self.assertEqual((a.failures, b.failures), before)
        self.router.release(a, permit)

    async def test_origin_capacity_wait_uses_available_slot_without_counting_failure(self) -> None:
        self.gateway.origin_max_concurrency = 1
        a, b = self.registry.get("key-a"), self.registry.get("key-b")
        first = await self.router.acquire(a)
        self.assertIsNotNone(first)
        waiting = asyncio.create_task(self.router.acquire(b, timeout=.5))
        await asyncio.sleep(.02)
        self.router.release(a, first)
        second = await waiting
        self.assertIsNotNone(second)
        self.assertEqual((a.failures, b.failures), (0, 0))
        self.router.release(b, second)

    async def test_independent_keys_can_recover_while_each_has_only_one_trial(self) -> None:
        a = self.registry.get("key-a")
        b = self.registry.get("key-b")
        alias = self.registry.add_station(
            StationConfig("key-a-alias", a.cfg.base_url, "a", models=["m"], max_concurrency=4))
        for station in (a, b):
            station.status = STATUS_DOWN
            station.down_since = 0.0
            station.recovery_attempt_at = 0.0
        first = await self.router.acquire(a)
        self.assertIsNotNone(first)
        for status in ("up", STATUS_DOWN):
            alias.status = status
            self.assertEqual(self.router.unavailable_reason(alias), "此凭据正在恢复验证")
            self.assertIsNone(await self.router.acquire(alias))
        self.assertIsNone(await self.router.acquire(a))
        second = await self.router.acquire(b)
        self.assertIsNotNone(second)
        self.assertTrue(a.recovery_inflight and b.recovery_inflight)
        self.assertFalse(self.registry.ensure_origin_limiter(a).recovery_lock.locked())
        self.router.release(a, first, "failed", "upstream_down")
        self.router.release(b, second, "success")
        self.assertFalse(a.recovery_inflight or b.recovery_inflight)

    async def test_concurrent_failures_of_one_key_do_not_trip_its_sibling(self):
        self.gateway.origin_max_concurrency = 4
        a, b = self.registry.get("key-a"), self.registry.get("key-b")
        proxy = OpenAIProxy(self.registry, self.gateway, EventLog(self.temp.name))
        error = UpstreamError("key-a", 503, "unavailable")
        permits = await asyncio.gather(*(self.router.acquire(a) for _ in range(4)))
        self.assertIsNone(await self.router.acquire(b))  # shared slots are full
        for permit in permits:
            proxy._handle_failure(a, error, breaker_revision=permit.breaker_revision)
            self.router.release(a, permit, "failed")
        self.assertEqual((a.failures, a.consecutive_failures, a.status), (4, 1, "up"))
        for _ in range(self.gateway.fail_threshold - 1):
            permit = await self.router.acquire(a)
            proxy._handle_failure(a, error, breaker_revision=permit.breaker_revision)
            self.router.release(a, permit, "failed")
        self.assertEqual(a.status, STATUS_DOWN)
        self.assertFalse(self.registry.ensure_origin_limiter(b).recovery_required)
        healthy = await self.router.acquire(b)
        self.assertIsNotNone(healthy)
        self.router.release(b, healthy, "success")
        self.assertEqual((b.failures, b.consecutive_failures), (0, 0))

    async def test_new_key_does_not_inherit_shared_cooldown(self):
        a, b = self.registry.get("key-a"), self.registry.get("key-b")
        error = UpstreamError(a.cfg.name, 503, "unavailable")
        for _ in range(self.gateway.fail_threshold):
            self.registry.note_origin_failure(a, error)
            self.registry.note_origin_failure(b, error)
        self.assertIsNone(await self.router.acquire(b))
        fresh = self.registry.add_station(StationConfig("new", a.cfg.base_url, "new-key", models=["m"]))
        self.registry.note_origin_failure(fresh, error)
        permit = await self.router.acquire(fresh)
        self.assertIsNotNone(permit)
        self.router.release(fresh, permit, "success")
        self.assertIsNone(self.router.unavailable_reason(b))

    async def test_rotating_a_station_key_clears_only_its_old_protection(self):
        a, b = self.registry.get("key-a"), self.registry.get("key-b")
        error = UpstreamError(a.cfg.name, 503, "unavailable")
        for _ in range(self.gateway.fail_threshold):
            a.mark_transient_failure(error, self.gateway)
        a.mark_rate_limited(120, reason="previous key")
        self.assertEqual(a.status, STATUS_DOWN)
        self.assertGreater(a.rate_limit_until, time.time())
        self.registry.update_station("key-a", {"api_key": "replacement"})
        self.assertEqual((a.status, a.consecutive_failures, a.rate_limit_until), ("up", 0, 0))
        self.assertIsNone(self.router.unavailable_reason(a))
        self.assertIsNone(self.router.unavailable_reason(b))

    async def test_same_host_key_failover_through_json_and_stream_routes(self):
        a, b = self.registry.get("key-a"), self.registry.get("key-b")
        proxy = OpenAIProxy(self.registry, self.gateway, EventLog(self.temp.name))
        self.gateway.max_rounds, self.gateway.retry_backoff = 1, 0
        self.gateway.origin_max_concurrency = 4
        entered = 0
        simultaneous = asyncio.Event()

        async def upstream(request):
            nonlocal entered
            if request.headers["authorization"] == "Bearer a":
                entered += 1
                if entered == 4:
                    simultaneous.set()
                await asyncio.wait_for(simultaneous.wait(), 2)
                return httpx.Response(503, json={"error": {"message": "busy"}})
            if json.loads(request.content).get("stream"):
                return httpx.Response(200, content=(
                    b'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
                    b'data: {"type":"response.completed","response":{"output":[]}}\n\n'),
                    headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json={"id": "resp_ok", "output": []})

        async def dispatch(stream=False):
            request = Mock(client=None, headers={}, is_disconnected=AsyncMock(return_value=False),
                           json=AsyncMock(return_value={"model": "m", "input": "test", "stream": stream}))
            response = await proxy.responses(request)
            if stream and response.status_code == 200:
                self.assertIn(b"response.completed", b"".join([chunk async for chunk in response.body_iterator]))
            return response.status_code

        for st in (a, b):
            st.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        with patch.object(proxy.router, "pick", return_value=[a, b]):
            self.gateway.max_attempts = 2
            self.assertEqual(await asyncio.gather(*(dispatch(i % 2 == 0) for i in range(4))), [200] * 4)
            self.assertEqual((a.consecutive_failures, a.failures), (1, 4))
            for stream in (False, True, False):
                self.assertEqual(await dispatch(stream), 200)
            self.assertEqual((a.status, b.status), (STATUS_DOWN, "up"))
            self.assertEqual(b.failures, 0)
            self.assertEqual(self.registry.route_activity_snapshot()["inflight"], 0)

    async def test_shared_outage_needs_recent_failures_from_distinct_keys(self):
        a, b = self.registry.get("key-a"), self.registry.get("key-b")
        limiter = self.registry.ensure_origin_limiter(a)
        error = UpstreamError("provider", 503, "unavailable")
        self.gateway.fail_threshold = 2
        self.gateway.cool_down = 60
        with patch("app.state.time.time", return_value=100) as now:
            self.registry.note_origin_failure(a, error)
            now.return_value = 140
            self.registry.note_origin_failure(a, error)
            now.return_value = 165
            for _ in range(2):
                self.registry.note_origin_failure(b, error)
            self.assertFalse(limiter.recovery_required)
            self.registry.note_origin_failure(a, error)
            self.assertTrue(limiter.recovery_required)
        old = a.connection_signature()
        self.registry.update_station("key-a", {"api_key": "b"})
        self.assertNotIn(old, limiter.failures)
        self.assertIn(b.connection_signature(), limiter.failures)
        self.registry.note_origin_success(b)
        for station in (a, b, a, b):
            self.registry.note_origin_failure(station, error)
        self.assertFalse(limiter.recovery_required)

    async def test_half_open_backoff_persists_caps_and_resets_after_success(self):
        a = self.registry.get("key-a")
        self.gateway.fail_threshold, self.gateway.cool_down = 1, 60
        err = UpstreamError("a", 503, "unavailable")
        with patch("app.state.time.time", return_value=10000) as clock:
            for seconds in (60, 120, 240, 240):
                self.assertTrue(a.mark_transient_failure(err, self.gateway))
                until = clock.return_value + seconds
                self.assertEqual(a.breaker_until(self.gateway), until)
                self.assertFalse(a.mark_transient_failure(err, self.gateway))
                copy = StationState(a.cfg)
                copy.restore_durable(a.durable_view())
                self.assertEqual(copy.breaker_until(self.gateway), until)
                self.assertIsNone(await self.router.acquire(a))
                clock.return_value = until
            trial = await self.router.acquire(a)
            self.assertTrue(trial.recovery)
            self.assertIsNone(await self.router.acquire(a))
            a.record_success(.2, breaker_revision=trial.breaker_revision)
            self.router.release(a, trial, "success")
            self.assertEqual((a.status, a.consecutive_failures, a.breaker_backoff_step), ("up", 0, 0))
            a.mark_transient_failure(err, self.gateway)
            self.assertEqual(a.breaker_until(self.gateway), clock.return_value + 60)

    async def test_stale_success_cannot_clear_new_station_or_origin_breaker(self):
        a, b = self.registry.states.values()
        self.gateway.fail_threshold = 1
        old = await self.router.acquire(a)
        err = UpstreamError("a", 503, "unavailable")
        a.mark_transient_failure(err, self.gateway)
        self.registry.note_origin_failure(a, err)
        self.registry.note_origin_failure(b, err)
        limiter = self.registry.ensure_origin_limiter(a)
        self.assertTrue(limiter.recovery_required)
        a.record_success(.1, breaker_revision=old.breaker_revision)
        self.router.release(a, old, "success")
        self.assertEqual(a.status, STATUS_DOWN)
        self.assertTrue(limiter.recovery_required)
        limiter.cooldown_until = time.time() - 1
        trial = await self.router.acquire(b)
        self.router.release(b, trial, "cancelled")
        self.assertTrue(limiter.recovery_required)
        self.assertGreater(limiter.cooldown_until, time.time())
        rows = self.registry.snapshot()["stations"]
        self.assertTrue(all(row["protection"]["shared"]["until"] == limiter.cooldown_until for row in rows))
        self.assertTrue(all(row["rank"] is None for row in rows))

    async def test_sparse_failures_do_not_accumulate_on_idle_channel(self):
        a = self.registry.get("key-a")
        err = UpstreamError("a", 503, "unavailable")
        with patch("app.state.time.time", return_value=10000) as clock:
            for _ in range(4):
                a.mark_transient_failure(err, self.gateway)
                clock.return_value += 301
            self.assertEqual((a.consecutive_failures, a.status), (1, "up"))

    async def test_transient_failures_trip_one_shared_breaker_and_probe_once(self) -> None:
        a = self.registry.get("key-a")
        b = self.registry.get("key-b")
        error = UpstreamError("key-a", 503, "provider unavailable", retryable=True)
        limiter = self.registry.ensure_origin_limiter(a)
        for _ in range(self.gateway.fail_threshold):
            self.registry.note_origin_failure(a, error)
        for _ in range(self.gateway.fail_threshold - 1):
            self.registry.note_origin_failure(b, error)
        self.assertFalse(limiter.recovery_required)
        self.registry.note_origin_failure(b, error)
        self.assertTrue(limiter.recovery_required)
        self.assertGreater(limiter.cooldown_until, time.time())
        self.assertEqual(self.router.unavailable_reason(a), "共享上游正在冷却")
        limiter.cooldown_until = time.time() - 1

        first = await self.router.acquire(a)
        self.assertIsNotNone(first)
        self.assertTrue(first.origin_recovery)
        self.assertEqual(
            self.router.unavailable_reason(b),
            "共享上游正在恢复验证",
        )
        self.assertIsNone(await self.router.acquire(b))
        # A late failure from before cooldown is not the half-open trial.
        self.registry.note_origin_failure(b, error)
        self.assertLess(limiter.cooldown_until, time.time())
        self.registry.note_origin_failure(a, error, recovery_trial=first.origin_recovery)
        self.router.release(a, first, "failed")
        self.assertGreater(limiter.cooldown_until, time.time())
        limiter.cooldown_until = time.time() - 1
        first = await self.router.acquire(a)
        self.router.release(a, first, "success")
        self.assertFalse(limiter.recovery_required)
        self.assertEqual(limiter.failure_streak, 0)


if __name__ == "__main__":
    unittest.main()
