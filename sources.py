"""Select GitHub mirrors and keep repository failures local to one plugin."""

import asyncio
import re
import time
from collections.abc import Callable
from zipfile import BadZipFile

import httpx
from astrbot.core.repository import GitHubRepository
from astrbot.core.utils.version_comparator import VersionComparator

MIRRORS = (
    "https://edgeone.gh-proxy.com",
    "https://hk.gh-proxy.com",
    "https://gh-proxy.com",
    "https://gh.dpik.top",
)
PROBE = GitHubRepository("AstrBotDevs", "AstrBot").raw_file_url(".python-version")
VERSION = re.compile(
    r"v?\d+(?:\.\d+)*(?:-[a-z0-9.-]+)?(?:\+[a-z0-9.-]+)?", re.ASCII | re.I
)


class UpdateError(Exception):
    """A diagnostic safe to show without forwarding raw exceptions to the LLM."""


def reason(exc: Exception) -> str:
    if isinstance(exc, UpdateError):
        return str(exc)
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "连接超时"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return "网络请求失败"
    if isinstance(exc, BadZipFile) or isinstance(exc.__cause__, BadZipFile):
        return "下载的压缩包无效"
    if isinstance(exc, ValueError):
        return "仓库、元数据或兼容性校验失败"
    return f"{type(exc).__name__}，请查看 AstrBot 日志"


async def _probe(client: httpx.AsyncClient, mirror: str) -> tuple[float, str] | None:
    start = time.monotonic()
    try:
        async with asyncio.timeout(5):
            async with client.stream("GET", f"{mirror}/{PROBE}") as response:
                if response.status_code != 200:
                    return None
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 64:
                        return None
                if not re.fullmatch(rb"3\.\d+(?:\.\d+)?", body.strip()):
                    return None
                return (time.monotonic() - start) * 1000, mirror
    except (TimeoutError, httpx.HTTPError):
        return None


async def rank_mirrors() -> list[tuple[float, str]]:
    async with httpx.AsyncClient(follow_redirects=True, timeout=5) as client:
        results = await asyncio.gather(*(_probe(client, m) for m in MIRRORS))
    return sorted(result for result in results if result is not None)


def version(value: object) -> str:
    text = str(value).strip()
    # The native comparator treats malformed input as an empty version.
    if not VERSION.fullmatch(text):
        raise UpdateError("缺少有效版本号")
    return text


async def process_plugin(
    context, plugin, action: str, mirrors: list[str], stopped: Callable[[], bool]
) -> tuple[str, str]:
    """Check each fallback source again before allowing it to supply an update."""
    manager = context._star_manager
    name = plugin.name
    old = version(plugin.version)
    for proxy in [*mirrors, ""]:
        if stopped():
            return "未执行", "任务已停止"
        try:
            info = await manager.inspect_plugin_repository(plugin.repo, proxy=proxy)
            if info["name"] != name:
                raise UpdateError("仓库插件名称不匹配")
            remote = version(info["version"])
        except Exception:
            if proxy:
                continue
            raise
        route = proxy or "直连"
        comparison = VersionComparator.compare_version(old, remote)
        if action == "reinstall" and comparison > 0:
            if proxy:
                continue
            raise UpdateError(f"仓库版本 {remote} 低于本地 {old}，已阻止降级")
        if action != "reinstall" and comparison >= 0:
            return "无需更新", f"{old}（仓库 {remote}）"
        if action == "check":
            return "可更新", f"{old} → {remote}"
        if stopped():
            return "未执行", "任务已停止"
        if context.get_registered_star(name) is not plugin:
            raise UpdateError("检查期间插件已变化，请重新检查")
        try:
            # Native update validates the installed identity, loads and rolls back.
            await manager.update_plugin(name, proxy=proxy)
        except (httpx.HTTPError, BadZipFile, TimeoutError, ValueError) as exc:
            # AstrBot wraps a malformed ZIP in ValueError, as distinct from
            # ordinary validation failures which must not trigger a reinstall.
            if isinstance(exc, ValueError) and not isinstance(exc.__cause__, BadZipFile):
                raise
            if proxy and not stopped() and context.get_registered_star(name) is plugin:
                continue
            raise
        installed = context.get_registered_star(name)
        if not installed or (installed.activated and not installed.initialized):
            raise UpdateError("已执行安装，但未确认插件加载成功，请检查控制台")
        actual = version(installed.version)
        if VersionComparator.compare_version(actual, remote) != 0:
            raise UpdateError(f"安装后为 {actual}，与检查版本 {remote} 不一致，请核查")
        label = "已重装" if action == "reinstall" else "已更新"
        return label, f"{old} → {actual}（{route}）"
