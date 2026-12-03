"""轮询编排：鉴权保活 → 拉插件列表 → 与本地快照 diff → 推送变化。"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from astrbot.api import logger

from .cloud_client import (
    ACTIVE_STATUSES,
    STATUS_EMOJI,
    AuthResult,
    CloudApiError,
    CloudReviewClient,
    emoji_for,
    review_state_text,
    status_label,
)

_emoji = emoji_for  # 单一实现：状态图标只在 cloud_client 定义


def _version_key(version: str) -> tuple:
    """1.10.0 > 1.9.1 的版本排序键。"""
    parts: list[tuple[int, object]] = []
    for seg in re.split(r"[._\-+]", str(version or "")):
        parts.append((0, int(seg)) if seg.isdigit() else (1, seg))
    return tuple(parts)


def _short_date(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d")
    except (ValueError, OSError):
        return text[:10]


@dataclass
class PollResult:
    ok: bool
    mode: str = "cookie"  # cookie / auth_invalid / error
    login: str = ""
    total: int = 0
    change_lines: list[str] = field(default_factory=list)
    message: str = ""
    error: str = ""


class ReviewMonitor:
    def __init__(
        self,
        client: CloudReviewClient,
        notifier,
        state_path: str,
        *,
        notify_baseline: bool = False,
        alert_cooldown: int = 1800,
        email: str = "",
        password: str = "",
        fetch_details: bool = True,
        notify_downloads: bool = True,
        notify_likes: bool = True,
        notify_stars: bool = True,
        metrics_min_delta: int = 1,
    ):
        self.client = client
        self.notifier = notifier
        self.state_path = state_path
        self.notify_baseline = bool(notify_baseline)
        self.alert_cooldown = max(60, int(alert_cooldown or 1800))
        self.email = (email or "").strip()
        self.password = password or ""
        self.fetch_details = bool(fetch_details)
        self.notify_downloads = bool(notify_downloads)
        self.notify_likes = bool(notify_likes)
        self.notify_stars = bool(notify_stars)
        self.metrics_min_delta = max(1, int(metrics_min_delta or 1))
        self.state: dict[str, Any] = self._load_state()

    # ---------------- 状态 ----------------
    def _load_state(self) -> dict:
        if not self.state_path or not os.path.exists(self.state_path):
            return {"plugins": {}, "alerted_at": {}, "metrics_base": {}}
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                raise ValueError("state 不是对象")
            data.setdefault("plugins", {})
            data.setdefault("alerted_at", {})
            data.setdefault("metrics_base", {})
            return data
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("读取状态文件失败，按空状态处理: %s", exc)
            return {"plugins": {}, "alerted_at": {}, "metrics_base": {}}

    def _save_state(self) -> None:
        if not self.state_path:
            return
        parent = os.path.dirname(self.state_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.state["updated_at"] = int(time.time())
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)

    def _can_alert(self, key: str) -> bool:
        now = time.time()
        last = float(self.state.setdefault("alerted_at", {}).get(key, 0) or 0)
        if now - last < self.alert_cooldown:
            return False
        self.state["alerted_at"][key] = now
        return True

    # ---------------- diff ----------------
    @staticmethod
    def _versions_of(snapshot: dict) -> dict[str, dict]:
        """统一成 {version: {status, summary, ...}}，兼容只存了 {version: status} 的旧快照。"""
        detail = snapshot.get("versions_detail")
        if isinstance(detail, dict) and detail:
            return {
                str(ver): (info if isinstance(info, dict) else {"status": str(info)})
                for ver, info in detail.items()
            }
        legacy = snapshot.get("versions") or {}
        summaries = snapshot.get("version_summary") or {}
        return {
            str(ver): {"status": str(status or ""), "summary": summaries.get(ver, "")}
            for ver, status in legacy.items()
        }

    @staticmethod
    def _merge_versions_detail(base: dict, fresh: dict) -> dict:
        """以 fresh 为准，保留 base 独有的版本。

        列表接口的 versions 只含 approved 版本，只有详情接口才带被拒版本；
        任何一次详情请求失败都会让版本集合缩水，这里统一兜住数据倒退。
        同一版本的字段也逐项兜底：fresh 里空掉的 status/summary/时间戳
        （降级响应、字段缺失）不得覆盖旧快照里已知的值。
        """
        merged = {
            str(ver): dict(info) if isinstance(info, dict) else {"status": str(info)}
            for ver, info in (base or {}).items()
        }
        for ver, info in (fresh or {}).items():
            ver = str(ver)
            current = dict(info) if isinstance(info, dict) else {"status": str(info)}
            prev = merged.get(ver) or {}
            for key in ("status", "summary", "reviewed_at", "published_at", "created_at"):
                if not current.get(key) and prev.get(key):
                    current[key] = prev[key]
            merged[ver] = current
        return merged

    @staticmethod
    def _carry_forward(old: dict, new: dict) -> dict:
        """新快照里缺失的字段沿用旧快照的值。

        网络抖动、降级响应、详情接口失败都会让某一轮响应缺少状态字段。
        「没取到」不等于「状态变成未知」：必须保留上一次已知状态，
        否则恢复常态后会被 diff 成「未知 → 已通过」的假变更并刷屏。
        """
        if not new.get("slug") and old.get("slug"):
            new["slug"] = old["slug"]
        if not new.get("published_version") and old.get("published_version"):
            new["published_version"] = old["published_version"]

        old_status = str(old.get("latest_status") or "")
        if not new.get("latest_status") and old_status:
            old_ver = str(old.get("latest_version") or "")
            fresh = (new.get("versions_detail") or {}).get(old_ver) or {}
            fresh_status = str(fresh.get("status") or "").lower()
            # 版本在本次响应里已走到别的终态（如 withdrawn）：说明状态真的变了，
            # 交给版本级 diff 处理，不能把旧状态续上去。
            if not fresh_status or fresh_status == old_status.lower():
                new["latest_status"] = old_status
                new["latest_version"] = old_ver
                new["latest_summary"] = str(old.get("latest_summary") or "")

        for key in ("downloads", "likes", "stars"):
            if new.get(key) is None and old.get(key) is not None:
                new[key] = old[key]
        return new

    @staticmethod
    def _parse_ts(value: str) -> float:
        text = (value or "").strip()
        if not text:
            return 0.0
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).timestamp()
        except (ValueError, OSError):
            return 0.0

    @classmethod
    def _is_fresh(
        cls, info: dict, last_poll: float, version: str = "", published: str = ""
    ) -> bool:
        """版本是否在上一轮之后才出现，用于压制历史版本刷屏。"""
        newest = max(
            cls._parse_ts(info.get("created_at")),
            cls._parse_ts(info.get("reviewed_at")),
        )
        if newest:
            return bool(last_poll) and newest >= last_poll - 600
        # 没有时间戳时用版本号判断：比已发布版本更高才算新提交
        if version and published:
            return _version_key(version) > _version_key(published)
        return False

    def _diff_metrics(self, old: dict, new: dict) -> dict[str, dict]:
        """下载量 / 点赞 / 星标（GitHub Star）的变化。

        与「上一次已推送的值」比较：metrics_min_delta 用于抑制 +1 噪声，
        累计到阈值才推一次；若每轮只和上一轮比，+1 增长永远达不到阈值。
        旧快照没有这些字段（升级首轮）时只建基线，不把历史存量当变化。
        """
        pid = str(new.get("plugin_id") or "")
        base_all = self.state.setdefault("metrics_base", {})
        base = base_all.setdefault(pid, {})
        changed: dict[str, dict] = {}
        for key, enabled in (
            ("downloads", self.notify_downloads),
            ("likes", self.notify_likes),
            ("stars", self.notify_stars),
        ):
            current = new.get(key)
            if current is None:
                continue
            if not enabled:
                # 关闭期间也推进基线，重新开启时不会把停用期的累计量一次性推出来
                base[key] = current
                continue
            anchor = base.get(key)
            if anchor is None:
                anchor = old.get(key)
                if anchor is None:
                    base[key] = current
                    continue
                base[key] = anchor
            delta = current - anchor
            if delta == 0 or abs(delta) < self.metrics_min_delta:
                continue
            base[key] = current
            changed[key] = {"from": anchor, "to": current, "delta": delta}
        return changed

    def _diff_one(self, old: dict, new: dict) -> list[dict]:
        changes: list[dict] = []
        old_versions = self._versions_of(old)
        new_versions = self._versions_of(new)
        last_poll = float(self.state.get("last_poll") or 0)

        for version, info in new_versions.items():
            after = str(info.get("status") or "").lower()
            before = str((old_versions.get(version) or {}).get("status") or "").lower()
            if before == after:
                continue
            # 旧快照里没有这个版本：审核中状态必提醒；终态（含 rejected）只在确实是新提交时提醒，
            # 避免首次接入详情接口时把历史拒绝版本一次性刷出来。
            if not before and after not in ACTIVE_STATUSES:
                if not self._is_fresh(
                    info,
                    last_poll,
                    version=version,
                    published=str(new.get("published_version") or ""),
                ):
                    continue
            changes.append(
                {
                    "type": "version",
                    "plugin": new,
                    "version": version,
                    "from": before,
                    "to": after,
                    "summary": str(info.get("summary") or ""),
                }
            )

        old_status = (old.get("latest_status") or "").lower()
        new_status = (new.get("latest_status") or "").lower()
        # 旧值为空表示「上一轮没拿到」，不是一种状态：补齐数据不算变更，不推送
        if old_status and new_status and old_status != new_status:
            covered = any(
                c["type"] == "version"
                and c["version"] == (new.get("latest_version") or "")
                for c in changes
            )
            if not covered:
                latest_ver = new.get("latest_version") or ""
                info = new_versions.get(latest_ver) or {}
                changes.append(
                    {
                        "type": "status",
                        "plugin": new,
                        "version": latest_ver,
                        "from": old_status,
                        "to": new_status,
                        "summary": str(info.get("summary") or new.get("latest_summary") or ""),
                    }
                )

        old_pub = old.get("published_version") or ""
        new_pub = new.get("published_version") or ""
        if new_pub and new_pub != old_pub:
            changes.append(
                {
                    "type": "published",
                    "plugin": new,
                    "version": new_pub,
                    "from": old_pub,
                    "to": new_pub,
                }
            )

        metrics = self._diff_metrics(old, new)
        if metrics:
            changes.append({"type": "metrics", "plugin": new, "metrics": metrics})
        return changes

    @staticmethod
    def _format_metrics_lines(item: dict) -> list[str]:
        labels = {
            "downloads": ("⬇️", "下载"),
            "likes": ("❤️", "点赞"),
            "stars": ("⭐", "星标"),
        }
        lines: list[str] = []
        metrics = item.get("metrics") or {}
        for key in ("downloads", "likes", "stars"):
            info = metrics.get(key)
            if not info:
                continue
            icon, label = labels[key]
            delta = int(info.get("delta") or 0)
            lines.append(
                f"   {icon} {label} {info.get('from')} → {info.get('to')}（{delta:+d}）"
            )
        return lines

    @classmethod
    def _format_changes(cls, changes: list[dict], total: int) -> str:
        header = f"🔔 AstrBot 插件动态（共 {total} 个插件）"
        # 同一个插件可能同时有审核与数据变化，合并成一个块，避免标题重复
        grouped: dict[str, list[dict]] = {}
        for item in changes:
            plugin = item["plugin"]
            pid = str(plugin.get("plugin_id") or plugin.get("title") or "")
            grouped.setdefault(pid, []).append(item)

        blocks: list[str] = []
        for items in grouped.values():
            plugin = items[0]["plugin"]
            title = plugin.get("title") or plugin.get("plugin_id") or "未知插件"
            lines = [f"📦 {title}"]
            for item in items:
                if item["type"] == "published":
                    lines.append(
                        f"   🚀 已发布版本 {item.get('from') or '无'} → v{item['to']}"
                    )
                    continue
                if item["type"] == "new":
                    pub = plugin.get("published_version") or ""
                    line = "   🆕 新发现插件" + (f"，已发布 v{pub}" if pub else "")
                    status = plugin.get("latest_status") or ""
                    if status:
                        line += f"\n   {_emoji(status)} 当前：{status_label(status)}"
                    lines.append(line)
                    continue
                if item["type"] == "metrics":
                    lines.extend(cls._format_metrics_lines(item))
                    continue
                version = item.get("version") or ""
                ver_text = f"v{version} " if version else ""
                before = status_label(item.get("from"))
                after = status_label(item.get("to"))
                line = f"   {_emoji(item.get('to'))} {ver_text}{before} → {after}"
                summary = (
                    item.get("summary") or plugin.get("latest_summary") or ""
                ).strip()
                if summary and item.get("to") in {"rejected", "wait_for_confirm"}:
                    line += f"\n   📝 {summary[:400]}"
                if item.get("to") == "wait_for_confirm":
                    line += "\n   👉 需要你到 Cloud 后台人工确认"
                lines.append(line)
            blocks.append("\n".join(lines))
        body = "\n\n".join(blocks)
        return f"{header}\n{'━' * 12}\n{body}"

    @staticmethod
    def _change_summary(item: dict) -> str:
        """变化的一行摘要，用于日志与 /审核检查 的计数。"""
        plugin = item["plugin"]
        title = plugin.get("title") or plugin.get("plugin_id") or "未知插件"
        if item["type"] == "metrics":
            labels = {"downloads": "下载", "likes": "点赞", "stars": "星标"}
            parts = [
                f"{labels.get(key, key)} {int(info.get('delta') or 0):+d}"
                for key, info in (item.get("metrics") or {}).items()
            ]
            return f"{title} " + "、".join(parts)
        version = item.get("version") or ""
        return f"{title} {version}".strip()

    # ---------------- 主流程 ----------------
    async def poll(self) -> PollResult:
        has_cookie = self.client.store.has_cookies()
        auth = AuthResult(valid=False)
        recovered = bool(self.state.get("auth_invalid"))

        if has_cookie or self.email:
            auth = await self.client.get_me()
            if not auth.valid and auth.transient:
                # 网络/服务端临时故障：既不能判 Cookie 失效，也不能改动快照
                await self._alert_once(
                    "network_error",
                    "⚠️ 网络异常，连接 AstrBot Cloud 失败，本轮检查跳过\n"
                    f"原因：{auth.reason}\n"
                    "Cookie 未判定失效，已保留上一次的审核状态，下一轮自动重试。",
                )
                return PollResult(ok=False, mode="error", error=auth.reason)
            if not auth.valid:
                if self.email and self.password:
                    relogin = await self.client.login_with_password(self.email, self.password)
                    if relogin.valid:
                        auth = relogin
                        logger.info("Cookie 失效后已用邮箱密码自动重登")
                if not auth.valid:
                    return await self._handle_auth_invalid(auth.reason)

        if not self.client.store.has_cookies():
            # 没有会话时绝不退回公开视角（数据不可信），直接暂停并提示。
            # 只提示一次，避免无 Cookie 期间每轮都刷屏；导入 Cookie 后自动恢复。
            if not self.state.get("no_cookie_alerted"):
                text = (
                    "⚠️ 未配置有效 Cookie，审核监控暂停\n"
                    "公开视角数据不可信，已彻底禁用。请在后端管理页导入 Cookie，"
                    "或发送 /审核Cookie <Cookie> 后 /审核检查 验证。"
                )
                if await self.notifier.send(text):
                    self.state["no_cookie_alerted"] = True
                    self._save_state()
            return PollResult(
                ok=False, mode="error", error="缺少 Cookie，已禁用公开视角"
            )

        # 账号名唯一来源：/auth/me（或邮箱重登结果），不再读配置。
        login = auth.login or ""

        try:
            plugins = await self.client.fetch_plugins(login, with_details=self.fetch_details)
        except CloudApiError as exc:
            text = str(exc)
            if "重定向" in text or "401" in text or "403" in text:
                return await self._handle_auth_invalid(text)
            await self._alert_once("list_error", f"⚠️ 获取 AstrBot 插件列表失败\n{text[:300]}")
            return PollResult(ok=False, mode="error", login=login, error=text)

        prev: dict = self.state.get("plugins") or {}
        if prev and not plugins:
            # 空列表通常是会话降级 / 接口异常：保留已有快照，不当作「插件全被删除」。
            # 连续两轮都为空才接受为「插件确实被清空」，避免快照永久冻结。
            streak = int(self.state.get("empty_streak") or 0) + 1
            self.state["empty_streak"] = streak
            self._save_state()
            if streak < 2:
                await self._alert_once(
                    "empty_list",
                    "⚠️ 本轮没有获取到任何插件，已保留上一次的审核状态（下一轮自动重试）",
                )
                return PollResult(
                    ok=False, mode="error", login=login, error="插件列表为空，已保留上一次快照"
                )
            logger.warning("连续两轮未获取到插件，按插件已被清空处理")
        self.state.pop("empty_streak", None)

        self.state["login"] = login
        self.state["mode"] = "cookie"
        self.state.pop("no_cookie_alerted", None)

        if recovered:
            self.state["auth_invalid"] = False
            if await self.notifier.send("✅ AstrBot Cloud 会话已恢复，审核监控继续运行"):
                logger.info("已推送会话恢复通知")

        first_run = not prev
        current: dict[str, dict] = {}
        changes: list[dict] = []
        for plugin in plugins:
            old = prev.get(plugin.plugin_id)
            if old is not None:
                # 详情请求偶发失败时列表接口只回 approved 版本，
                # 合并旧快照可避免历史 rejected 记录被整轮抹掉（数据倒退）
                plugin.versions_detail = self._merge_versions_detail(
                    self._versions_of(old), plugin.versions_detail
                )
            snapshot = plugin.state()
            if old is not None:
                # 本轮没拿到的字段沿用上次已知值，避免把状态写成「未知」
                snapshot = self._carry_forward(old, snapshot)
            current[plugin.plugin_id] = snapshot
            if first_run:
                continue
            if old is None:
                changes.append(
                    {
                        "type": "new",
                        "plugin": snapshot,
                        "version": snapshot.get("latest_version") or "",
                        "from": "",
                        "to": snapshot.get("latest_status") or "",
                    }
                )
                continue
            changes.extend(self._diff_one(old, snapshot))

        self.state["plugins"] = current
        # 已删除的插件不再保留计数基线
        base_all = self.state.setdefault("metrics_base", {})
        self.state["metrics_base"] = {
            pid: base for pid, base in base_all.items() if pid in current
        }
        self.state["last_poll"] = int(time.time())
        self.state["last_total"] = len(current)
        self._save_state()

        change_lines: list[str] = []
        message = ""
        if first_run:
            message = self._format_baseline(current)
            if self.notify_baseline:
                await self.notifier.send(message)
        elif changes:
            message = self._format_changes(changes, len(current))
            await self.notifier.send(message)
            change_lines = [self._change_summary(c) for c in changes]

        return PollResult(
            ok=True,
            mode="cookie",
            login=login,
            total=len(current),
            change_lines=change_lines,
            message=message,
        )

    async def _handle_auth_invalid(self, reason: str) -> PollResult:
        self.state["auth_invalid"] = True
        self._save_state()
        if self._can_alert("auth_invalid"):
            text = (
                "⚠️ AstrBot Cloud Cookie 已失效，审核监控暂停\n"
                f"原因：{reason}\n"
                "处理：后端管理页导入新 Cookie，或发送 /审核Cookie <Cookie> 后 /审核检查 验证。"
            )
            await self.notifier.send(text)
        return PollResult(ok=False, mode="auth_invalid", error=reason)

    async def _alert_once(self, key: str, text: str) -> None:
        if self._can_alert(key):
            await self.notifier.send(text)

    @staticmethod
    def _format_baseline(current: dict) -> str:
        active = [
            snap
            for snap in current.values()
            if (snap.get("latest_status") or "") in ACTIVE_STATUSES
        ]
        lines = [f"📋 审核监控已建立基线：共 {len(current)} 个插件"]
        if active:
            lines.append("")
            lines.append("当前在审核流程中：")
            for snap in active:
                ver = snap.get("latest_version") or ""
                lines.append(
                    f"• {snap.get('title')}{(' v' + ver) if ver else ''}："
                    f"{status_label(snap.get('latest_status'))}"
                )
        else:
            lines.append("当前没有处于审核中的版本。")
        total_downloads = sum(int(s.get("downloads") or 0) for s in current.values())
        total_likes = sum(int(s.get("likes") or 0) for s in current.values())
        total_stars = sum(int(s.get("stars") or 0) for s in current.values())
        if total_downloads or total_likes or total_stars:
            lines.append("")
            lines.append(
                f"⬇️ 总下载 {total_downloads} · ❤️ 总点赞 {total_likes} · ⭐ 总星标 {total_stars}"
            )
        return "\n".join(lines)

    # ---------------- 查询用 ----------------
    def snapshot_text(self) -> str:
        plugins = self.state.get("plugins") or {}
        if not plugins:
            return "还没有快照数据，先发送 /审核检查 拉取一次。"
        lines = [
            f"📊 AstrBot 审核快照（{len(plugins)} 个插件，登录名 {self.state.get('login') or '未知'}）"
        ]
        for snap in sorted(plugins.values(), key=lambda x: x.get("title") or ""):
            status = snap.get("latest_status") or ""
            ver = snap.get("latest_version") or ""
            pub = snap.get("published_version") or ""
            # 只用一处文案推导，避免「已发布 vX」与「待审 vX 已通过」并存
            detail = review_state_text(status, ver, pub) or "🟢 无待审版本"
            if pub:
                detail += f" | 已发布 v{pub}"
            if snap.get("is_published") is False:
                detail += " | 已隐藏"
            downloads = snap.get("downloads")
            likes = snap.get("likes")
            stars = snap.get("stars")
            if downloads is not None or likes is not None or stars is not None:
                detail += (
                    f"｜⬇️ {downloads or 0} · ❤️ {likes or 0} · ⭐ {stars or 0}"
                )
            lines.append(f"• {snap.get('title')}：{detail}")

            rejected = [
                (v, info)
                for v, info in self._versions_of(snap).items()
                if str(info.get("status") or "").lower() == "rejected"
            ]
            if rejected:
                newest = max(
                    rejected,
                    key=lambda kv: self._parse_ts(
                        kv[1].get("reviewed_at") or kv[1].get("created_at")
                    ),
                )
                lines.append(
                    f"   ⛔ 历史拒绝 {len(rejected)} 个版本，最近 v{newest[0]}"
                    f"（/审核版本 {snap.get('title') or ''} 看原因）"
                )
        updated = self.state.get("last_poll")
        if updated:
            lines.append("")
            lines.append(f"上次检查：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(updated))}")
        if self.state.get("auth_invalid"):
            lines.append("⚠️ 当前 Cookie 失效，数据可能过期")
        return "\n".join(lines)

    async def version_report(self, keyword: str = "", limit: int = 10) -> str:
        """列出插件全部版本的状态与拒绝原因（含历史 rejected 版本）。"""
        plugins = self.state.get("plugins") or {}
        if not plugins:
            return "还没有快照数据，先发送 /审核检查 拉取一次。"

        kw = (keyword or "").strip().lower()
        matched = [
            snap
            for snap in plugins.values()
            if not kw
            or kw in (snap.get("title") or "").lower()
            or kw in (snap.get("plugin_id") or "").lower()
            or kw in (snap.get("slug") or "").lower()
            or kw in (snap.get("plugin_id") or "").split("/")[-1].lower()
        ]
        if not matched:
            return f"没找到匹配「{keyword}」的插件。发送 /审核插件 查看完整列表。"

        blocks = []
        for snap in sorted(matched, key=lambda x: x.get("title") or ""):
            data = await self._fresh_snapshot(snap)
            blocks.append(self._format_version_block(data, limit))
        return "\n\n".join(blocks)

    async def _fresh_snapshot(self, snap: dict) -> dict:
        """优先取实时详情；失败、无 slug 或无 Cookie 时回退快照，避免数据倒退。"""
        slug = snap.get("slug") or ""
        if not self.fetch_details or not slug:
            return snap
        if not self.client.store.has_cookies():
            # 无会话时不请求详情接口，避免拿到公开视角的残缺数据覆盖快照
            return snap
        try:
            detail = await self.client.fetch_plugin_detail(slug)
        except Exception as exc:  # 只读查询，失败不影响快照
            logger.debug("查询插件详情失败 %s: %s", slug, exc)
            return snap
        if detail is None:
            return snap

        fresh = detail.state()
        # 实时优先，但保留快照里实时没有的版本（详情接口偶发不返回历史被拒版本）
        # 派生字段 versions/version_summary 一律由 _versions_of 从 versions_detail 推导，此处不再重算
        fresh["versions_detail"] = self._merge_versions_detail(
            snap.get("versions_detail") or {}, fresh.get("versions_detail") or {}
        )
        if not fresh.get("latest_status") and snap.get("latest_status"):
            fresh["latest_status"] = snap["latest_status"]
            fresh["latest_version"] = snap.get("latest_version") or ""
            fresh["latest_summary"] = snap.get("latest_summary") or ""
        return fresh

    def _format_version_block(self, snap: dict, limit: int = 10) -> str:
        title = snap.get("title") or snap.get("plugin_id") or "未知插件"
        lines = [f"📦 {title}", f"   已发布 v{snap.get('published_version') or '无'}"]
        if snap.get("is_published") is False:
            lines.append("   ⚠️ 该插件当前已隐藏（未上架）")
        versions = self._versions_of(snap)
        if not versions:
            lines.append("   暂无版本记录")
            return "\n".join(lines)

        ordered = sorted(
            versions.items(),
            key=lambda kv: (
                self._parse_ts(
                    kv[1].get("reviewed_at")
                    or kv[1].get("published_at")
                    or kv[1].get("created_at")
                ),
                _version_key(kv[0]),
            ),
            reverse=True,
        )
        shown = ordered[:limit]
        for ver, info in shown:
            status = str(info.get("status") or "")
            line = f"   {_emoji(status)} v{ver} · {status_label(status)}"
            when = _short_date(
                info.get("reviewed_at")
                or info.get("published_at")
                or info.get("created_at")
            )
            if when:
                line += f" · {when}"
            lines.append(line)
            summary = str(info.get("summary") or "").strip()
            # 只有拒绝/待确认需要把原因摊开；通过的总结通常很长，不展开
            if summary and status in {"rejected", "wait_for_confirm"}:
                lines.append(f"      📝 {summary[:500]}")
        hidden = len(ordered) - len(shown)
        if hidden > 0:
            lines.append(f"   …另有 {hidden} 个更早版本未显示")
        return "\n".join(lines)
