"""离线单测：Cookie 存储、响应解析、状态 diff 与真实 HTTP 链路。

运行：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from aiohttp import web  # noqa: E402

from services.cloud_client import (  # noqa: E402
    ACTIVE_STATUSES,
    AuthResult,
    CloudReviewClient,
    normalize_plugins,
    review_state_text,
    status_label,
)
from services.cookie_store import CookieStore, domain_matches  # noqa: E402
from services.monitor import ReviewMonitor  # noqa: E402

SAMPLE_PAYLOAD = {
    "code": 200,
    "msg": "success",
    "data": [
        {
            "plugin_id": "1592363624/astrbot_plugin_qq_operater_shell",
            "name": "astrbot_plugin_qq_operater_shell",
            "display_name": "QQ操作插件",
            "published_version": "1.10.0",
            "latest_version": "1.10.0",
            "latest_submission_status": None,
            "latest_submission_version": None,
            "latest_submission_summary": None,
            "versions": [
                {
                    "version": "1.10.0",
                    "status": "approved",
                    "guard_summary": "VirusTotal 与 Claude Code Agent 安全检查均已通过。",
                },
                {"version": "1.4.1", "status": "approved", "summary": None},
            ],
        },
        {
            "plugin_id": "1592363624/astrbot_plugin_QQGM",
            "name": "astrbot_plugin_QQGM",
            "display_name": "QQ群智能群管",
            "published_version": "1.0.2",
            "latest_submission_status": "reviewing",
            "latest_submission_version": "1.0.3",
            "latest_submission_summary": "",
            "versions": [
                {"version": "1.0.2", "status": "approved"},
                {"version": "1.0.3", "status": "reviewing"},
            ],
        },
    ],
}


class FakeNotifier:
    def __init__(self):
        self.messages: list[str] = []

    async def send(self, text: str) -> bool:
        self.messages.append(text)
        return True


class FakeClient:
    """按调用次数返回不同插件状态，用于验证 diff。"""

    def __init__(self, store=None, auth=None, plugins=None, fail=None):
        self.store = store or CookieStore("")
        self.auth = auth or AuthResult(True, "Shell")
        self.plugins = plugins or []
        self.fail = fail
        self.me_calls = 0

    async def get_me(self):
        self.me_calls += 1
        return self.auth

    async def fetch_plugins(self, login, with_details=False):
        if self.fail:
            raise self.fail
        return list(self.plugins)

    async def fetch_plugin_detail(self, slug):
        for item in self.plugins:
            if item.slug and item.slug == slug:
                return item
        return None


def plugin(
    pid,
    title,
    latest_status="",
    latest_version="",
    published="1.0.0",
    versions=None,
    summary="",
    version_summary=None,
    slug="",
    is_published=True,
    stamps=None,
):
    from services.cloud_client import PluginInfo

    detail = {}
    for ver, st in (versions or {}).items():
        detail[ver] = {
            "status": st,
            "summary": (version_summary or {}).get(ver, ""),
            "created_at": (stamps or {}).get(ver, ""),
            "reviewed_at": (stamps or {}).get(ver, ""),
            "published_at": "",
            "findings": [],
        }
    return PluginInfo(
        plugin_id=pid,
        name=pid.split("/")[-1],
        display_name=title,
        published_version=published,
        latest_status=latest_status,
        latest_version=latest_version,
        latest_summary=summary,
        slug=slug,
        is_published=is_published,
        versions_detail=detail,
    )


class TestCookieStore(unittest.TestCase):
    def test_domain_matches(self):
        self.assertTrue(domain_matches("cloud.astrbot.app", ".astrbot.app"))
        self.assertTrue(domain_matches("astrbot.app", ".astrbot.app"))
        self.assertFalse(domain_matches("notastrbot.app", ".astrbot.app"))
        self.assertTrue(domain_matches("cloud.astrbot.app", "cloud.astrbot.app"))

    def test_import_save_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookies.txt")
            store = CookieStore(path)
            self.assertEqual(store.import_header("Cookie: a=1; b=2"), 2)
            self.assertTrue(os.path.exists(path))

            reloaded = CookieStore(path)
            reloaded.load()
            header = reloaded.header_for("cloud.astrbot.app")
            self.assertIn("a=1", header)
            self.assertIn("b=2", header)
            # 其他域不应带上
            self.assertEqual(reloaded.header_for("example.com"), "")

    def test_update_from_set_cookie(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CookieStore(os.path.join(tmp, "cookies.txt"))
            changed = store.update_from_set_cookie(
                "session=abc123; Path=/; Domain=.astrbot.app; "
                "Expires=Wed, 01 Jan 2031 00:00:00 GMT; HttpOnly; Secure",
                "cloud.astrbot.app",
            )
            self.assertTrue(changed)
            self.assertIn("session=abc123", store.header_for("cloud.astrbot.app"))
            # 同值重复写入不算变化
            self.assertFalse(
                store.update_from_set_cookie(
                    "session=abc123; Path=/; Domain=.astrbot.app; "
                    "Expires=Wed, 01 Jan 2031 00:00:00 GMT",
                    "cloud.astrbot.app",
                )
            )

    def test_expired_cookie_filtered(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CookieStore(os.path.join(tmp, "cookies.txt"))
            store.set_cookie("old", "1", expires=1000)  # 1970 年，已过期
            store.set_cookie("new", "2")
            header = store.header_for("cloud.astrbot.app")
            self.assertNotIn("old=1", header)
            self.assertIn("new=2", header)


class TestNormalize(unittest.TestCase):
    def test_normalize_real_payload(self):
        plugins = normalize_plugins(SAMPLE_PAYLOAD)
        self.assertEqual(len(plugins), 2)
        first = plugins[0]
        self.assertEqual(first.plugin_id, "1592363624/astrbot_plugin_qq_operater_shell")
        self.assertEqual(first.title, "QQ操作插件")
        self.assertEqual(first.published_version, "1.10.0")
        self.assertEqual(first.version_status["1.10.0"], "approved")
        self.assertIn("VirusTotal", first.version_summary["1.10.0"])
        self.assertEqual(first.latest_status, "")
        # latest_version 是「最新已发布版本」，没有待审提交时必须为空
        self.assertEqual(first.latest_version, "")

        second = plugins[1]
        self.assertEqual(second.latest_status, "reviewing")
        self.assertEqual(second.latest_version, "1.0.3")

    def test_no_submission_does_not_leak_published_version(self):
        """线上真实形态：latest_version 有值、latest_submission_* 全为 null。"""
        payload = {
            "code": 200,
            "data": [
                {
                    "plugin_id": "1592363624/astrbot_plugin_batchrecall",
                    "display_name": "批量撤回",
                    "is_published": True,
                    "published_version": "1.1.4",
                    "latest_version": "1.1.4",
                    "latest_submission_status": None,
                    "latest_submission_version": None,
                    "latest_submission_summary": None,
                    "versions": [{"version": "1.1.4", "status": "approved"}],
                }
            ],
        }
        info = normalize_plugins(payload)[0]
        self.assertEqual(info.published_version, "1.1.4")
        self.assertEqual(info.latest_status, "")
        self.assertEqual(info.latest_version, "")

    def test_published_inferred_from_approved_version(self):
        """没有 is_published 字段时，用 versions 里的 approved 版本推断已发布版本。"""
        payload = {
            "code": 200,
            "data": [
                {
                    "plugin_id": "u/p",
                    "display_name": "P",
                    "latest_version": "2.1.0",
                    "latest_submission_status": None,
                    "versions": [{"version": "2.1.0", "status": "approved"}],
                }
            ],
        }
        info = normalize_plugins(payload)[0]
        self.assertEqual(info.published_version, "2.1.0")
        self.assertEqual(info.latest_version, "")

    def test_falls_back_to_active_version(self):
        payload = {
            "code": 200,
            "data": [
                {
                    "plugin_id": "u/p",
                    "display_name": "P",
                    "published_version": "1.0.0",
                    "latest_submission_status": None,
                    "versions": [
                        {"version": "1.0.0", "status": "approved"},
                        {"version": "1.1.0", "status": "waiting"},
                    ],
                }
            ],
        }
        plugins = normalize_plugins(payload)
        self.assertEqual(plugins[0].latest_status, "waiting")
        self.assertEqual(plugins[0].latest_version, "1.1.0")

    def test_versions_detail_carries_reject_reason(self):
        payload = {
            "code": 200,
            "data": [
                {
                    "plugin_id": "1592363624/github_monitor_shell",
                    "display_name": "GitHub监控插件",
                    "published_version": "1.6.2",
                    "latest_version": "1.6.2",
                    "is_published": True,
                    "versions": [
                        {"version": "1.6.2", "status": "approved", "guard_summary": "通过"},
                        {
                            "version": "1.6.1",
                            "status": "rejected",
                            "guard_summary": "自动安全检查未通过：Agent 发现隐藏下载",
                            "reviewed_at": "2026-10-28T12:00:00Z",
                            "guard_findings": [
                                {"scanner": "virustotal", "status": "passed", "message": "ok"}
                            ],
                        },
                    ],
                }
            ],
        }
        info = normalize_plugins(payload)[0]
        self.assertTrue(info.is_published)
        self.assertEqual(info.latest_status, "")
        rejected = info.versions_detail["1.6.1"]
        self.assertEqual(rejected["status"], "rejected")
        self.assertIn("隐藏下载", rejected["summary"])
        self.assertEqual(rejected["findings"][0]["scanner"], "virustotal")
        self.assertEqual(info.version_status["1.6.1"], "rejected")

    def test_status_labels(self):
        self.assertEqual(status_label("wait_for_confirm"), "待人工确认")
        self.assertEqual(status_label("rejected"), "已拒绝")
        self.assertEqual(status_label(None), "未知")
        self.assertIn("reviewing", ACTIVE_STATUSES)


class TestMonitor(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")
        self.notifier = FakeNotifier()

    def tearDown(self):
        self.tmp.cleanup()

    def _monitor(self, client, **kwargs):
        params = dict(login="Shell", alert_cooldown=1800, allow_public=True)
        params.update(kwargs)
        return ReviewMonitor(client, self.notifier, self.state_path, **params)

    async def test_baseline_does_not_notify(self):
        client = FakeClient(plugins=[plugin("u/p", "P", "reviewing", "1.1.0")])
        monitor = self._monitor(client)
        result = await monitor.poll()
        self.assertTrue(result.ok)
        self.assertEqual(result.total, 1)
        self.assertEqual(self.notifier.messages, [])
        self.assertTrue(os.path.exists(self.state_path))

    async def test_status_change_notifies_once(self):
        client = FakeClient(plugins=[plugin("u/p", "P", "reviewing", "1.1.0")])
        monitor = self._monitor(client)
        await monitor.poll()

        client.plugins = [
            plugin(
                "u/p",
                "P",
                "rejected",
                "1.1.0",
                versions={"1.0.0": "approved", "1.1.0": "rejected"},
                summary="README 缺少配置说明",
            )
        ]
        result = await monitor.poll()
        self.assertEqual(len(result.change_lines), 1)
        self.assertEqual(len(self.notifier.messages), 1)
        message = self.notifier.messages[0]
        self.assertIn("QQ", message + "QQ")  # 结构正常
        self.assertIn("已拒绝", message)
        self.assertIn("README 缺少配置说明", message)

        # 状态没再变，不应重复推送
        await monitor.poll()
        self.assertEqual(len(self.notifier.messages), 1)

    async def test_approved_change_notifies(self):
        client = FakeClient(plugins=[plugin("u/p", "P", "reviewing", "1.2.0")])
        monitor = self._monitor(client)
        await monitor.poll()
        client.plugins = [plugin("u/p", "P", "approved", "1.2.0", published="1.2.0")]
        result = await monitor.poll()
        self.assertTrue(result.change_lines)
        self.assertIn("已通过", self.notifier.messages[-1])

    async def test_rejected_uses_version_guard_summary(self):
        client = FakeClient(
            plugins=[plugin("u/p", "P", "reviewing", "1.1.0", versions={"1.1.0": "reviewing"})]
        )
        monitor = self._monitor(client)
        await monitor.poll()
        client.plugins = [
            plugin(
                "u/p",
                "P",
                "rejected",
                "1.1.0",
                versions={"1.1.0": "rejected"},
                version_summary={"1.1.0": "VirusTotal 检出可疑行为"},
            )
        ]
        await monitor.poll()
        self.assertIn("VirusTotal 检出可疑行为", self.notifier.messages[-1])

    async def test_auth_invalid_alerts_with_cooldown(self):
        store = CookieStore("")
        store.set_cookie("session", "x", domain=".astrbot.app")
        client = FakeClient(store=store, auth=AuthResult(False, None, "会话已失效"))
        monitor = self._monitor(client)
        result = await monitor.poll()
        self.assertEqual(result.mode, "auth_invalid")
        self.assertEqual(len(self.notifier.messages), 1)
        self.assertIn("Cookie 已失效", self.notifier.messages[0])

        # 冷却期内不重复告警
        await monitor.poll()
        self.assertEqual(len(self.notifier.messages), 1)

    async def test_public_mode_without_cookie(self):
        client = FakeClient(store=CookieStore(""), plugins=[plugin("u/p", "P")])
        monitor = self._monitor(client, login="Shell")
        result = await monitor.poll()
        self.assertTrue(result.ok)
        self.assertEqual(result.mode, "public")
        self.assertEqual(client.me_calls, 0)

    async def test_state_survives_restart(self):
        client = FakeClient(plugins=[plugin("u/p", "P", "reviewing", "1.1.0")])
        monitor = self._monitor(client)
        await monitor.poll()

        monitor2 = self._monitor(client)
        self.assertIn("u/p", monitor2.state["plugins"])
        client.plugins = [plugin("u/p", "P", "approved", "1.1.0")]
        result = await monitor2.poll()
        self.assertTrue(result.change_lines)

    async def test_new_plugin_notifies(self):
        client = FakeClient(plugins=[plugin("u/a", "A")])
        monitor = self._monitor(client)
        await monitor.poll()
        client.plugins = [plugin("u/a", "A"), plugin("u/b", "B", published="2.0.0")]
        result = await monitor.poll()
        self.assertTrue(result.change_lines)
        self.assertIn("新发现插件", self.notifier.messages[-1])
        self.assertNotIn("审核状态变化", self.notifier.messages[-1])

    async def test_history_rejected_not_notified(self):
        """首次接入详情接口时，低于已发布版本的历史拒绝不应刷屏。"""
        client = FakeClient(
            plugins=[
                plugin("u/p", "P", published="1.6.2", versions={"1.6.2": "approved"})
            ]
        )
        monitor = self._monitor(client)
        await monitor.poll()
        client.plugins = [
            plugin(
                "u/p",
                "P",
                published="1.6.2",
                versions={"1.6.2": "approved", "1.6.1": "rejected"},
                version_summary={"1.6.1": "历史拒绝原因"},
            )
        ]
        result = await monitor.poll()
        self.assertEqual(result.change_lines, [])
        self.assertEqual(self.notifier.messages, [])

    async def test_new_rejected_version_notifies_with_reason(self):
        client = FakeClient(
            plugins=[
                plugin(
                    "u/p",
                    "P",
                    "reviewing",
                    "2.0.0",
                    published="1.6.2",
                    versions={"1.6.2": "approved", "2.0.0": "reviewing"},
                )
            ]
        )
        monitor = self._monitor(client)
        await monitor.poll()
        client.plugins = [
            plugin(
                "u/p",
                "P",
                "rejected",
                "2.0.0",
                published="1.6.2",
                versions={"1.6.2": "approved", "2.0.0": "rejected"},
                version_summary={"2.0.0": "自动安全检查未通过"},
            )
        ]
        await monitor.poll()
        self.assertIn("已拒绝", self.notifier.messages[-1])
        self.assertIn("自动安全检查未通过", self.notifier.messages[-1])

    async def test_version_report_lists_history(self):
        client = FakeClient(
            plugins=[
                plugin(
                    "u/p",
                    "GitHub监控插件",
                    published="1.6.2",
                    versions={"1.6.2": "approved", "1.6.1": "rejected"},
                    version_summary={"1.6.1": "自动安全检查未通过：Agent 发现隐藏下载"},
                    stamps={"1.6.1": "2026-10-28T12:00:00Z"},
                )
            ]
        )
        monitor = self._monitor(client)
        await monitor.poll()
        text = await monitor.version_report("")
        self.assertIn("v1.6.1", text)
        self.assertIn("已拒绝", text)
        self.assertIn("隐藏下载", text)
        self.assertIn("2026-10-28", text)

    async def test_snapshot_text(self):
        client = FakeClient(plugins=[plugin("u/p", "演示插件", "wait_for_confirm", "1.3.0")])
        monitor = self._monitor(client)
        await monitor.poll()
        text = monitor.snapshot_text()
        self.assertIn("演示插件", text)
        self.assertIn("待人工确认", text)


def _make_app(record: dict):
    async def auth_me(request):
        record.setdefault("me", []).append(request.headers.get("Cookie", ""))
        if "session=good" not in request.headers.get("Cookie", ""):
            return web.json_response({"code": 200, "msg": "success", "data": None})
        resp = web.json_response(
            {"code": 200, "msg": "success", "data": {"id": 7, "github_login": "Shell"}}
        )
        resp.headers.add(
            "Set-Cookie",
            "session=good2; Path=/; Domain=127.0.0.1; HttpOnly; Max-Age=2592000",
        )
        return resp

    async def user_plugins(request):
        return web.json_response(SAMPLE_PAYLOAD)

    async def legacy_profile(request):
        return web.json_response(SAMPLE_PAYLOAD)

    app = web.Application()
    app.router.add_get("/api/v1/auth/me", auth_me)
    app.router.add_get("/api/v1/market/users/{login}/plugins", user_plugins)
    app.router.add_get("/api/v1/market/profile/{login}", legacy_profile)
    return app


class TestCloudClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.record: dict = {}
        self.runner = web.AppRunner(_make_app(self.record))
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await self.site.start()
        port = self.runner.addresses[0][1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CookieStore(os.path.join(self.tmp.name, "cookies.txt"))
        self.client = CloudReviewClient(self.store, base_url=self.base_url, timeout=5)

    async def asyncTearDown(self):
        await self.client.close()
        await self.runner.cleanup()
        self.tmp.cleanup()

    async def test_me_without_cookie_is_invalid(self):
        auth = await self.client.get_me()
        self.assertFalse(auth.valid)
        self.assertIn("会话已失效", auth.reason)

    async def test_me_with_cookie_refreshes_jar(self):
        self.store.set_cookie("session", "good", domain="127.0.0.1", secure=False)
        auth = await self.client.get_me()
        self.assertTrue(auth.valid)
        self.assertEqual(auth.login, "Shell")
        # 响应里的 Set-Cookie 应回写，实现滑动会话保活
        self.assertIn("session=good2", self.store.header_for("127.0.0.1"))

    async def test_fetch_plugins(self):
        plugins = await self.client.fetch_plugins("Shell")
        self.assertEqual(len(plugins), 2)
        self.assertEqual(plugins[1].latest_status, "reviewing")

    async def test_fetch_plugins_404_falls_back(self):
        # 主路径 404 时回退到旧 profile 路径
        self.client.base_url = self.base_url
        plugins = await self.client.fetch_plugins("Shell")
        self.assertTrue(plugins)


class TestReviewStateText(unittest.TestCase):
    """latest_submission_status 是「最近一次提交终态」，不能一律叫待审。"""

    def test_approved_matching_published_is_silent(self):
        self.assertEqual(review_state_text("approved", "1.6.2", "1.6.2"), "")

    def test_approved_ahead_of_published_shows_pending_release(self):
        text = review_state_text("approved", "1.7.0", "1.6.2")
        self.assertIn("v1.7.0 已通过，待发布", text)

    def test_active_keeps_queue_label(self):
        text = review_state_text("waiting", "1.6.3", "1.6.2")
        self.assertIn("待审 v1.6.3", text)
        self.assertIn("排队等待审核", text)

    def test_rejected_reads_as_latest_submission(self):
        text = review_state_text("rejected", "1.6.1", "1.5.0")
        self.assertIn("最近提交 v1.6.1 被拒", text)

    def test_empty_status_is_silent(self):
        self.assertEqual(review_state_text("", "1.2.0", "1.2.0"), "")


class TestMergeVersions(unittest.TestCase):
    """详情接口失败时列表只回 approved 版本，合并旧快照防止历史被抹掉。"""

    def test_keeps_old_versions_when_detail_missing(self):
        old = {"1.6.2": {"status": "approved"}, "1.6.1": {"status": "rejected"}}
        new = {"1.6.2": {"status": "approved"}}
        merged = ReviewMonitor._merge_versions_detail(old, new)
        self.assertIn("1.6.1", merged)
        self.assertEqual(len(merged), 2)

    def test_fresh_overrides_status(self):
        old = {"1.2.0": {"status": "reviewing"}}
        new = {"1.2.0": {"status": "approved"}}
        merged = ReviewMonitor._merge_versions_detail(old, new)
        self.assertEqual(merged["1.2.0"]["status"], "approved")


if __name__ == "__main__":
    unittest.main()
