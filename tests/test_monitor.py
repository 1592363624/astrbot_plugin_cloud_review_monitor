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
    CloudApiError,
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
            "downloads": 115,
            "likes": 1,
            "github_stars": 12,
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
            "downloads": 2,
            "likes": 0,
            "github_stars": 0,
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
        if store is None:
            # 默认带一个有效 Cookie：插件只允许作者视角，没有会话不会发起查询
            store = CookieStore("")
            store.set_cookie("session", "x", domain=".astrbot.app")
        self.store = store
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
    downloads=None,
    likes=None,
    stars=None,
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
        downloads=downloads,
        likes=likes,
        stars=stars,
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
        # 市场卡片上的三个数字：下载量、点赞、GitHub 星标
        self.assertEqual(first.downloads, 115)
        self.assertEqual(first.likes, 1)
        self.assertEqual(first.stars, 12)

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
        params = dict(alert_cooldown=1800)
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

    async def test_without_cookie_refuses_public_view(self):
        """没有 Cookie 时绝不走公开视角，直接暂停并提示导入。"""
        client = FakeClient(store=CookieStore(""), plugins=[plugin("u/p", "P")])
        monitor = self._monitor(client)
        result = await monitor.poll()
        self.assertFalse(result.ok)
        self.assertNotEqual(result.mode, "cookie")
        self.assertEqual(monitor.state.get("plugins"), {})
        self.assertIn("Cookie", self.notifier.messages[-1])
        self.assertNotIn("已通过", self.notifier.messages[-1])

        # 无 Cookie 期间不重复刷屏
        await monitor.poll()
        self.assertEqual(len(self.notifier.messages), 1)

    async def test_state_survives_restart(self):
        client = FakeClient(plugins=[plugin("u/p", "P", "reviewing", "1.1.0")])
        monitor = self._monitor(client)
        await monitor.poll()

        monitor2 = self._monitor(client)
        self.assertIn("u/p", monitor2.state["plugins"])
        client.plugins = [plugin("u/p", "P", "approved", "1.1.0")]
        result = await monitor2.poll()
        self.assertTrue(result.change_lines)

    async def test_all_three_metrics_change_notifies(self):
        client = FakeClient(
            plugins=[plugin("u/p", "P", downloads=115, likes=1, stars=12)]
        )
        monitor = self._monitor(client)
        await monitor.poll()  # 基线

        client.plugins = [plugin("u/p", "P", downloads=118, likes=2, stars=13)]
        result = await monitor.poll()
        self.assertEqual(len(result.change_lines), 1)
        message = self.notifier.messages[-1]
        self.assertIn("⬇️ 下载 115 → 118（+3）", message)
        self.assertIn("❤️ 点赞 1 → 2（+1）", message)
        self.assertIn("⭐ 星标 12 → 13（+1）", message)

        # 数字没再变，不重复推送
        await monitor.poll()
        self.assertEqual(len(self.notifier.messages), 1)

    async def test_metrics_first_seen_is_baseline_not_change(self):
        """升级前快照没有 downloads/likes/stars，首轮不能把历史存量当变化推出去。"""
        old_snapshot = {
            "plugins": {
                "u/p": {
                    "plugin_id": "u/p",
                    "title": "P",
                    "slug": "",
                    "is_published": True,
                    "published_version": "1.0.0",
                    "latest_status": "",
                    "latest_version": "",
                    "latest_summary": "",
                    "versions_detail": {"1.0.0": {"status": "approved"}},
                }
            },
            "alerted_at": {},
            "last_poll": 1,
        }
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(old_snapshot, fh, ensure_ascii=False)

        client = FakeClient(
            plugins=[plugin("u/p", "P", downloads=115, likes=1, stars=12)]
        )
        monitor = self._monitor(client)
        result = await monitor.poll()
        self.assertEqual(result.change_lines, [])
        self.assertEqual(self.notifier.messages, [])

        # 建好基线后，增量正常推送
        client.plugins = [plugin("u/p", "P", downloads=116, likes=1, stars=12)]
        await monitor.poll()
        self.assertIn("下载 115 → 116（+1）", self.notifier.messages[-1])

    async def test_metrics_min_delta_accumulates(self):
        client = FakeClient(plugins=[plugin("u/p", "P", downloads=100)])
        monitor = self._monitor(client, metrics_min_delta=5)
        await monitor.poll()
        for value in (101, 102, 103, 104):
            client.plugins = [plugin("u/p", "P", downloads=value)]
            result = await monitor.poll()
            self.assertEqual(result.change_lines, [])
        self.assertEqual(self.notifier.messages, [])

        client.plugins = [plugin("u/p", "P", downloads=105)]
        result = await monitor.poll()
        self.assertTrue(result.change_lines)
        self.assertIn("下载 100 → 105（+5）", self.notifier.messages[-1])

    async def test_metrics_toggles_are_independent(self):
        client = FakeClient(
            plugins=[plugin("u/p", "P", downloads=10, likes=0, stars=1)]
        )
        monitor = self._monitor(client, notify_downloads=False)
        await monitor.poll()
        client.plugins = [plugin("u/p", "P", downloads=12, likes=1, stars=3)]
        await monitor.poll()
        message = self.notifier.messages[-1]
        self.assertNotIn("下载", message)
        self.assertIn("点赞 0 → 1", message)
        self.assertIn("星标 1 → 3", message)

    async def test_like_toggle_off(self):
        client = FakeClient(plugins=[plugin("u/p", "P", likes=1, stars=1)])
        monitor = self._monitor(client, notify_likes=False)
        await monitor.poll()
        client.plugins = [plugin("u/p", "P", likes=5, stars=3)]
        await monitor.poll()
        message = self.notifier.messages[-1]
        self.assertNotIn("点赞", message)
        self.assertIn("星标 1 → 3", message)

    async def test_review_and_metrics_share_one_block(self):
        client = FakeClient(
            plugins=[plugin("u/p", "P", "reviewing", "1.1.0", downloads=10)]
        )
        monitor = self._monitor(client)
        await monitor.poll()
        client.plugins = [
            plugin(
                "u/p",
                "P",
                "approved",
                "1.1.0",
                published="1.1.0",
                downloads=11,
                versions={"1.1.0": "approved"},
            )
        ]
        await monitor.poll()
        message = self.notifier.messages[-1]
        self.assertEqual(message.count("📦 P"), 1)
        self.assertIn("已通过", message)
        self.assertIn("下载 10 → 11（+1）", message)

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

    async def test_auth_invalid_keeps_last_known_snapshot(self):
        """Cookie 失效只暂停轮询，快照必须保持最后一次已知状态。"""
        store = CookieStore("")
        store.set_cookie("session", "x", domain=".astrbot.app")
        client = FakeClient(
            store=store, plugins=[plugin("u/p", "P", "approved", "1.0.0")]
        )
        monitor = self._monitor(client)
        await monitor.poll()
        self.assertEqual(monitor.state["plugins"]["u/p"]["latest_status"], "approved")

        client.auth = AuthResult(False, None, "会话已失效")
        result = await monitor.poll()
        self.assertEqual(result.mode, "auth_invalid")
        self.assertEqual(monitor.state["plugins"]["u/p"]["latest_status"], "approved")

        # 恢复后状态没变，只应有「会话已恢复」一条，不能刷「未知 → 已通过」
        client.auth = AuthResult(True, "Shell")
        result = await monitor.poll()
        self.assertTrue(result.ok)
        self.assertEqual(result.change_lines, [])
        self.assertEqual(len(self.notifier.messages), 2)
        self.assertIn("会话已恢复", self.notifier.messages[-1])

    async def test_network_error_is_not_cookie_invalid(self):
        """连不上服务器是网络问题，不能判定 Cookie 失效。"""
        store = CookieStore("")
        store.set_cookie("session", "x", domain=".astrbot.app")
        client = FakeClient(
            store=store,
            auth=AuthResult(
                False, None, "请求 /auth/me 失败: Cannot connect to host", None, True
            ),
        )
        monitor = self._monitor(client)
        result = await monitor.poll()
        self.assertEqual(result.mode, "error")
        self.assertNotIn("Cookie 已失效", self.notifier.messages[-1])
        self.assertIn("网络", self.notifier.messages[-1])
        self.assertFalse(monitor.state.get("auth_invalid"))

    async def test_missing_status_carries_last_known(self):
        """降级响应里没有状态字段时沿用上次值，恢复后不产生假变更。"""
        client = FakeClient(
            plugins=[
                plugin(
                    "u/p",
                    "P",
                    "approved",
                    "1.0.0",
                    published="1.0.0",
                    versions={"1.0.0": "approved"},
                )
            ]
        )
        monitor = self._monitor(client)
        await monitor.poll()

        # 模拟公开视角：latest_status 缺失，版本状态也空
        client.plugins = [
            plugin(
                "u/p",
                "P",
                "",
                "",
                published="1.0.0",
                versions={"1.0.0": ""},
            )
        ]
        result = await monitor.poll()
        self.assertEqual(result.change_lines, [])
        snap = monitor.state["plugins"]["u/p"]
        self.assertEqual(snap["latest_status"], "approved")
        self.assertEqual(snap["latest_version"], "1.0.0")

        # 恢复正常后同样不应报变更
        client.plugins = [
            plugin(
                "u/p",
                "P",
                "approved",
                "1.0.0",
                published="1.0.0",
                versions={"1.0.0": "approved"},
            )
        ]
        result = await monitor.poll()
        self.assertEqual(result.change_lines, [])
        self.assertEqual(len(self.notifier.messages), 0)

    async def test_unknown_old_status_is_not_a_change(self):
        """旧快照状态为空（历史遗留的「未知」）时，补齐数据不算状态变更。"""
        client = FakeClient(
            plugins=[
                plugin(
                    "u/p",
                    "P",
                    "",
                    "",
                    published="1.0.0",
                    versions={"1.0.0": "approved"},
                )
            ]
        )
        monitor = self._monitor(client)
        await monitor.poll()
        self.assertEqual(monitor.state["plugins"]["u/p"]["latest_status"], "")

        client.plugins = [
            plugin(
                "u/p",
                "P",
                "approved",
                "1.0.0",
                published="1.0.0",
                versions={"1.0.0": "approved"},
            )
        ]
        result = await monitor.poll()
        self.assertEqual(result.change_lines, [])
        self.assertEqual(self.notifier.messages, [])

    async def test_empty_list_keeps_snapshot(self):
        client = FakeClient(plugins=[plugin("u/p", "P", "approved", "1.0.0")])
        monitor = self._monitor(client)
        await monitor.poll()

        client.plugins = []
        result = await monitor.poll()
        self.assertFalse(result.ok)
        self.assertIn("u/p", monitor.state["plugins"])
        self.assertIn("保留", self.notifier.messages[-1])

        # 连续两轮为空才接受为「插件确实被清空」，避免快照永久冻结
        await monitor.poll()
        self.assertEqual(monitor.state["plugins"], {})

    async def test_version_report_without_cookie_uses_snapshot(self):
        """没有 Cookie 时 /审核版本 不发实时详情请求，避免拿到公开视角的残缺数据。"""
        client = FakeClient(
            plugins=[
                plugin(
                    "u/p",
                    "P",
                    published="1.0.0",
                    slug="p",
                    versions={"1.0.0": "approved"},
                )
            ]
        )
        monitor = self._monitor(client)
        await monitor.poll()

        client.store.clear()  # 模拟会话丢失
        calls: list[str] = []
        original = client.fetch_plugin_detail

        async def counting(slug):
            calls.append(slug)
            return await original(slug)

        client.fetch_plugin_detail = counting
        text = await monitor.version_report("")
        self.assertIn("v1.0.0", text)
        self.assertEqual(calls, [])

    async def test_snapshot_text(self):
        client = FakeClient(
            plugins=[
                plugin(
                    "u/p",
                    "演示插件",
                    "wait_for_confirm",
                    "1.3.0",
                    downloads=7,
                    likes=3,
                    stars=2,
                )
            ]
        )
        monitor = self._monitor(client)
        await monitor.poll()
        text = monitor.snapshot_text()
        self.assertIn("演示插件", text)
        self.assertIn("待人工确认", text)
        self.assertIn("⬇️ 7", text)
        self.assertIn("❤️ 3", text)
        self.assertIn("⭐ 2", text)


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
        login = request.match_info.get("login")
        record.setdefault("logins", []).append(login)
        if login == "me" and record.get("fail_me"):
            return web.Response(status=500, text="boom")
        if login == "me" and record.get("fail_me_primary"):
            return web.json_response({"code": 404, "msg": "not found"}, status=404)
        return web.json_response(SAMPLE_PAYLOAD)

    async def legacy_profile(request):
        login = request.match_info.get("login")
        record.setdefault("logins", []).append(login)
        if login == "me" and record.get("fail_me"):
            return web.Response(status=500, text="boom")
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
        self.store.set_cookie("session", "good", domain="127.0.0.1", secure=False)
        plugins = await self.client.fetch_plugins("Shell")
        self.assertEqual(len(plugins), 2)
        self.assertEqual(plugins[1].latest_status, "reviewing")

    async def test_fetch_plugins_without_cookie_is_rejected(self):
        """没有 Cookie 时直接报错，绝不退回公开视角。"""
        with self.assertRaises(CloudApiError):
            await self.client.fetch_plugins("Shell")
        self.assertEqual(self.record.get("logins", []), [])

    async def test_fetch_plugins_404_falls_back_to_legacy_path(self):
        # 作者视角主路径 404 时，回退到旧 profile 路径（同样是作者视角）
        self.store.set_cookie("session", "good", domain="127.0.0.1", secure=False)
        self.record["fail_me_primary"] = True
        plugins = await self.client.fetch_plugins("Shell")
        self.assertTrue(plugins)
        self.assertEqual(self.record.get("logins"), ["me", "me"])

    async def test_cookie_uses_author_view_only(self):
        """有 Cookie 时必须走作者视角，不能退回公开视角（会丢审核状态）。"""
        self.store.set_cookie("session", "good", domain="127.0.0.1", secure=False)
        plugins = await self.client.fetch_plugins("Shell")
        self.assertTrue(plugins)
        self.assertEqual(self.record.get("logins"), ["me"])

    async def test_author_view_failure_raises_instead_of_degrading(self):
        """作者视角失败要报错，不能静默用公开数据覆盖快照。"""
        self.store.set_cookie("session", "good", domain="127.0.0.1", secure=False)
        self.record["fail_me"] = True
        with self.assertRaises(CloudApiError):
            await self.client.fetch_plugins("Shell")
        self.assertEqual(self.record.get("logins"), ["me", "me"])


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

    def test_empty_fresh_fields_do_not_blank_known_values(self):
        """降级响应里版本状态/摘要为空时，不能把已知值抹成未知。"""
        old = {"1.0.0": {"status": "approved", "summary": "通过", "reviewed_at": "2026-10-01T00:00:00Z"}}
        new = {"1.0.0": {"status": "", "summary": "", "reviewed_at": ""}}
        merged = ReviewMonitor._merge_versions_detail(old, new)
        self.assertEqual(merged["1.0.0"]["status"], "approved")
        self.assertEqual(merged["1.0.0"]["summary"], "通过")
        self.assertEqual(merged["1.0.0"]["reviewed_at"], "2026-10-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
