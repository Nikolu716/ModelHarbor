"""Quota metadata failures, native process recovery and service networking."""
import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from app.codex_account import CodexAccount, CodexAccountError, codex_environment, _rpc_error


class CodexUsageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.bridge = CodexAccount(Path(self.temp.name), "own@example.test")
        self.bridge.cache.update(status="connected", email="own@example.test", updated_at=time.time() - 300,
                                 windows=[{"used_percent": 49, "duration_mins": 300}])

    async def asyncTearDown(self):
        await self.bridge.close()
        self.temp.cleanup()

    async def test_metadata_inherits_service_network_and_keeps_auth_isolation(self):
        environment = {"MODELHARBOR_CODEX_PROXY": "http://retired.invalid:9999", "HTTP_PROXY": "http://service.test:8080",
                       "https_proxy": "http://service.test:8080", "OPENAI_API_KEY": "private",
                       "OPENAI_BASE_URL": "https://unrelated.invalid", "CODEX_HOME": "other-profile",
                       "CODEX_REMOTE_TOKEN": "private", "PATH": "system-path"}
        with patch.dict(os.environ, environment, clear=True):
            result = codex_environment(self.bridge.directory, account_metadata=True)
            self.assertEqual(os.environ["https_proxy"], "http://service.test:8080")
        self.assertEqual(result["CODEX_HOME"], str(self.bridge.directory))
        self.assertEqual({k.lower(): v for k, v in result.items() if k.lower().endswith("_proxy")},
                         {"https_proxy": "http://service.test:8080", "http_proxy": "http://service.test:8080"})
        self.assertNotIn("OPENAI_API_KEY", result)
        self.assertNotIn("OPENAI_BASE_URL", result)
        self.assertNotIn("CODEX_REMOTE_TOKEN", result)
        self.assertNotIn("MODELHARBOR_CODEX_PROXY", result)
        self.assertEqual(result["PATH"], "system-path")

    async def test_default_route_and_static_system_proxy_follow_the_service_settings(self):
        with patch.dict(os.environ, {"NO_PROXY": "already.test", "MODELHARBOR_CODEX_PROXY": "retired"}, clear=True), \
                patch("app.codex_network.os.name", "nt"), \
                patch("app.codex_network._windows_proxy_settings") as settings:
            settings.return_value = ("", "")
            direct = codex_environment("fixture", account_metadata=True)
            self.assertNotIn("HTTPS_PROXY", direct)
            settings.return_value = ("http=first.test:1111;https=second.test:2222", "*.internal.test;<local>")
            env = codex_environment("fixture", account_metadata=True)
            self.assertEqual(env["HTTP_PROXY"], "http://first.test:1111")
            self.assertEqual(env["HTTPS_PROXY"], "http://second.test:2222")
            self.assertIn("already.test", env["NO_PROXY"].split(","))
            self.assertIn("internal.test", env["NO_PROXY"].split(","))
            self.assertNotIn("HTTPS_PROXY", codex_environment("fixture"))
            os.environ["HTTP_PROXY"] = "http://service.test:5555"
            partial = codex_environment("fixture", account_metadata=True)
            self.assertEqual(partial["HTTP_PROXY"], "http://service.test:5555")
            self.assertEqual(partial["HTTPS_PROXY"], "http://second.test:2222")
            os.environ["ALL_PROXY"] = "http://service.test:1234"
            inherited = codex_environment("fixture", account_metadata=True)
            self.assertNotIn("HTTPS_PROXY", inherited)
            self.assertEqual(inherited["ALL_PROXY"], os.environ["ALL_PROXY"])
            self.assertEqual(settings.call_count, 3)

    async def test_running_child_picks_up_route_changes_after_pending_login(self):
        b = self.bridge
        old = {"HTTPS_PROXY": "http://old.test:1234"}
        b.proxy_environment = old
        b.process = SimpleNamespace(returncode=None)
        b.reader = asyncio.get_running_loop().create_future()
        async def close_old():
            b.reader.cancel()
            b.process = b.reader = None
        with patch("app.codex_account.codex_environment", return_value=old) as env, \
                patch.object(b, "close", side_effect=close_old) as close, \
                patch("app.codex_account.codex_executable", return_value="fixture"), \
                patch("app.codex_account.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn, \
                patch.object(b, "_read", new_callable=AsyncMock), patch.object(b, "rpc", new_callable=AsyncMock), \
                patch.object(b, "_write", new_callable=AsyncMock):
            await b.start()
            env.return_value = {"HTTPS_PROXY": "http://new.test:4321"}
            b.login = {"status": "pending"}
            await b.start()
            close.assert_not_awaited()
            b.login = None
            await b.start()
            self.assertEqual(spawn.call_args.kwargs["env"], env.return_value)
            close.assert_awaited_once()
            await b.reader
            b.process = None

    async def test_unauthorized_metadata_refreshes_once_and_rechecks_identity(self):
        b = self.bridge
        auth = _rpc_error({"message": "HTTP 401 Unauthorized"})
        account = {"account": {"type": "chatgpt", "email": "own@example.test"}}
        b.rpc = AsyncMock(side_effect=[account, auth, account, {"rateLimits": {}}])
        self.assertEqual((await b.refresh())["status"], "connected")
        self.assertEqual(b.rpc.await_args_list, [
            call("account/read", {"refreshToken": False}), call("account/rateLimits/read"),
            call("account/read", {"refreshToken": True}), call("account/rateLimits/read")])
        b.cache["checked_at"] = 0
        b.rpc = AsyncMock(side_effect=[account, _rpc_error({"message": "401 invalid_grant"})])
        with self.assertRaises(CodexAccountError):
            await b.refresh()
        self.assertEqual(b.rpc.await_count, 2)

    async def test_known_cli_errors_have_specific_safe_messages(self):
        cases = [("workspace routing discovery timed out", "codex_workspace_timeout"),
                 ("failed to fetch codex rate limits: error sending request for url (private)", "codex_network_error"),
                 ("workspace routing discovery unauthorized (401)", "codex_auth_required"),
                 ("unknown upstream error private-token", "codex_rpc_error")]
        for message, code in cases:
            error = _rpc_error({"code": -32603, "message": message})
            self.assertEqual(error.code, code)
            self.assertNotIn("private", str(error))
        self.assertEqual(_rpc_error({"code": -32601}).code, "codex_method_unsupported")

    async def test_failed_read_preserves_data_throttles_repeats_and_can_recover(self):
        b = self.bridge
        original_time = b.cache["updated_at"]
        b._account = AsyncMock(side_effect=_rpc_error({"message": "workspace routing discovery timed out"}))
        with self.assertRaises(CodexAccountError):
            await b.refresh()
        failed = b.view()
        self.assertEqual(failed["error_code"], "codex_workspace_timeout")
        self.assertEqual(failed["updated_at"], original_time)
        self.assertEqual(failed["windows"][0]["used_percent"], 49)
        self.assertTrue(failed["stale"])
        self.assertNotIn("checked_at", failed)
        self.assertGreater(failed["manual_refresh_at"], time.time())
        self.assertEqual((await b.refresh())["status"], "error")
        b._account.assert_awaited_once()
        b.cache["failed_at"] = time.time() - 61
        b._account = AsyncMock(return_value={"email": "own@example.test", "planType": "plus"})
        b.rpc = AsyncMock(return_value={"rateLimits": {"primary": {"usedPercent": 50, "windowDurationMins": 300}}})
        recovered = await b.refresh()
        self.assertEqual(recovered["status"], "connected")
        self.assertEqual(recovered["windows"][0]["used_percent"], 50)
        self.assertNotIn("error", recovered)
        self.assertNotIn("failed_at", recovered)
        b.rpc.assert_awaited_once_with("account/rateLimits/read")

    async def test_background_keeps_specific_failure_and_backs_off(self):
        b = self.bridge
        (b.directory / "auth.json").write_text("{}", encoding="utf-8")
        b._account = AsyncMock(side_effect=_rpc_error({"message": "workspace routing discovery timed out"}))
        await b.refresh_background()
        self.assertEqual(b.view()["error_code"], "codex_workspace_timeout")
        self.assertIn("工作空间连接超时", b.view()["error"])
        self.assertAlmostEqual(b.next_refresh_at - time.time(), 60, delta=2)
        self.assertEqual(b.failures, 1)
        await b.refresh_background()
        b._account.assert_awaited_once()

    async def test_parallel_refreshes_share_one_read_even_if_a_waiter_disconnects(self):
        b = self.bridge
        entered, released = asyncio.Event(), asyncio.Event()
        async def account():
            entered.set()
            await released.wait()
            return {"email": "own@example.test"}
        b._account = AsyncMock(side_effect=account)
        b.rpc = AsyncMock(return_value={"rateLimits": {}})
        with patch("app.codex_account.USAGE_LOCK_TIMEOUT", .01):
            first = asyncio.create_task(b.refresh())
            await asyncio.wait_for(entered.wait(), 1)
            others = [asyncio.create_task(b.refresh()) for _ in range(5)]
            await asyncio.sleep(.03)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            released.set()
            views = await asyncio.gather(*others)
        self.assertTrue(all(view["status"] == "connected" for view in views))
        self.assertEqual(len({view["updated_at"] for view in views}), 1)
        b._account.assert_awaited_once()
        b.rpc.assert_awaited_once_with("account/rateLimits/read")

    async def test_busy_generation_does_not_hold_quota_dialog_or_get_cancelled(self):
        b = self.bridge
        await b.operation_lock.acquire()
        b._account = AsyncMock()
        b.cache["checked_at"] = 0
        previous_status = b.cache["status"]
        with patch("app.codex_account.USAGE_LOCK_TIMEOUT", .01), patch.object(b, "close", new_callable=AsyncMock) as close:
            with self.assertRaises(CodexAccountError) as caught:
                await b.refresh()
            self.assertEqual(caught.exception.code, "codex_account_busy")
            self.assertTrue(b.operation_lock.locked())
            self.assertEqual(b.cache["status"], previous_status)
            self.assertEqual(b.failures, 0)
            b._account.assert_not_awaited()
            close.assert_not_awaited()
        b.operation_lock.release()

    async def test_total_read_timeout_preserves_cache_and_releases_lock(self):
        b = self.bridge
        async def stalled():
            await asyncio.Event().wait()
        b._account = stalled
        with patch("app.codex_account.USAGE_TIMEOUT", .01), patch.object(b, "close", new_callable=AsyncMock) as close:
            with self.assertRaises(CodexAccountError) as caught:
                await b.refresh()
            self.assertEqual(caught.exception.code, "codex_usage_timeout")
            close.assert_awaited_once()
        self.assertFalse(b.operation_lock.locked())
        self.assertEqual(b.view()["windows"][0]["used_percent"], 49)
        self.assertEqual(b.view()["error_code"], "codex_usage_timeout")
        self.assertAlmostEqual(b.next_refresh_at - time.time(), 60, delta=2)

    async def test_dead_reader_is_replaced_even_when_child_is_alive(self):
        b = self.bridge
        b.process = SimpleNamespace(returncode=None)
        b.reader = asyncio.create_task(asyncio.sleep(0))
        await b.reader
        async def close_old():
            b.process = None
            b.reader = None
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://service.test:8080"}, clear=True), \
                patch.object(b, "close", side_effect=close_old) as close, \
                patch("app.codex_account.codex_executable", return_value="trusted-codex"), \
                patch("app.codex_account.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn, \
                patch.object(b, "rpc", new_callable=AsyncMock), patch.object(b, "_write", new_callable=AsyncMock), \
                patch.object(b, "_read", new_callable=AsyncMock):
            await b.start()
            close.assert_awaited_once()
            spawn.assert_awaited_once()
            self.assertEqual(spawn.call_args.kwargs["env"]["CODEX_HOME"], str(b.directory))
            self.assertEqual(spawn.call_args.kwargs["env"]["HTTPS_PROXY"], "http://service.test:8080")
            await b.reader
        b.process = None

    async def test_rpc_timeout_closes_child_and_removes_pending_request(self):
        b = self.bridge
        with patch("app.codex_account.RPC_TIMEOUT", .01), \
                patch.object(b, "_write", new_callable=AsyncMock), patch.object(b, "close", new_callable=AsyncMock) as close:
            with self.assertRaises(CodexAccountError) as caught:
                await b.rpc("account/read", start=False)
            self.assertEqual(caught.exception.code, "codex_connection_error")
            close.assert_awaited_once()
        self.assertEqual(b.pending, {})

    async def test_reader_retains_actionable_error_category(self):
        b = self.bridge
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps({"id": 1, "error": {"code": -32603,
                         "message": "workspace routing discovery timed out"}}).encode() + b"\n")
        reader.feed_eof()
        b.process = SimpleNamespace(stdout=reader, returncode=0)
        future = asyncio.get_running_loop().create_future()
        b.pending[1] = future
        await b._read()
        with self.assertRaises(CodexAccountError) as caught:
            await future
        self.assertEqual(caught.exception.code, "codex_workspace_timeout")
        b.pending.clear()


if __name__ == "__main__":
    unittest.main()
