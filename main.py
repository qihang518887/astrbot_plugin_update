import asyncio
import time
from collections import Counter
from datetime import datetime
from functools import wraps

from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.core.repository import parse_repository_url

from .sources import process_plugin, rank_mirrors, reason

SETTINGS = "auto_update"
LAST_RUN = "last_auto_run"
DEFAULT_INTERVAL = 86400


def admin_tool(func):
    @wraps(func)
    async def guarded(self, event, *args, **kwargs):
        if event is None or event.is_admin() is not True:
            return "仅 AstrBot 管理员可使用插件管理工具。"
        if self._stopped:
            return "管家已停止或重载，请重新请求。"
        try:
            return await func(self, event, *args, **kwargs)
        except Exception as exc:
            self.logger.warning("%s: %s", func.__name__, reason(exc))
            return f"操作失败：{reason(exc)}"

    return filter.llm_tool(name=func.__name__)(guarded)


def local_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


class AdvancedPluginManager(star.Star):
    def __init__(self, context: star.Context) -> None:
        super().__init__(context)
        self._operations = asyncio.Lock()
        self._settings_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._stopped = False
        self._task = None
        self._due = None
        self._interval = DEFAULT_INTERVAL
        self._storage_warning = ""
        self._last_run = ""

    async def initialize(self) -> None:
        try:
            saved = await self.get_kv_data(SETTINGS, None)
            if saved is None:
                await self._save_schedule(True, DEFAULT_INTERVAL)
            else:
                interval, due = saved["interval"], saved["due"]
                if type(interval) is not int or not 900 <= interval <= 31536000:
                    raise ValueError("Invalid interval")
                if due is not None and (
                    type(due) not in (int, float) or not 0 < due <= time.time() + 31536001
                ):
                    raise ValueError("Invalid deadline")
                self._interval, self._due = interval, due
        except Exception as exc:
            # Never silently turn a previously disabled schedule back on.
            self._storage_warning = "无法恢复设置，自动更新已暂停，请检查存储并重新设置。"
            self.logger.warning("%s (%s)", self._storage_warning, type(exc).__name__)
        self._task = asyncio.create_task(self._scheduled_update_loop())

    async def _save_schedule(self, enabled: bool, seconds: int) -> None:
        due = time.time() + seconds if enabled else None
        await self.put_kv_data(SETTINGS, {"interval": seconds, "due": due})
        self._interval, self._due = seconds, due
        self._storage_warning = ""
        self._wake.set()

    @admin_tool
    async def configure_auto_update(
        self, event: AstrMessageEvent, enabled: bool, interval_hours: float
    ) -> str:
        """设置定时自动更新，立即重新计时。仅管理员可用。

        Args:
            enabled(boolean): 是否开启定时自动升级
            interval_hours(number): 检查周期，单位小时，0.25 到 8760
        """
        if type(enabled) is not bool or type(interval_hours) not in (int, float):
            return "参数无效：请提供开关和数字小时数。"
        if not 0.25 <= interval_hours <= 8760:
            return "周期必须在 0.25 到 8760 小时之间。"
        async with self._settings_lock:
            await self._save_schedule(enabled, round(interval_hours * 3600))
        return "设置已保存。" + self._status()

    def _status(self) -> str:
        if not self._task or self._task.done() or self._stopped:
            state = "调度任务未运行"
        elif self._due is None:
            state = "已关闭"
        else:
            state = f"已开启，下次计划：{local_time(self._due)}"
        return f"自动更新{state}，周期 {self._interval / 3600:g} 小时。{self._storage_warning}"

    @admin_tool
    async def get_auto_update_status(self, event: AstrMessageEvent) -> str:
        """查询自动更新开关、周期、下次计划及最近一次定时结果。"""
        status = self._status()
        if self._operations.locked():
            status += " 当前有管理操作进行中。"
        try:
            last = self._last_run or await self.get_kv_data(LAST_RUN, "尚无记录")
        except Exception:
            last = "读取记录失败"
        return f"{status}\n最近一次定时执行：{last}"

    @admin_tool
    async def test_fastest_proxy(self, event: AstrMessageEvent) -> str:
        """并发测试 GitHub 镜像，按延迟从低到高列出可用节点。"""
        ranked = await rank_mirrors()
        if not ranked:
            return "没有可用镜像，后续操作将尝试直连。"
        return "可用镜像（最快在前）：\n" + "\n".join(
            f"{url}：{ms:.0f} ms" for ms, url in ranked
        )

    @admin_tool
    async def update_plugin(self, event: AstrMessageEvent, plugin_name: str) -> str:
        """检查并更新一个已安装插件，仅在仓库版本更高时执行。

        Args:
            plugin_name(string): 已注册的插件名称
        """
        return await self._manual("update", plugin_name)

    @admin_tool
    async def reinstall_plugin(self, event: AstrMessageEvent, plugin_name: str) -> str:
        """按原仓库覆盖重装已安装插件，允许同版本，须明确要求重装。

        Args:
            plugin_name(string): 已注册的插件名称
        """
        return await self._manual("reinstall", plugin_name)

    @admin_tool
    async def reload_plugin(self, event: AstrMessageEvent, plugin_name: str) -> str:
        """重载已安装的指定插件或所有插件。

        Args:
            plugin_name(string): 已注册的插件名称，all 表示全部重载
        """
        return await self._manual("reload", plugin_name)

    @admin_tool
    async def check_plugin_updates(self, event: AstrMessageEvent) -> str:
        """检查已安装插件的仓库版本，列出可更新项目和检查失败项。"""
        return await self._manual("check")

    @admin_tool
    async def update_all_plugins(self, event: AstrMessageEvent) -> str:
        """检查并逐个更新所有有新版本的第三方插件，返回执行摘要。"""
        return await self._manual("update_all")

    async def _manual(self, action: str, name: str = "") -> str:
        if action not in ("check", "update_all") and (
            not isinstance(name, str) or not name.strip()
        ):
            return "必须指定已注册的插件名称。"
        if self._operations.locked():
            return "已有管理操作正在执行，请稍后重试。"
        async with self._operations:
            if action == "reload":
                target = name.strip()
                all_plugins = target.lower() == "all"
                if not all_plugins and not self.context.get_registered_star(target):
                    return "重载失败：未找到该插件。"
                ok, _ = await self.context._star_manager.reload(None if all_plugins else target)
                if not ok:
                    return "重载失败，请查看 AstrBot 插件管理页及日志。"
                return f"{'全部插件' if all_plugins else target} 重载成功。"
            return await self._batch(action, name)

    async def _batch(self, action: str, name: str = "", *, scheduled=False) -> str:
        def stopped() -> bool:
            return self._stopped or (scheduled and self._due is None)

        if name:
            plugin = self.context.get_registered_star(name.strip())
            if plugin is None:
                return "未找到该插件，请使用已注册的插件名称。"
            plugins = [plugin]
        else:
            plugins = [p for p in self.context.get_all_stars() if not p.reserved]
            # A native self-update terminates this instance during installation.
            plugins.sort(key=lambda p: p.star_cls is self)
        counts = Counter()
        details = []
        mirrors = None
        for index, plugin in enumerate(plugins):
            if stopped():
                counts["未执行"] += len(plugins) - index
                break
            if plugin.reserved or not plugin.repo or not plugin.name:
                counts["跳过"] += 1
                details.append(f"跳过 {plugin.name or '未命名'}：保留插件或缺少仓库/名称")
                continue
            try:
                routes = []
                if parse_repository_url(plugin.repo).transport == "archive":
                    if mirrors is None:
                        mirrors = [url for _, url in await rank_mirrors()]
                    routes = mirrors
                label, detail = await process_plugin(
                    self.context, plugin, action, routes, stopped
                )
            except Exception as exc:
                label, detail = "失败", reason(exc)
                self.logger.warning("%s %s: %s", action, plugin.name, detail)
            counts[label] += 1
            if name or label != "无需更新":
                details.append(f"{label} {plugin.name}：{detail}")
        summary = "，".join(f"{key} {value}" for key, value in counts.items())
        return "\n".join([summary or "没有已注册的第三方插件。", *details])

    async def _scheduled_update_loop(self) -> None:
        while not self._stopped:
            self._wake.clear()
            if self._due is None:
                await self._wake.wait()
                continue
            delay = self._due - time.time()
            if delay > 0:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=min(delay, 3600))
                except TimeoutError:
                    pass
                continue
            try:
                async with self._operations:
                    async with self._settings_lock:
                        if self._due is None or self._due > time.time():
                            continue
                        # Advance before self-update so the new instance does not rerun it.
                        await self._save_schedule(True, self._interval)
                    result = await self._batch("update_all", scheduled=True)
            except Exception as exc:
                result = f"定时执行失败：{reason(exc)}"
                self.logger.warning(result)
                if self._due is not None and self._due <= time.time():
                    self._due = time.time() + 300
                    self._storage_warning = "未能保存计划，5 分钟后重试。"
            self._last_run = f"{local_time(time.time())}\n{result}"
            self.logger.info("Scheduled plugin update: %s", result)
            try:
                await self.put_kv_data(LAST_RUN, self._last_run)
            except Exception as exc:
                self.logger.warning("Cannot save update report: %s", reason(exc))

    async def terminate(self) -> None:
        self._stopped = True
        self._wake.set()
        if self._task and self._task is not asyncio.current_task():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
