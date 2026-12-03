"""AstrBot Cloud 插件审核状态监控。

监控对象：cloud.astrbot.app 账号名下所有插件的审核状态、下载量、点赞与星标（GitHub Star）。
核心链路：持久 CookieJar → 每轮 /auth/me 保活 → 拉插件列表 → 快照 diff → QQ 推送。
"""

from __future__ import annotations

import asyncio
import os

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.star import StarTools

from .services.cloud_client import (
    CloudApiError,
    CloudReviewClient,
    review_state_text,
)
from .services.cookie_store import CookieStore
from .services.monitor import ReviewMonitor
from .services.notifier import QQNotifier, split_text

PLUGIN_DATA_KEY = "astrbot_plugin_cloud_review_monitor"
COMMAND_TOKENS = ("审核Cookie", "review_cookie", "审核cookie")
VERSION_TOKENS = ("审核版本", "review_versions", "review_version")


class AstrBotCloudReviewMonitor(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        self.data_dir = str(StarTools.get_data_dir(PLUGIN_DATA_KEY))

        # ---- Cookie 持久化 ----
        self.store = CookieStore(os.path.join(self.data_dir, "cookies.txt"))
        self.store.load()
        cfg_cookie = str(self.config.get("cookie", "") or "").strip()
        # 只在本地还没有 Cookie 时用配置兜底，避免旧配置覆盖轮询刷新的会话
        if cfg_cookie and not self.store.has_cookies():
            imported = self.store.import_header(cfg_cookie)
            logger.info(f"已从配置导入 {imported} 个 Cookie")

        # ---- 客户端 / 推送 / 监控 ----
        self.client = CloudReviewClient(
            self.store,
            base_url=str(self.config.get("base_url", "") or "").strip() or "https://cloud.astrbot.app",
            timeout=float(self.config.get("request_timeout", 20) or 20),
        )
        self.notifier = QQNotifier(
            context,
            group_targets=self.config.get("group_targets") or [],
            private_targets=self.config.get("private_targets") or [],
            platform_id=str(self.config.get("platform_id", "") or ""),
            max_len=int(self.config.get("message_max_length", 1500) or 1500),
        )
        self.monitor = ReviewMonitor(
            self.client,
            self.notifier,
            state_path=os.path.join(self.data_dir, "state.json"),
            notify_baseline=bool(self.config.get("notify_baseline", False)),
            alert_cooldown=int(self.config.get("alert_cooldown_minutes", 30) or 30) * 60,
            email=str(self.config.get("email", "") or ""),
            password=str(self.config.get("password", "") or ""),
            fetch_details=bool(self.config.get("fetch_version_detail", True)),
            notify_downloads=bool(self.config.get("notify_downloads", True)),
            notify_likes=bool(self.config.get("notify_likes", True)),
            notify_stars=bool(self.config.get("notify_stars", True)),
            metrics_min_delta=int(self.config.get("metrics_min_delta", 1) or 1),
        )
        self.interval_minutes = max(1, int(self.config.get("check_interval", 10) or 10))
        self._task: asyncio.Task | None = None

    # ---------------- 生命周期 ----------------
    @filter.on_astrbot_loaded()
    async def _start_monitor(self):
        if self._task and not self._task.done():
            return
        if not self.store.has_cookies():
            logger.warning(
                "审核监控没有 Cookie：公开视角已禁用，轮询会跳过并提示导入。"
                "请发送 /审核Cookie <Cookie> 或配置 email/password 自动登录。"
            )
        self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        try:
            await asyncio.sleep(8)
            while True:
                try:
                    result = await self.monitor.poll()
                    if not result.ok and result.mode == "error":
                        logger.warning(f"审核轮询失败: {result.error}")
                    else:
                        logger.info(
                            f"审核轮询完成：{result.total} 个插件，{len(result.change_lines)} 项变化"
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error(f"审核轮询异常: {exc}", exc_info=True)
                await asyncio.sleep(self.interval_minutes * 60)
        except asyncio.CancelledError:
            pass

    async def terminate(self):
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        await self.client.close()

    # ---------------- 指令 ----------------
    @filter.command("审核检查", alias={"review_check", "审核检查一下"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_check(self, event: AstrMessageEvent):
        """立即拉取一次审核状态。"""
        yield event.plain_result("⏳ 正在检查 AstrBot Cloud 审核状态…")
        try:
            result = await self.monitor.poll()
        except Exception as exc:
            logger.error(f"手动检查失败: {exc}", exc_info=True)
            yield event.plain_result(f"❌ 检查失败：{exc}")
            return

        if result.mode == "auth_invalid":
            yield event.plain_result(f"⚠️ Cookie 已失效：{result.error}")
            return
        if not result.ok:
            yield event.plain_result(f"❌ 检查失败：{result.error}")
            return

        if result.change_lines:
            yield event.plain_result(
                f"✅ 检查完成（Cookie 会话，{result.total} 个插件），"
                f"发现 {len(result.change_lines)} 项变化，已推送。"
            )
            yield event.plain_result(result.message)
        else:
            yield event.plain_result(
                f"✅ 检查完成（Cookie 会话，{result.total} 个插件），没有状态变化。"
                "\n发送 /审核状态 查看当前快照。"
            )

    @filter.command("审核状态", alias={"review_status"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_status(self, event: AstrMessageEvent):
        yield event.plain_result(self.monitor.snapshot_text())

    @filter.command("审核插件", alias={"review_plugins"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_plugins(self, event: AstrMessageEvent):
        if not self.store.has_cookies():
            yield event.plain_result(
                "❌ 没有有效 Cookie，无法查询。公开视角数据不可信，已禁用。\n"
                "请发送 /审核Cookie <Cookie>，或配置 email/password 自动登录。"
            )
            return
        login = str(self.monitor.state.get("login") or "")
        try:
            plugins = await self.client.fetch_plugins(login)
        except CloudApiError as exc:
            yield event.plain_result(f"❌ 获取插件列表失败：{exc}")
            return
        if not plugins:
            yield event.plain_result(f"账号 {login or ''} 名下没有插件。")
            return
        lines = [f"📦 {login or '账号'} 名下 {len(plugins)} 个插件"]
        for plugin in plugins:
            line = f"• {plugin.title}（{plugin.plugin_id}）已发布 v{plugin.published_version or '无'}"
            if (
                plugin.downloads is not None
                or plugin.likes is not None
                or plugin.stars is not None
            ):
                line += (
                    f"｜⬇️ {plugin.downloads or 0} · ❤️ {plugin.likes or 0}"
                    f" · ⭐ {plugin.stars or 0}"
                )
            if not plugin.is_published:
                line += "（已隐藏）"
            # 单一文案来源：只有真在流程中才叫「待审」，已通过的提交不再重复
            phrase = review_state_text(
                plugin.latest_status, plugin.latest_version, plugin.published_version
            )
            if phrase:
                line += f"\n   {phrase}"
            lines.append(line)
        yield event.plain_result("\n".join(lines))

    @filter.command("审核版本", alias={"review_versions", "review_version"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_versions(self, event: AstrMessageEvent):
        """查看插件全部版本状态与拒绝原因。"""
        raw = (event.message_str or "").strip()
        keyword = ""
        for token in VERSION_TOKENS:
            if token in raw:
                keyword = raw.split(token, 1)[1].strip()
                break
        report = await self.monitor.version_report(keyword)
        for chunk in split_text(report, self.notifier.max_len):
            yield event.plain_result(chunk)

    @filter.command("审核Cookie", alias={"review_cookie"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_cookie(self, event: AstrMessageEvent):
        raw = (event.message_str or "").strip()
        cookie = raw
        for token in COMMAND_TOKENS:
            if token in raw:
                cookie = raw.split(token, 1)[1].strip()
                break
        if not cookie:
            yield event.plain_result(
                "用法：/审核Cookie <浏览器复制的 Cookie>\n"
                "Cookie 只写入插件数据目录 cookies.txt，不会入库、不会回显。"
            )
            return
        count = self.store.import_header(cookie)
        if not count:
            yield event.plain_result("❌ 没解析到有效 Cookie，请确认复制的是 a=b; c=d 格式。")
            return
        auth = await self.client.get_me()
        if auth.valid:
            yield event.plain_result(
                f"✅ 已保存 {count} 个 Cookie，会话有效（login={auth.login or '未知'}）。"
            )
        else:
            yield event.plain_result(
                f"⚠️ 已保存 {count} 个 Cookie，但会话校验失败：{auth.reason}\n"
                "请重新从 cloud.astrbot.app 复制最新 Cookie 再试。"
            )

    @filter.command("审核清理Cookie", alias={"review_cookie_clear"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_cookie_clear(self, event: AstrMessageEvent):
        self.store.clear()
        self.monitor.state["auth_invalid"] = False
        self.monitor._save_state()
        yield event.plain_result("🧹 已清除本地 Cookie 与失效标记。")

    @filter.command("审核登录", alias={"review_relogin"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_relogin(self, event: AstrMessageEvent):
        email = str(self.config.get("email", "") or "").strip()
        password = str(self.config.get("password", "") or "")
        if not email or not password:
            yield event.plain_result(
                "未配置邮箱密码。OAuth 账号请改用 /审核Cookie 导入；"
                "邮箱密码账号可在插件配置里填写 email/password 后重试。"
            )
            return
        result = await self.client.login_with_password(email, password)
        if result.valid:
            yield event.plain_result(f"✅ 重新登录成功（login={result.login or '未知'}），Cookie 已更新。")
        else:
            yield event.plain_result(f"❌ 重新登录失败：{result.reason}")

    @filter.command("审核测试", alias={"review_test"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_test(self, event: AstrMessageEvent):
        if not self.notifier.has_targets:
            yield event.plain_result("未配置 group_targets / private_targets，无法推送。")
            return
        ok = await self.notifier.send("🔔 AstrBot 审核监控推送测试成功。")
        yield event.plain_result("✅ 已发送测试消息。" if ok else "❌ 推送失败，请检查平台与目标配置。")
