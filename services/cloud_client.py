"""AstrBot Cloud（cloud.astrbot.app）只读客户端。

已核实（2026-12-02 实测）：
- baseURL = /api/v1，Cookie 会话（withCredentials）
- GET /api/v1/auth/me            -> 未登录时 HTTP 200 + data:null；登录后 data 为账号对象
- GET /api/v1/market/users/{login}/plugins -> 名下插件，含 versions[].status、
  latest_submission_status / latest_submission_summary / published_version
- GET /api/v1/market/profile/{login}       -> 旧路径，当前 404，仅保留兜底

日志统一使用 astrbot.api 提供的 logger；离线单测请在 AstrBot 环境中运行。
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import aiohttp
from astrbot.api import logger

DEFAULT_BASE_URL = "https://cloud.astrbot.app"
API_PREFIX = "/api/v1"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 审核状态：来自前端 reviews chunk 的状态映射
STATUS_LABELS = {
    "waiting": "排队等待审核",
    "pending": "待审核",
    "reviewing": "审核中",
    "wait_for_confirm": "待人工确认",
    "approved": "已通过",
    "rejected": "已拒绝",
    "withdrawn": "已撤回",
    "yanked": "已下架",
    "draft": "草稿",
    "success": "已通过",
}
# 仍在审核流程中、值得提醒的状态
ACTIVE_STATUSES = {"waiting", "pending", "reviewing", "wait_for_confirm"}
# 终态
FINAL_STATUSES = {"approved", "rejected", "withdrawn", "yanked", "success"}
# 可视为「已发布」的版本状态
FINAL_PUBLISHED_STATUSES = {"approved", "success"}


STATUS_EMOJI = {
    "approved": "✅",
    "success": "✅",
    "rejected": "⛔",
    "wait_for_confirm": "⚠️",
    "reviewing": "🔍",
    "waiting": "⏳",
    "pending": "⏳",
    "withdrawn": "🚫",
    "yanked": "🚫",
    "draft": "📝",
}


def status_label(status: str | None) -> str:
    key = (status or "").strip().lower()
    if not key:
        return "未知"
    return STATUS_LABELS.get(key, status or "未知")


def emoji_for(status: str | None) -> str:
    return STATUS_EMOJI.get((status or "").strip().lower(), "•")


def review_state_text(
    status: str | None, version: str = "", published: str = ""
) -> str:
    """把「最近一次提交状态」渲染成一行人话；返回空串表示无需展示。

    实测语义（2026-12-02）：latest_submission_* 是最近一次提交的**终态**，
    不等于「待审」。已通过且版本等于已发布版本时与「已发布 vX」重复，
    因此不再重复展示，避免出现「已发布 v1.0.2 / 待审 v1.0.2 已通过」这类矛盾输出。
    """
    key = (status or "").strip().lower()
    if not key:
        return ""
    ver = f"v{version}" if version else ""
    if key in ACTIVE_STATUSES:
        return f"{emoji_for(key)} 待审 {ver} · {status_label(key)}".replace("  ", " ")
    if key == "rejected":
        return f"{emoji_for(key)} 最近提交 {ver} 被拒" if ver else f"{emoji_for(key)} 最近提交被拒"
    if key in FINAL_PUBLISHED_STATUSES:
        if not ver or not published or version == published:
            return ""
        return f"{emoji_for(key)} {ver} 已通过，待发布"
    return f"{emoji_for(key)} {status_label(key)} {ver}".strip()


class CloudApiError(RuntimeError):
    """接口调用失败（非鉴权问题）。"""


@dataclass
class AuthResult:
    valid: bool
    login: str | None = None
    reason: str = ""
    user_id: str | None = None
    # 网络 / 服务端临时故障：只说明「这轮没探活成功」，不代表 Cookie 失效
    transient: bool = False


@dataclass
class PluginInfo:
    plugin_id: str
    name: str = ""
    display_name: str = ""
    published_version: str = ""
    latest_status: str = ""
    latest_version: str = ""
    latest_summary: str = ""
    slug: str = ""
    is_published: bool = True
    # 市场卡片上的三个数字：downloads = 下载量，likes = 点赞，stars = GitHub 星标
    downloads: int | None = None
    likes: int | None = None
    stars: int | None = None
    # 唯一真相：{version: {status, summary, queue_status, reviewed_at, published_at, created_at, findings}}
    versions_detail: dict[str, dict] = field(default_factory=dict)

    @property
    def title(self) -> str:
        return self.display_name or self.name or self.plugin_id

    @property
    def version_status(self) -> dict[str, str]:
        return {
            ver: str(info.get("status") or "")
            for ver, info in self.versions_detail.items()
        }

    @property
    def version_summary(self) -> dict[str, str]:
        return {
            ver: str(info.get("summary") or "")
            for ver, info in self.versions_detail.items()
            if info.get("summary")
        }

    def state(self) -> dict:
        return {
            "plugin_id": self.plugin_id,
            "title": self.title,
            "slug": self.slug,
            "is_published": self.is_published,
            "published_version": self.published_version,
            "latest_status": self.latest_status,
            "latest_version": self.latest_version,
            "latest_summary": self.latest_summary,
            "downloads": self.downloads,
            "likes": self.likes,
            "stars": self.stars,
            "versions_detail": {
                ver: dict(info)
                for ver, info in sorted(self.versions_detail.items())
            },
            # 派生字段，便于人与旧版快照对照；不作为读取依据
            "versions": dict(sorted(self.version_status.items())),
            "version_summary": dict(sorted(self.version_summary.items())),
        }


def _as_int(value: Any) -> int | None:
    """把接口里的计数字段转成 int；缺失或异常时返回 None（表示「未知」，不是 0）。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_items(payload: Any) -> list[dict]:
    data = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(data, dict):
        for key in ("items", "plugins", "list"):
            if isinstance(data.get(key), list):
                return [x for x in data[key] if isinstance(x, dict)]
        return []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    return []


def _version_detail(item: dict) -> dict[str, dict]:
    """versions[] -> {version: {status, summary, queue_status, 时间戳, findings}}。

    唯一版本真相来源：status 用于 diff，summary/guard_summary 用于展示拒绝原因。
    """
    result: dict[str, dict] = {}
    versions = item.get("versions")
    if not isinstance(versions, list):
        return result
    for ver in versions:
        if not isinstance(ver, dict):
            continue
        name = str(ver.get("version") or ver.get("name") or "").strip()
        if not name:
            continue
        findings = []
        for finding in ver.get("guard_findings") or []:
            if not isinstance(finding, dict):
                continue
            findings.append(
                {
                    "scanner": str(finding.get("scanner") or ""),
                    "status": str(finding.get("status") or ""),
                    "message": str(finding.get("message") or "")[:600],
                }
            )
        result[name] = {
            "status": str(ver.get("status") or "").strip().lower(),
            "queue_status": str(ver.get("queue_status") or "").strip(),
            "review_mode": str(ver.get("review_mode") or "").strip(),
            "summary": str(
                ver.get("guard_summary")
                or ver.get("summary")
                or ver.get("reject_reason")
                or ""
            ).strip(),
            "reviewed_at": str(ver.get("reviewed_at") or ""),
            "published_at": str(ver.get("published_at") or ""),
            "created_at": str(ver.get("created_at") or ""),
            "findings": findings,
        }
    return result


def normalize_plugins(payload: Any) -> list[PluginInfo]:
    """把 /market/users/{login}/plugins 的响应规范成 PluginInfo 列表。"""
    plugins: list[PluginInfo] = []
    for item in _as_items(payload):
        plugin_id = str(
            item.get("plugin_id") or item.get("slug") or item.get("name") or ""
        ).strip()
        if not plugin_id:
            continue
        detail = _version_detail(item)

        # 语义区分（实测 2026-12-02）：
        #   latest_version      = 最新「已发布」版本号，不是待审版本
        #   latest_submission_* = 待审提交；没有待审时为 null
        latest_status = str(
            item.get("latest_submission_status") or item.get("latest_status") or ""
        ).strip().lower()
        latest_version = str(item.get("latest_submission_version") or "").strip()
        if not latest_status:
            # 响应可能不返回 latest_submission_*，退回 versions 里仍在流程中的版本
            for ver, info in detail.items():
                if info.get("status") in ACTIVE_STATUSES:
                    latest_status, latest_version = info["status"], ver
                    break
        # 没有待审状态就一定没有待审版本，避免脏数据流进快照与通知
        if not latest_status:
            latest_version = ""

        published_version = str(item.get("published_version") or "").strip()
        if not published_version:
            newest = str(item.get("latest_version") or "").strip()
            if newest and (
                item.get("is_published")
                or (detail.get(newest) or {}).get("status") in FINAL_PUBLISHED_STATUSES
            ):
                published_version = newest

        plugins.append(
            PluginInfo(
                plugin_id=plugin_id,
                name=str(item.get("name") or ""),
                display_name=str(item.get("display_name") or ""),
                published_version=published_version,
                latest_status=latest_status,
                latest_version=latest_version,
                latest_summary=(
                    str(
                        item.get("latest_submission_summary")
                        or item.get("latest_submission_reason")
                        or ""
                    ).strip()
                    if latest_status
                    else ""
                ),
                slug=str(item.get("slug") or "").strip(),
                is_published=(
                    True
                    if item.get("is_published") is None
                    else bool(item.get("is_published"))
                ),
                downloads=_as_int(item.get("downloads")),
                likes=_as_int(item.get("likes")),
                stars=_as_int(item.get("github_stars")),
                versions_detail=detail,
            )
        )
    return plugins


class CloudReviewClient:
    def __init__(
        self,
        cookie_store,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 20.0,
    ):
        self.store = cookie_store
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout
        self._session: aiohttp.ClientSession | None = None

    @property
    def host(self) -> str:
        """纯主机名（不含端口），用于 Cookie 域匹配。"""
        raw = self.base_url.split("://", 1)[-1]
        return raw.split("/", 1)[0].split(":", 1)[0]

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout)
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _request(
        self, method: str, path: str, json_body: dict | None = None
    ) -> tuple[int, str, str]:
        """返回 (status, location, text)，并把 Set-Cookie 回写持久存储。"""
        url = self.base_url + path
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Referer": self.base_url + "/",
            "Origin": self.base_url,
        }
        cookie_header = self.store.header_for(self.host, path)
        if cookie_header:
            headers["Cookie"] = cookie_header

        session = await self._get_session()
        async with session.request(
            method, url, headers=headers, json=json_body, allow_redirects=False
        ) as resp:
            text = await resp.text()
            changed = False
            for raw in resp.headers.getall("Set-Cookie", []):
                if self.store.update_from_set_cookie(raw, self.host):
                    changed = True
            if changed:
                try:
                    self.store.save()
                except OSError as exc:  # 落盘失败不该阻断轮询
                    logger.warning("Cookie 落盘失败: %s", exc)
            return resp.status, resp.headers.get("Location", "") or "", text

    @staticmethod
    def _loads(text: str) -> dict:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CloudApiError(f"响应不是合法 JSON: {text[:120]}") from exc
        if not isinstance(payload, dict):
            raise CloudApiError(f"响应结构异常: {text[:120]}")
        return payload

    async def get_me(self) -> AuthResult:
        """探活：未登录时接口返回 200 + data:null。"""
        try:
            status, location, text = await self._request("GET", f"{API_PREFIX}/auth/me")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # 连不上服务器 / 超时：网络问题，不能据此判定 Cookie 失效
            return AuthResult(
                False, None, f"请求 /auth/me 失败: {exc}", None, transient=True
            )

        if 300 <= status < 400:
            return AuthResult(False, None, f"会话被重定向到 {location or '登录页'}，未登录")
        if status in (401, 403):
            return AuthResult(False, None, f"/auth/me 返回 HTTP {status}")
        if status >= 500 or status == 429:
            return AuthResult(
                False, None, f"/auth/me 返回 HTTP {status}: {text[:120]}", None, True
            )
        if status != 200:
            return AuthResult(False, None, f"/auth/me 返回 HTTP {status}: {text[:120]}")

        payload = self._loads(text)
        data = payload.get("data")
        if not data or not isinstance(data, dict):
            return AuthResult(False, None, "会话已失效（/auth/me 未返回账号信息）")
        login = (
            data.get("github_login")
            or data.get("login")
            or data.get("username")
            or data.get("name")
        )
        user_id = data.get("id") or data.get("user_id")
        return AuthResult(
            True,
            str(login) if login else None,
            "",
            str(user_id) if user_id is not None else None,
        )

    async def _get_json(self, path: str) -> dict:
        status, location, text = await self._request("GET", path)
        if status == 404:
            raise CloudApiError(f"404: {path}")
        if 300 <= status < 400:
            raise CloudApiError(f"会话失效，请求被重定向到 {location or '登录页'}")
        if status != 200:
            raise CloudApiError(f"{path}: HTTP {status} {text[:80]}")
        payload = self._loads(text)
        code = payload.get("code")
        if code not in (None, 0, 200):
            raise CloudApiError(f"{path}: code={code} msg={payload.get('msg')}")
        return payload

    async def fetch_plugins(
        self, login: str = "", with_details: bool = False
    ) -> list[PluginInfo]:
        """拉取账号名下插件，只走作者视角 users/me/plugins。

        公开视角 users/{login}/plugins 缺少 latest_submission_*、隐藏插件与
        历史版本，数据不可信，**任何情况下都不作为回退**：没有 Cookie 直接报错。
        with_details=True 时再逐插件请求 /market/plugins/{slug} 补全版本历史。
        """
        if not self.store.has_cookies():
            raise CloudApiError(
                f"缺少 Cookie（login={login or '未配置'}），已禁用公开视角，"
                "请先导入 Cookie 或配置邮箱密码登录"
            )

        errors: list[str] = []
        payload: dict | None = None
        for path in (
            f"{API_PREFIX}/market/users/me/plugins",
            f"{API_PREFIX}/market/profile/me",
        ):
            try:
                candidate = await self._get_json(path)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                errors.append(f"{path}: {exc}")
                continue
            except CloudApiError as exc:
                errors.append(str(exc))
                continue
            payload = candidate
            break

        if payload is None:
            raise CloudApiError("；".join(errors) or "获取插件列表失败")

        plugins = normalize_plugins(payload)
        if not with_details:
            return plugins
        return await self._attach_details(plugins)

    async def _attach_details(self, plugins: list[PluginInfo]) -> list[PluginInfo]:
        """逐个补详情；单个失败只回退该插件，不影响整轮。"""
        if not any(p.slug for p in plugins):
            return plugins
        results = await asyncio.gather(
            *(self.fetch_plugin_detail(p.slug) for p in plugins),
            return_exceptions=True,
        )
        merged: list[PluginInfo] = []
        for plugin, detail in zip(plugins, results):
            if isinstance(detail, PluginInfo):
                # 详情里没有 latest_submission_* 时，沿用列表的待审信息
                if not detail.latest_status and plugin.latest_status:
                    detail.latest_status = plugin.latest_status
                    detail.latest_version = plugin.latest_version
                    detail.latest_summary = plugin.latest_summary
                if not detail.published_version:
                    detail.published_version = plugin.published_version
                if not detail.slug:
                    detail.slug = plugin.slug
                # 详情接口偶发不设计数字段时，沿用列表值，避免快照被清零
                if detail.downloads is None:
                    detail.downloads = plugin.downloads
                if detail.likes is None:
                    detail.likes = plugin.likes
                if detail.stars is None:
                    detail.stars = plugin.stars
                # 列表明确标记未上架时，不能被详情里的默认值抹掉
                if plugin.is_published is False:
                    detail.is_published = False
                merged.append(detail)
            else:
                if isinstance(detail, Exception):
                    logger.debug("拉取插件详情失败 %s: %s", plugin.slug, detail)
                merged.append(plugin)
        return merged

    async def fetch_plugin_detail(self, slug: str) -> PluginInfo | None:
        slug = (slug or "").strip()
        if not slug:
            return None
        path = f"{API_PREFIX}/market/plugins/{quote(slug, safe='')}"
        try:
            payload = await self._get_json(path)
        except CloudApiError as exc:
            if str(exc).startswith("404"):
                return None
            raise
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        items = normalize_plugins({"data": [data]})
        return items[0] if items else None

    async def login_with_password(
        self, email: str, password: str, challenge_token: str = ""
    ) -> AuthResult:
        """邮箱密码重登；账号走 OAuth 或开启 Turnstile 时会失败，属预期。"""
        if not email or not password:
            return AuthResult(False, None, "未配置邮箱/密码")
        body: dict[str, str] = {"email": email, "password": password}
        if challenge_token:
            body["challenge_token"] = challenge_token
        try:
            status, _location, text = await self._request(
                "POST", f"{API_PREFIX}/auth/login", json_body=body
            )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return AuthResult(False, None, f"登录请求失败: {exc}")
        if status != 200:
            detail = ""
            try:
                payload = json.loads(text)
                detail = str(payload.get("msg") or payload.get("detail") or "")
            except json.JSONDecodeError:
                detail = text[:120]
            return AuthResult(False, None, f"登录失败 HTTP {status}: {detail}")
        payload = self._loads(text)
        if payload.get("code") not in (None, 0, 200):
            return AuthResult(False, None, f"登录失败: {payload.get('msg') or payload}")
        return await self.get_me()


def now_ts() -> float:
    return time.time()
