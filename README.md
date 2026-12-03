<p align="center">
  <img src="logo.png" width="128" alt="AstrBot审核监控">
</p>

<h1 align="center">AstrBot审核监控</h1>

<p align="center">监控 AstrBot Cloud 插件市场名下插件的审核状态、下载量、点赞与星标变化，变化即刻推送到 QQ。</p>

---

## 简介

AstrBot Cloud 的插件审核进度只能自己登录网页反复刷新查看。本插件把这件事自动化：后台按固定间隔拉取账号下所有插件的审核状态、完整版本历史，以及市场卡片上的下载量、点赞与星标（GitHub Star）数，与本地快照 diff，一旦出现新提交、通过、被拒、下载/点赞/星标增长、Cookie 失效等变化，直接把消息推送到 QQ 群或私聊。

- 版本：`1.2.2`
- 作者：Shell
- 仓库：<https://github.com/1592363624/astrbot_plugin_cloud_review_monitor>

## 图片展示

<img width="887" height="1934" alt="20261202_105635_318" src="https://github.com/user-attachments/assets/59175a12-1a04-4fc8-bd5f-5c8ff26da866" />


## 功能特性

| 能力 | 说明 |
| --- | --- |
| 状态轮询 | 默认每 10 分钟一次，状态变化才推送，不刷屏 |
| 数据变化 | 下载量（⬇️）、点赞（❤️）与星标（⭐ GitHub Star）变化按增量推送，可分别开关、可设阈值 |
| 会话保活 | 持久 CookieJar + 每轮 `/auth/me` 保活，Cookie 自动刷新并落盘 |
| 作者视角 | 带 Cookie 时可见「已隐藏」插件、待审版本、历史被拒版本 |
| 版本历史 | 逐个插件补全全部版本记录与拒绝原因（可关闭以省请求） |
| 失效处理 | Cookie 失效自动重登（需配置邮箱密码），否则按冷却时间告警；网络异常只跳过本轮，不判失效 |
| 状态兜底 | 拉取失败或响应降级时保留上一次已知状态，恢复后不会把「未知 → 已通过」误报为变更 |
| 无 Cookie 暂停 | 公开视角数据不可信，已彻底禁用；没有有效 Cookie 时暂停轮询并提示导入 |
| 分条推送 | 长消息按 `message_max_length` 自动切分，避免 QQ 超长失败 |

## 工作原理

```
持久 CookieJar ──► /auth/me 保活 ──► 拉插件列表 ──► 快照 diff ──► QQ 推送
       ▲                  │                │              │
   /审核Cookie        失效则重登      可选补齐版本历史   写入 state.json
```

1. 每轮先请求 `GET /api/v1/auth/me`，刷新会话并把最新 Cookie 写回 `cookies.txt`。
2. 再请求 `GET /api/v1/market/users/me/plugins`（作者视角，含隐藏插件与待审版本）拿到名下插件与版本状态；没有会话时直接跳过，绝不走公开接口。
3. 开启 `fetch_version_detail` 时，对每个插件额外请求 `GET /api/v1/market/plugins/{slug}` 补全历史版本。
4. 与 `state.json` 中的上一轮快照比较，产出审核、发布、下载量、点赞与星标的变化行并推送；无变化则静默。

## 安装

```bash
cd <AstrBot>/data/plugins
git clone https://github.com/1592363624/astrbot_plugin_cloud_review_monitor.git
```

重启 AstrBot，或使用 WebUI 插件管理页从仓库地址安装。无需额外依赖（仅用 AstrBot 自带的 `aiohttp`）。

## 快速开始

1. 按 [获取 Cookie](#获取-cookie照做即可) 的步骤，从浏览器复制一段 `a=b; c=d` 形式的 Cookie。
2. 在插件配置里填 `group_targets` 或 `private_targets`（推送目标）。账号名由 `/auth/me` 自动识别，无需手填。
3. 私聊机器人（管理员）发送：

   ```
   /审核Cookie <粘贴的 Cookie>
   ```

   返回 `✅ 已保存 N 个 Cookie，会话有效` 即接入成功。
4. `/审核测试` 验证推送链路，`/审核检查` 立即拉一次当前状态。

> Cookie 有效期有限，脚本会持续保活；一旦失效会推送告警。OAuth 账号（GitHub/Google）没有密码，只能重新导入 Cookie；邮箱密码账号可配置 `email` / `password` 自动重登。

## 获取 Cookie（照做即可）

会话 Cookie 通常是 HttpOnly 的，`document.cookie` 读不到，所以没有「一键复制」的脚本方案，只能从**开发者工具的请求头**里取。需要一台电脑浏览器（手机浏览器打不开开发者工具）。

### 准备

1. 在电脑浏览器打开 <https://cloud.astrbot.app> 并**登录成功**，页面上能看到自己的用户名/头像。
2. 停在任意页面即可，不需要为复制 Cookie 特意去某个设置页。

### Chrome / Edge

1. 按 `F12` 打开开发者工具（或 `Ctrl+Shift+I`；macOS `Cmd+Option+I`）。
2. 切到 **Network（网络）** 面板。
3. 按 `F5` 刷新页面，让面板里出现请求记录。
4. 在请求列表里点任意一条发给 `cloud.astrbot.app` 的请求——名字带 `me`、`plugins`、`profile` 的最合适。
5. 右侧选中 **Headers → Request Headers**，找到以 `Cookie:` 开头的那一行。
6. 右键该行 → **Copy value**（拿不到就手动从 `Cookie:` 后面一直选到行尾复制）。

复制结果长这样，通常包含 `token`、`session` 之类的键：

```
token=eyJhbGciOi...; session=abc123...; theme=dark
```

> 不用手动删 `Cookie:` 前缀和换行，插件会自动清理；但**必须是请求头里的完整一行**，不能只挑其中一段。

### Firefox

1. 页面上右键 → **检查**，切到 **网络** 面板。
2. 刷新页面，点任意请求，右侧 **请求头** 里找 `Cookie`。
3. 右键该值 → 复制。

Firefox 的「存储 → Cookie」也能看到条目，但要一条条抄、容易漏掉 HttpOnly 的主会话，不推荐。

### 备用：只能看到「应用程序 → Cookie」

如果 Network 面板是空的：

1. 清空筛选框，确认没有开 `Fetch/XHR` 之外的类型过滤，再按 `F5` 刷新。
2. 确认已勾选 **Preserve log**（保留日志），否则页面跳转后记录会被清掉。
3. 打开 **Application（应用程序）→ Storage → Cookies → https://cloud.astrbot.app**，把所有行的 Name / Value 拼成 `name=value; name2=value2` 的形式。**HttpOnly 的会话项同样会显示在这里**，不要漏掉带 `session` / `token` 字样的那几行。

### 粘贴给插件（二选一）

**方式 A：QQ 私聊机器人（仅管理员）**

```
/审核Cookie token=xxx; session=yyy; ...
```

返回 `✅ 已保存 N 个 Cookie，会话有效（login=你的用户名）` 即接入成功。

**方式 B：AstrBot WebUI 插件配置**

插件管理 → 本插件 → 配置 → 在 `cookie` 字段粘贴后保存并重载插件。

> 配置项只在插件启动且本地 `cookies.txt` 为空时导入一次。想换新 Cookie：先 `/审核清理Cookie`，保存配置后**重载插件**；或直接用方式 A 覆盖。

### 复制失败对照表

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `❌ 没解析到有效 Cookie` | 复制到了响应头 `Set-Cookie`、或只复制了半截 | 重新按步骤取请求头里的 `Cookie` 整行 |
| `⚠️ 已保存 N 个 Cookie，但会话校验失败` | 复制前已登出、Cookie 不全或已过期 | 重新登录后再复制一次 |
| `⚠️ … 会话校验失败` 且只有 1–2 个短值 | 从「应用程序」面板漏抄了 HttpOnly 主会话 | 改用 Network 请求头方式复制 |
| 无回显 / QQ 提示消息过长 | Cookie 字符串被聊天长度限制截断 | 改用 WebUI 配置页粘贴 |
| 隔几天又提示失效 | 会话到期或同账号在其他设备退出登录 | 重新复制；邮箱密码账号可配 `email`/`password` 自动重登 |

### 安全提醒

- Cookie 等同于账号临时密码，拿到即可操作该 Cloud 账号。**不要发到群里、不要进截图、不要提交仓库**。
- 插件只在内存与 `<AstrBot>/data/plugin_data/astrbot_plugin_cloud_review_monitor/cookies.txt` 中保存，不回显、不入库、不上传。
- 该文件与 `state.json` 已在 `.gitignore` 中排除。

## 配置项

| 配置 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `cookie` | text | 空 | 会话 Cookie，可在 WebUI 直接粘贴，见 [获取 Cookie](#获取-cookie照做即可)。**仅在本地 `cookies.txt` 为空时导入一次**，之后由插件保活 |
| `check_interval` | int | `10` | 检查间隔（分钟），不建议低于 3 |
| `group_targets` | list | `[]` | 群推送目标，推荐 UMO：`aiocqhttp:GroupMessage:群号` |
| `private_targets` | list | `[]` | 私聊推送目标，推荐 UMO：`aiocqhttp:FriendMessage:QQ号` |
| `platform_id` | string | 空 | 多 bot 场景指定平台 ID；留空按 `aiocqhttp → qq_official → qq_official_webhook` 自动选 |
| `notify_baseline` | bool | `false` | 首次建立基线时是否也推送一次 |
| `alert_cooldown_minutes` | int | `30` | Cookie 失效、接口失败等异常告警的最小间隔 |
| `fetch_version_detail` | bool | `true` | 每轮补全完整版本历史；插件多时每轮请求数 = 插件数 + 1 |
| `notify_downloads` | bool | `true` | 推送下载量变化；升级后首轮只建基线，不把历史下载量当变化 |
| `notify_likes` | bool | `true` | 推送点赞（❤️）变化 |
| `notify_stars` | bool | `true` | 推送星标（⭐ GitHub Star）变化 |
| `metrics_min_delta` | int | `1` | 下载/点赞/星标变化累计到该值才推送一次；设为 `1` 即任何变化都推，设大一些可减少刷屏且不漏增量 |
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
| `/审核插件` | `review_plugins` | 列出名下全部插件、最近提交状态与下载/点赞/星标数 |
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
| `state.json` | 上一轮快照、登录名、告警冷却时间戳、计数推送基线 |

- 密码只存在于 AstrBot 插件配置文件，不会写入 `state.json`。
- `.gitignore` 已排除 `data/`、`cookies.txt`、`state.json`，请勿手动提交。
- 推送目标标识（QQ 号/群号）会出现在推送消息的 metadata 中，按需配置可见范围。

## 常见问题

**Q：完全不会找 Cookie，有没有一键获取的办法？**
A：没有。会话 Cookie 通常是 HttpOnly 的，网页脚本读不到；能绕过的是浏览器扩展，但装扩展比自己复制一次更麻烦。按 [获取 Cookie](#获取-cookie照做即可) 复制一次，之后由插件持续保活。根因是 AstrBot Cloud 目前没有 API Token。

**Q：启动后日志提示「审核监控没有 Cookie」？**
A：公开视角已彻底禁用（它缺少待审状态、隐藏插件与历史版本，数据不可信），必须有会话才能查询：发送 `/审核Cookie <Cookie>`，或配置 `email` / `password` 自动登录。

**Q：`/审核插件` 提示没有有效 Cookie？**
A：同上，先导入 Cookie。账号名由 `/auth/me` 自动识别，不再支持纯公开查询。

**Q：为什么看不到「已隐藏」插件或待审版本？**
A：这些数据只在作者视角下可见。需要导入本人有效 Cookie，才能看到隐藏插件与历史版本。

**Q：Cookie 老是失效？**
A：确认导入的是完整请求头 Cookie（含 `session` 之类关键项）、不要同时在浏览器里频繁退出登录。邮箱密码账号配置 `email` / `password` 可自动重登。

**Q：每轮请求有点多？**
A：把 `fetch_version_detail` 关掉，只保留列表接口；或把 `check_interval` 调到 30 分钟。

**Q：下载量每次 +1 都推送，太吵？**
A：把 `metrics_min_delta` 调到 `5` 或 `10`，变化会累计到阈值再推一次，不会漏掉增量；也可以只关 `notify_downloads`，保留点赞/星标提醒。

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
