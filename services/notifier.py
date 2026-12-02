"""QQ 主动推送：UMO 优先，纯数字自动匹配 QQ 平台。"""

from __future__ import annotations

import logging
from typing import Iterable

from astrbot.api import logger as astrbot_logger
from astrbot.api.platform import MessageType
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import MessageSesion
from astrbot.core.star import StarTools

logger = logging.getLogger(__name__)

QQ_PLATFORM_TYPES = ("aiocqhttp", "qq_official", "qq_official_webhook")
DEFAULT_MAX_LEN = 1500


def split_text(text: str, limit: int = DEFAULT_MAX_LEN) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    buf = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{buf}\n{line}" if buf else line
        if len(candidate) > limit:
            chunks.append(buf)
            buf = line
        else:
            buf = candidate
    if buf:
        chunks.append(buf)
    return chunks


class QQNotifier:
    def __init__(
        self,
        context,
        group_targets: Iterable[str] | None = None,
        private_targets: Iterable[str] | None = None,
        platform_id: str = "",
        max_len: int = DEFAULT_MAX_LEN,
    ):
        self.context = context
        self.group_targets = _clean_targets(group_targets)
        self.private_targets = _clean_targets(private_targets)
        self.platform_id = (platform_id or "").strip()
        self.max_len = max(200, int(max_len or DEFAULT_MAX_LEN))

    @property
    def has_targets(self) -> bool:
        return bool(self.group_targets or self.private_targets)

    # ---------------- 路由 ----------------
    def _detect_platform(self) -> str:
        if self.platform_id:
            return self.platform_id
        try:
            for inst in self.context.platform_manager.platform_insts:
                meta = inst.meta()
                if meta.name in QQ_PLATFORM_TYPES:
                    return meta.id
        except Exception as exc:  # pragma: no cover - 仅运行时
            astrbot_logger.warning(f"检测 QQ 平台失败: {exc}")
        return ""

    def _build_session(self, target: str, is_group: bool) -> MessageSesion | None:
        target = (target or "").strip()
        if not target:
            return None
        if not target.isdigit() and target.count(":") >= 2:
            platform_name, type_name, session_id = target.split(":", 2)
            try:
                msg_type = MessageType(type_name)
            except ValueError:
                try:
                    msg_type = MessageType[type_name]
                except (KeyError, ValueError):
                    logger.warning("无法解析消息类型: %s", type_name)
                    return None
            return MessageSesion(
                platform_name=platform_name,
                message_type=msg_type,
                session_id=session_id,
            )
        platform = self._detect_platform()
        if not platform:
            logger.warning("未找到可用的 QQ 平台实例，无法推送到 %s", target)
            return None
        return MessageSesion(
            platform_name=platform,
            message_type=MessageType.GROUP_MESSAGE if is_group else MessageType.FRIEND_MESSAGE,
            session_id=target,
        )

    # ---------------- 发送 ----------------
    async def send(self, text: str) -> bool:
        """推送到所有目标；任一目标成功即返回 True。"""
        chunks = split_text(text, self.max_len)
        if not chunks:
            return False
        if not self.has_targets:
            logger.warning("未配置推送目标，跳过发送")
            return False

        any_ok = False
        for target in self.group_targets:
            if await self._send_target(target, True, chunks):
                any_ok = True
        for target in self.private_targets:
            if await self._send_target(target, False, chunks):
                any_ok = True
        return any_ok

    async def _send_target(self, target: str, is_group: bool, chunks: list[str]) -> bool:
        session = self._build_session(target, is_group)
        if session is None:
            return False
        ok = True
        for chunk in chunks:
            try:
                sent = await StarTools.send_message(session, MessageChain().message(chunk))
                if not sent:
                    ok = False
                    astrbot_logger.error(f"推送失败（{target}）：平台 {session.platform_name} 不可用")
            except Exception as exc:
                ok = False
                astrbot_logger.error(f"推送异常（{target}）：{exc}")
        return ok


def _clean_targets(targets: Iterable[str] | None) -> list[str]:
    if not targets:
        return []
    if isinstance(targets, str):
        targets = [targets]
    result: list[str] = []
    for item in targets:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result
