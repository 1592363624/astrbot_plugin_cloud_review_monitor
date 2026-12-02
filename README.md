<p align="center">
  <img src="logo.png" width="128" alt="AstrBot审核监控">
</p>

<h1 align="center">AstrBot审核监控</h1>

<p align="center">监控 AstrBot Cloud 插件市场名下插件的审核状态，变化即刻推送到 QQ。</p>

---

## 简介

AstrBot Cloud 的插件审核进度只能自己登录网页反复刷新查看。本插件把这件事自动化：后台按固定间隔拉取账号下所有插件的审核状态与完整版本历史，与本地快照 diff，一旦出现新提交、通过、被拒、Cookie 失效等变化，直接把消息推送到 QQ 群或私聊。

- 版本：`1.1.1`
- 作者：Shell
- 仓库：<https://github.com/1592363624/astrbot_plugin_cloud_review_monitor>

## 功能特性

| 能力 | 说明 |
| --- | --- |
| 状态轮询 | 默认每 10 分钟一次，状态变化才推送，不刷屏 |
| 会话保活 | 持久 CookieJar + 每轮 `/auth/me` 保活，Cookie 自动刷新并落盘 |
| 作者视角 | 带 Cookie 时可见「已隐藏」插件、待审版本、历史被拒版本 |
| 版本历史 | 逐个插件补全全部版本记录与拒绝原因（可关闭以省请求） |
| 失效处理 | Cookie 失效自动重登（需配置邮箱密码），否则按冷却时间告警 |
| 公开兜底 | 无 Cookie 时走公开接口，至少能看已发布插件 |
| 分条推送 | 长消息按 `message_max_length` 自动切分，避免 QQ 超长失败 |

## 工作原理

```
持久 CookieJar ──► /auth/me 保活 ──► 拉插件列表 ──► 快照 diff ──► QQ 推送
       ▲                  │                │              │
   /审核Cookie        失效则重登      可选补齐版本历史   写入 state.json
```

1. 每轮先请求 `GET /api/v1/auth/me`，刷新会话并把最新 Cookie 写回 `cookies.txt`。
2. 再请求 `GET /api/v1/market/users/{login}/plugins` 拿到名下插件与版本状态。
3. 开启 `fetch_version_detail` 时，对每个插件额外请求 `GET /api/v1/market/plugins/{slug}` 补全历史版本。
4. 与 `state.json` 中的上一轮快照比较，产出变化行并推送；无变化则静默。

## 安装

```bash
cd <AstrBot>/data/plugins
git clone https://github.com/1592363624/astrbot_plugin_cloud_review_monitor.git
```

重启 AstrBot，或使用 WebUI 插件管理页从仓库地址安装。无需额外依赖（仅用 AstrBot 自带的 `aiohttp`）。

## 快速开始

1. 在浏览器登录 <https://cloud.astrbot.app>，开发者工具 → Network → 复制请求头里的完整 `Cookie`（`a=b; c=d` 格式）。
2. 在插件配置里填 `login`（Cloud 用户名），并配置 `group_targets` 或 `private_targets`。
3. 私聊机器人（管理员）发送：

   ```
   /审核Cookie <粘贴的 Cookie>
   ```

   返回 `✅ 已保存 N 个 Cookie，会话有效` 即接入成功。
4. `/审核测试` 验证推送链路，`/审核检查` 立即拉一次当前状态。

> Cookie 有效期有限，脚本会持续保活；一旦失效会推送告警。OAuth 账号（GitHub/Google）没有密码，只能重新导入 Cookie；邮箱密码账号可配置 `email` / `password` 自动重登。

## 配置项

| 配置 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `login` | string | 空 | Cloud 用户名。留空可从 `/auth/me` 自动获取，但要求已有有效 Cookie |
| `cookie` | text | 空 | 会话 Cookie。**仅在本地 `cookies.txt` 为空时导入一次**，之后由插件保活 |
| `check_interval` | int | `10` | 检查间隔（分钟），不建议低于 3 |
| `group_targets` | list | `[]` | 群推送目标，推荐 UMO：`aiocqhttp:GroupMessage:群号` |
| `private_targets` | list | `[]` | 私聊推送目标，推荐 UMO：`aiocqhttp:FriendMessage:QQ号` |
| `platform_id` | string | 空 | 多 bot 场景指定平台 ID；留空按 `aiocqhttp → qq_official → qq_official_webhook` 自动选 |
| `notify_baseline` | bool | `false` | 首次建立基线时是否也推送一次 |
| `alert_cooldown_minutes` | int | `30` | Cookie 失效、接口失败等异常告警的最小间隔 |
| `allow_public_fallback` | bool | `true` | 无 Cookie 时是否用公开接口兜底 |
| `fetch_version_detail` | bool | `true` | 每轮补全完整版本历史；插件多时每轮请求数 = 插件数 + 1 |
| `email` | string | 空 | 仅邮箱密码账号，用于 Cookie 失效后自动重登 |
| `password` | string | 空 | 同上，仅存本地配置文件，**不要提交到公开仓库** |
| `request_timeout` | int | `20` | 单次请求超时（秒） |
| `message_max_length` | int | `1500` | 单条推送最大长度，超出自动分条 |
| `base_url` | string | `https://cloud.astrbot.app` | 站点地址，仅官方域名变更时需要改 |

## 指令

所有指令仅管理员可用。

| 指令 | 别名 | 作用 |
| --- | --- | --- |
| `/审核检查` | `review_check`、`审核检查一下` | 立即拉取一次，发现变化则推送并回显 |
| `/审核状态` | `review_status` | 查看当前快照（不请求网络） |
| `/审核插件` | `review_plugins` | 列出名下全部插件及最近提交状态 |
| `/审核版本 [关键词]` | `review_versions` | 查看插件全部版本记录与拒绝原因，可按名称过滤 |
| `/审核Cookie <Cookie>` | `review_cookie` | 导入并校验 Cookie，不回显内容 |
| `/审核清理Cookie` | `review_cookie_clear` | 清除本地 Cookie 与失效标记 |
| `/审核登录` | `review_relogin` | 用配置的邮箱密码重新登录 |
| `/审核测试` | `review_test` | 发送一条测试推送，验证目标配置 |

## 审核状态映射

| 状态值 | 展示 | 图标 | 是否提醒 |
| --- | --- | --- | --- |
| `waiting` | 排队等待审核 | ⏳ | 是 |
| `pending` | 待审核 | ⏳ | 是 |
| `reviewing` | 审核中 | 🔍 | 是 |
| `wait_for_confirm` | 待人工确认 | ⚠️ | 是 |
| `approved` / `success` | 已通过 | ✅ | 终态 |
| `rejected` | 已拒绝 | ⛔ | 终态 |
| `withdrawn` | 已撤回 | 🚫 | 终态 |
| `yanked` | 已下架 | 🚫 | 终态 |
| `draft` | 草稿 | 📝 | 终态 |

`latest_submission_status` 表示**最近一次提交的终态**，不等于「正在等待审核」。当它已通过且版本号等于已发布版本时，输出会省略该行，避免出现「已发布 v1.0.2 / 待审 v1.0.2 已通过」这类矛盾文案。

## 本地数据与安全

数据目录：`<AstrBot>/data/plugin_data/astrbot_plugin_cloud_review_monitor/`

| 文件 | 内容 |
| --- | --- |
| `cookies.txt` | 会话 Cookie（权限隔离，仅本地读写，不回显、不入库） |
| `state.json` | 上一轮快照、登录名、告警冷却时间戳 |

- 密码只存在于 AstrBot 插件配置文件，不会写入 `state.json`。
- `.gitignore` 已排除 `data/`、`cookies.txt`、`state.json`，请勿手动提交。
- 推送目标标识（QQ 号/群号）会出现在推送消息的 metadata 中，按需配置可见范围。

## 常见问题

**Q：启动后日志提示「审核监控未启动：既没有 Cookie 也没有配置 login」？**
A：两种接入方式二选一：`/审核Cookie <Cookie>`，或配置 `login` 走公开查询（只能看到已发布插件）。

**Q：`/审核插件` 提示缺少 login？**
A：公开查询必须显式配置 `login`；导入有效 Cookie 后插件会从 `/auth/me` 自动补全。

**Q：为什么看不到「已隐藏」插件或待审版本？**
A：这些数据只在作者视角下可见。需要导入本人有效 Cookie，才能看到隐藏插件与历史版本。

**Q：Cookie 老是失效？**
A：确认导入的是完整请求头 Cookie（含 `session` 之类关键项）、不要同时在浏览器里频繁退出登录。邮箱密码账号配置 `email` / `password` 可自动重登。

**Q：每轮请求有点多？**
A：把 `fetch_version_detail` 关掉，只保留列表接口；或把 `check_interval` 调到 30 分钟。

## 目录结构

```
astrbot_plugin_cloud_review_monitor/
├── main.py                 # 插件入口：指令、生命周期、轮询任务
├── _conf_schema.json       # 插件配置 schema
├── metadata.yaml           # 插件元数据
├── logo.png                # 插件图标（512×512，透明背景）
├── services/
│   ├── cloud_client.py     # Cloud 只读客户端、状态映射、文案渲染
│   ├── cookie_store.py     # CookieJar 持久化与导入解析
│   ├── monitor.py          # 轮询编排、快照 diff、报告生成
│   └── notifier.py         # QQ 推送、UMO 路由、长文分条
└── tests/
    └── test_monitor.py     # 离线单测（含本地 HTTP 桩）
```

## 开发与测试

```bash
# 纯离线，不需要真实 Cookie
python -m unittest discover -s tests -v
```

`services/` 不导入 `astrbot`，因此可以脱离 AstrBot 运行时做单测；`notifier.py` 与 `main.py` 依赖 AstrBot 运行时，需在实例内验证。

## 许可

MIT
