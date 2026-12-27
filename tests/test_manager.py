"""Offline contract tests. Load the real AstrBot repository and version helpers."""

import asyncio
import importlib.util
import logging
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from zipfile import BadZipFile

import docstring_parser
import httpx

ROOT = Path(__file__).resolve().parents[1]
CORE = Path(os.getenv("ASTRBOT_ROOT", ROOT.parent / "AstrBot")) / "astrbot/core"
ADMIN = NS(is_admin=lambda: True)
TOOLS = {}


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def llm_tool(name):
    def register(fn):
        TOOLS[name] = docstring_parser.parse(fn.__doc__).params
        return fn

    return register


class Star:
    def __init__(self, context):
        self.context = context
        self.logger = Mock(spec=logging.Logger)

    async def get_kv_data(self, key, default):
        return self.context.store.get(key, default)

    async def put_kv_data(self, key, value):
        self.context.store[key] = value


with patch.dict(sys.modules):
    load("astrbot.core.repository", CORE / "repository.py")
    load("astrbot.core.utils.version_comparator", CORE / "utils/version_comparator.py")
    sys.modules["astrbot.api"] = NS(star=NS(Star=Star, Context=object))
    sys.modules["astrbot.api.event"] = NS(AstrMessageEvent=object, filter=NS(llm_tool=llm_tool))
    sys.modules["manager_test"] = NS(__path__=[str(ROOT)])
    sources = load("manager_test.sources", ROOT / "sources.py")
    main = load("manager_test.main", ROOT / "main.py")


def plugin(name, version="1.0"):
    return NS(name=name, repo=f"https://github.com/org/{name}", version=version,
              reserved=False, star_cls=None, initialized=True, activated=True)


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugins = {"demo": plugin("demo")}
        self.manager = NS(
            inspect_plugin_repository=AsyncMock(return_value={"name": "demo", "version": "2.0"}),
            update_plugin=AsyncMock(side_effect=self.install),
            reload=AsyncMock(return_value=(True, None)),
        )
        self.context = NS(store={}, _star_manager=self.manager,
                          get_registered_star=self.plugins.get,
                          get_all_stars=lambda: list(self.plugins.values()))
        self.rank = self.enterContext(patch.object(main, "rank_mirrors", return_value=[]))
        self.app = await self.start()

    async def start(self):
        app = main.AdvancedPluginManager(self.context)
        await app.initialize()
        self.addAsyncCleanup(app.terminate)
        return app

    async def install(self, name, proxy):
        self.plugins[name] = plugin(name, "2.0")

    async def test_tool_schema_and_admin_gate(self):
        self.assertEqual(len(TOOLS), 8)
        self.assertEqual([(p.arg_name, p.type_name) for p in TOOLS["configure_auto_update"]],
                         [("enabled", "boolean"), ("interval_hours", "number")])
        for name in TOOLS:
            for event in (None, NS(is_admin=lambda: False)):
                self.assertIn("仅 AstrBot 管理员", await getattr(self.app, name)(event))
        self.rank.assert_not_called()

    async def test_settings_retime_and_survive_reload(self):
        await asyncio.sleep(0)
        await self.app.configure_auto_update(ADMIN, True, 0.5)
        due = self.app._due
        self.assertAlmostEqual(due - time.time(), 1800, delta=2)
        await self.app.terminate()
        restored = await self.start()
        self.assertEqual(restored._due, due)
        await restored.configure_auto_update(ADMIN, False, 1)
        await restored.terminate()
        off = await self.start()
        self.assertIn("已关闭", await off.get_auto_update_status(ADMIN))
        self.assertEqual(off._interval, 3600)

    async def test_invalid_settings_and_failed_save(self):
        due = self.app._due
        for value in [0, -1, True, "2", float("nan"), float("inf"), 99999]:
            await self.app.configure_auto_update(ADMIN, True, value)
        self.app.put_kv_data = AsyncMock(side_effect=OSError("sensitive"))
        reply = await self.app.configure_auto_update(ADMIN, False, 1)
        self.assertIn("失败", reply)
        self.assertNotIn("sensitive", reply)
        self.assertEqual(self.app._due, due)
        self.context.store[main.SETTINGS] = {"interval": 0, "due": 0}
        broken = await self.start()
        self.assertIn("暂停", await broken.get_auto_update_status(ADMIN))
        self.assertIsNone(broken._due)

    async def test_scheduler_wakes_after_failure_and_stops_cleanly(self):
        reported = asyncio.Event()
        save = self.app.put_kv_data

        async def record(key, value):
            await save(key, value)
            if key == main.LAST_RUN:
                reported.set()

        self.app.put_kv_data = record
        self.app._batch = AsyncMock(side_effect=[TimeoutError(), "第二次正常"])
        for expected in ["超时", "第二次正常"]:
            reported.clear()
            self.app._due = time.time() - 1
            self.app._wake.set()
            await asyncio.wait_for(reported.wait(), timeout=1)
            self.assertIn(expected, self.context.store[main.LAST_RUN])
            self.assertFalse(self.app._task.done())
        await self.app.terminate()
        self.assertTrue(self.app._task.done())

    async def test_reload_false_and_blank_names_do_not_change_anything(self):
        self.manager.reload.return_value = (False, "private error")
        for target in ["demo", "all"]:
            reply = await self.app.reload_plugin(ADMIN, target)
            self.assertIn("失败", reply)
            self.assertNotIn("private", reply)
        for target in ["", None, "  ", "unknown"]:
            await self.app.update_plugin(ADMIN, target)
            await self.app.reinstall_plugin(ADMIN, target)
        self.rank.assert_not_called()
        self.manager.update_plugin.assert_not_called()

    async def test_same_version_only_reinstall_and_no_double_reload(self):
        self.plugins["demo"].version = "v2.0.0"
        self.assertIn("无需更新", await self.app.update_plugin(ADMIN, "demo"))
        self.manager.update_plugin.assert_not_called()
        self.assertIn("已重装", await self.app.reinstall_plugin(ADMIN, "demo"))
        self.manager.update_plugin.assert_awaited_once_with("demo", proxy="")
        self.manager.reload.assert_not_called()

    async def test_bad_source_or_invalid_version_never_installs(self):
        for info in [{"name": "other", "version": "3"}, {"name": "demo", "version": "latest"}]:
            self.manager.inspect_plugin_repository.return_value = info
            self.assertIn("失败", await self.app.update_plugin(ADMIN, "demo"))
        self.manager.update_plugin.assert_not_called()

    async def test_network_fallback_and_post_install_verification(self):
        self.rank.return_value = [(10, "mirror1"), (50, "mirror2")]
        self.manager.inspect_plugin_repository.side_effect = [
            TimeoutError(), {"name": "demo", "version": "2"}, {"name": "demo", "version": "2"}]
        self.manager.update_plugin.side_effect = [httpx.ConnectError("network"), None]
        reply = await self.app.update_all_plugins(ADMIN)
        self.assertIn("不一致", reply)
        self.assertEqual([c.kwargs["proxy"] for c in self.manager.update_plugin.await_args_list],
                         ["mirror2", ""])

    async def test_non_network_failure_is_not_retried(self):
        self.rank.return_value = [(10, "mirror1")]
        self.manager.update_plugin.side_effect = RuntimeError("private info")
        reply = await self.app.update_all_plugins(ADMIN)
        self.assertIn("失败", reply)
        self.assertNotIn("private info", reply)
        self.manager.update_plugin.assert_awaited_once()

    async def test_archive_error_falls_back_but_validation_does_not(self):
        self.rank.return_value = [(10, "mirror1")]

        async def download(name, proxy):
            if proxy:
                raise ValueError("invalid archive") from BadZipFile()
            await self.install(name, proxy)

        self.manager.update_plugin.side_effect = download
        self.assertIn("已更新", await self.app.update_plugin(ADMIN, "demo"))
        self.assertEqual(self.manager.update_plugin.await_count, 2)
        self.manager.update_plugin.reset_mock()
        self.manager.update_plugin.side_effect = ValueError("compatibility")
        self.assertIn("失败", await self.app.reinstall_plugin(ADMIN, "demo"))
        self.manager.update_plugin.assert_awaited_once()

    async def test_reinstall_does_not_downgrade(self):
        self.plugins["demo"].version = "3.0"
        self.assertIn("阻止降级", await self.app.reinstall_plugin(ADMIN, "demo"))
        self.manager.update_plugin.assert_not_called()

    async def test_disable_while_checking_stops_before_install(self):
        async def inspect(repo, proxy):
            await self.app.configure_auto_update(ADMIN, False, 24)
            return {"name": "demo", "version": "2"}

        self.manager.inspect_plugin_repository.side_effect = inspect
        reply = await self.app._batch("update_all", scheduled=True)
        self.assertIn("未执行", reply)
        self.manager.update_plugin.assert_not_called()

    async def test_overdue_schedule_resumes_once(self):
        await self.app.terminate()
        self.context.store[main.SETTINGS] = {"interval": 3600, "due": time.time() - 7200}
        resumed = await self.start()
        await asyncio.sleep(0)
        self.manager.update_plugin.assert_awaited_once()
        self.assertAlmostEqual(resumed._due - time.time(), 3600, delta=2)
        self.assertIn("已更新", await resumed.get_auto_update_status(ADMIN))

    async def test_registry_change_during_inspection_aborts_update(self):
        async def inspect(repo, proxy):
            self.plugins["demo"] = plugin("demo", "3.0")
            return {"name": "demo", "version": "2"}

        self.manager.inspect_plugin_repository.side_effect = inspect
        self.assertIn("已变化", await self.app.update_all_plugins(ADMIN))
        self.manager.update_plugin.assert_not_called()

    async def test_batch_isolation_and_self_termination(self):
        self.plugins["demo"].star_cls = self.app
        self.plugins.update(bad=plugin("bad"), good=plugin("good"), core=plugin("core"))
        self.plugins["core"].reserved = True

        async def inspect(repo, proxy):
            if repo.endswith("bad"):
                raise TimeoutError()
            return {"name": repo.split("/")[-1], "version": "2"}

        async def update(name, proxy):
            if name == "demo":
                await self.app.terminate()
            await self.install(name, proxy)

        self.manager.inspect_plugin_repository.side_effect = inspect
        self.manager.update_plugin.side_effect = update
        self.app._due = time.time() - 1
        self.app._wake.set()
        await asyncio.wait_for(self.app._task, timeout=1)
        result = self.context.store[main.LAST_RUN]
        self.assertIn("失败 1", result)
        self.assertIn("已更新 2", result)
        self.assertEqual([c.args[0] for c in self.manager.update_plugin.await_args_list],
                         ["good", "demo"])
        self.assertGreater(self.context.store[main.SETTINGS]["due"], time.time())

    async def test_no_concurrent_update(self):
        async with self.app._operations:
            self.assertIn("稍后重试", await self.app.update_all_plugins(ADMIN))
        self.manager.update_plugin.assert_not_called()

    async def test_git_transport_skips_mirrors(self):
        self.plugins["demo"].repo = "https://git.example.org/org/demo"
        self.assertIn("可更新", await self.app.check_plugin_updates(ADMIN))
        self.rank.assert_not_called()
        self.manager.update_plugin.assert_not_called()

    async def test_probe_rejects_html_and_http_errors(self):
        for code, body, valid in [(200, "3.12\n", True), (200, "<html>", False), (403, "3.12", False)]:
            transport = httpx.MockTransport(lambda req: httpx.Response(code, text=body))
            async with httpx.AsyncClient(transport=transport) as client:
                result = await sources._probe(client, "https://example.org")
                self.assertEqual(result is not None, valid)
