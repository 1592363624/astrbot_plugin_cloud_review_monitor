"""持久 Cookie 存储：Netscape cookies.txt 格式。

只用标准库，便于脱离 AstrBot 离线单测。
写入走「临时文件 + os.replace」，避免进程被杀时写坏文件。
"""

from __future__ import annotations

import os
import time
from email.utils import parsedate_to_datetime

DEFAULT_DOMAIN = ".astrbot.app"
SESSION_EXPIRY = 0


def domain_matches(host: str, domain: str) -> bool:
    """RFC 6265 域匹配：.astrbot.app 匹配所有子域，裸域只精确匹配。"""
    host = (host or "").lower().strip(".")
    domain = (domain or "").lower()
    if not host or not domain:
        return False
    if domain.startswith("."):
        base = domain.lstrip(".")
        return host == base or host.endswith("." + base)
    return host == domain


def _parse_expires(raw: str) -> int:
    try:
        return int(parsedate_to_datetime(raw).timestamp())
    except (TypeError, ValueError, OverflowError):
        return SESSION_EXPIRY


class CookieStore:
    """极简 CookieJar：按域/路径匹配，会话 Cookie 也落盘（重启后可继续保活）。"""

    def __init__(self, path: str):
        self.path = path
        self._cookies: dict[tuple[str, str, str], dict] = {}

    # ---------------- 持久化 ----------------
    def load(self) -> None:
        self._cookies.clear()
        if not self.path or not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.rstrip("\r\n")
                if not line.strip():
                    continue
                if line.startswith("#") and not line.startswith("#HttpOnly_"):
                    continue
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_") :]
                parts = line.split("\t")
                if len(parts) < 7:
                    continue
                domain, _flag, path, secure, expires, name, value = parts[:7]
                try:
                    exp = int(float(expires))
                except ValueError:
                    exp = SESSION_EXPIRY
                self._cookies[(domain, path or "/", name)] = {
                    "domain": domain,
                    "path": path or "/",
                    "secure": secure.strip().upper() == "TRUE",
                    "expires": exp,
                    "name": name,
                    "value": value,
                }

    def save(self) -> None:
        if not self.path:
            return
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        now = time.time()
        lines = [
            "# Netscape HTTP Cookie File",
            "# 由 AstrBot 插件审核监控维护，可被 curl --cookie 直接复用",
            "",
        ]
        for key in sorted(self._cookies):
            item = self._cookies[key]
            if item["expires"] and item["expires"] < now:
                continue
            lines.append(
                "\t".join(
                    [
                        item["domain"],
                        "TRUE" if item["domain"].startswith(".") else "FALSE",
                        item["path"],
                        "TRUE" if item["secure"] else "FALSE",
                        str(int(item["expires"])),
                        item["name"],
                        str(item["value"]),
                    ]
                )
            )
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, self.path)

    # ---------------- 读写 ----------------
    def set_cookie(
        self,
        name: str,
        value: str,
        domain: str = DEFAULT_DOMAIN,
        path: str = "/",
        secure: bool = True,
        expires: int = SESSION_EXPIRY,
    ) -> None:
        name = (name or "").strip()
        if not name:
            return
        self._cookies[(domain, path or "/", name)] = {
            "domain": domain,
            "path": path or "/",
            "secure": bool(secure),
            "expires": int(expires or 0),
            "name": name,
            "value": value,
        }

    def __len__(self) -> int:
        return len(self._cookies)

    def has_cookies(self) -> bool:
        now = time.time()
        return any(
            (not c["expires"] or c["expires"] >= now) for c in self._cookies.values()
        )

    def clear(self) -> None:
        self._cookies.clear()
        if self.path and os.path.exists(self.path):
            try:
                os.remove(self.path)
            except OSError:
                pass

    def header_for(self, host: str, path: str = "/") -> str:
        """拼出可直接放进 Cookie 头的字符串；长路径优先，符合浏览器行为。"""
        now = time.time()
        picked: list[tuple[int, str, str]] = []
        for item in self._cookies.values():
            if item["expires"] and item["expires"] < now:
                continue
            if not domain_matches(host, item["domain"]):
                continue
            if not path.startswith(item["path"]):
                continue
            picked.append((-len(item["path"]), item["name"], item["value"]))
        picked.sort()
        return "; ".join(f"{name}={value}" for _, name, value in picked)

    def update_from_set_cookie(self, raw: str, request_host: str) -> bool:
        """解析单条 Set-Cookie 并写入；返回是否发生变化。"""
        if not raw:
            return False
        segments = [seg.strip() for seg in raw.split(";")]
        if not segments or "=" not in segments[0]:
            return False
        name, _, value = segments[0].partition("=")
        name = name.strip()
        if not name:
            return False

        domain = ""
        path = "/"
        secure = False
        expires = SESSION_EXPIRY
        for seg in segments[1:]:
            key, _, val = seg.partition("=")
            key = key.strip().lower()
            val = val.strip()
            if key == "domain" and val:
                domain = val if val.startswith(".") else "." + val.lstrip(".")
            elif key == "path" and val:
                path = val
            elif key == "secure":
                secure = True
            elif key == "expires" and val:
                expires = _parse_expires(val)
            elif key == "max-age" and val:
                try:
                    expires = int(time.time()) + int(val)
                except ValueError:
                    pass

        host = (request_host or "").split(":")[0].lower()
        if not domain:
            domain = host or DEFAULT_DOMAIN
        if expires == SESSION_EXPIRY and name.lower() in {"session", "sessionid"}:
            expires = SESSION_EXPIRY

        # 服务端删除 Cookie（空值 + 过期）时同步清掉本地记录
        if value == "" and expires and expires < time.time():
            self._cookies.pop((domain, path, name), None)
            return True

        existed = self._cookies.get((domain, path, name))
        if existed and existed["value"] == value and existed["expires"] == expires:
            return False
        self.set_cookie(name, value, domain=domain, path=path, secure=secure, expires=expires)
        return True

    def import_header(self, raw: str, domain: str = DEFAULT_DOMAIN, path: str = "/") -> int:
        """导入浏览器复制出来的 Cookie 字符串（a=b; c=d）或整段 Cookie 头。"""
        text = (raw or "").strip()
        if not text:
            return 0
        if text.lower().startswith("cookie:"):
            text = text[7:]
        text = text.replace("\r", " ").replace("\n", " ").strip()
        count = 0
        for chunk in text.split(";"):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            name, _, value = chunk.partition("=")
            name, value = name.strip(), value.strip()
            if not name:
                continue
            self.set_cookie(name, value, domain=domain, path=path)
            count += 1
        if count:
            self.save()
        return count
