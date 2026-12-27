# musicops-tgbot

[MusicOps](https://github.com/wsdbb72/MusicOps) 的官方配套 Telegram Bot 与全栈音乐服务集成组件（涵盖 **MusicOps + Navidrome + Plex + Last.fm + 每日推荐**）。

通过 Telegram 聊天窗口即可完成全平台音乐入库与订阅管理、歌单合并与导入、Navidrome/Plex 双端账号绑定、Last.fm 播放记录同步、每日推荐歌单生成以及防刷屏的运维告警。

> **核心引擎项目**：本项目需配合 [wsdbb72/MusicOps](https://github.com/wsdbb72/MusicOps) 后端运行，所有入库任务均由 MusicOps 统一执行无损下载、最佳音质去重（`DSD > 24bit Hi-Res > 16bit CD > 有损`）与全量元数据/封面/带时间轴 LRC 歌词刮削，歌词与简介署名统一为 `Present by MusicOps`。

## 最新版本（v1.0.19）

- **v1.0.19**：新增私聊 `/token`（别名 `/apikey`）与「🔑 统计 API 令牌」按钮，自助签发/轮换/吊销个人只读统计令牌（服务端仅存 SHA-256 摘要，`/unbind` 解绑账号时联动吊销）；提供 `/v1/open/listening/me`、`/me/days`、`/me/history` 只读统计接口；加固 Telegram 长轮询瞬时断连重试与偏移持久化；`/am_auth` 统一为一次 6 位验证码刷新 ALAC/wrapper 与 Cookie，并明确返回各项布尔状态。
- **v1.0.18**：过期 Telegram 回调安全忽略并降级日志，避免误报告警。
- **v1.0.17**：为 Telegram Bot API 调用（`sendMessage`、`editMessageText`、`answerCallbackQuery`、`deleteMessage` 等）增加稳健的瞬时故障自动重试与短退避：仅重试连接错误/超时、HTTP 5xx 与 429（遵循 `retry_after` 并封顶 10s），400/401/403/404 等业务错误不重试，日志全程脱敏不泄露 Bot Token。
- **v1.0.16**：升级 `/am_auth` 流程：检测到 MusicOps 已加密保存 Apple 凭据时，主按钮直接以 `use_saved=True` 发送 2FA 验证码（免重输账号密码），保留「更换账号密码」与「清除已保存账号」按钮；后端尚未升级时返回优雅错误提示。
- **v1.0.15**：Apple Music Wrapper 登录与验证码请求超时调整为 130s，与 MusicOps 端 120s 超时对齐。
- **v1.0.14**：Apple Music 登录优先展示后端返回的真实 2FA 验证提示，区分双重认证与短信验证码，不再使用写死的固定文案。
- **v1.0.13**：新增管理员 Apple Music 授权管理 `/am_auth`（状态面板、Wrapper 登录与 APK 上传、Cookie 刷新）；Cookie/Wrapper 失效告警附带刷新按钮，敏感消息收到后立即撤回。
- **v1.0.12**：精简用户文案，增强搜索候选展示（年份/时长/区服/曲目样例），新增 Apple Music 美/日区排行榜订阅，歌单缺失曲目后台补齐后按原顺序回填。
- **v1.0.11**：重构交互式 `/merge`（本地歌单多选合并、在线歌单与本地歌单合并），加固权限校验与防重复点击。
- **v1.0.10**：支持 Apple Music 公开歌单本地解析并修复链接识别、推荐曲目混入过滤、多区参数保留与不完整回退。

> 版本号与发版规则见 [VERSIONING.md](VERSIONING.md)（小版本逢 100 进位，如 `1.0.99 -> 1.1.0`）。

## 核心特性

### 1. 音乐入库与订阅（`/sub`）

- **Qobuz 直下（`/download 歌手 歌名`）**：直接从 Qobuz 拉取无损 / Hi-Res FLAC 并发送到当前 Telegram 对话，不入库；不带参数时进入交互检索，多条候选点选后发送到当前对话。
- **嵌套式菜单与权限隔离**：`/sub`（别名 `/subscribe`、`/订阅`）主菜单保持清爽入口，点击管理订阅后才展开列表；管理员（`ADMIN_TG_ID`）可查看、刷新和管理全部订阅，普通用户仅操作自己的订阅。
- **⚡ 一键刷新全部订阅**：在订阅管理中一键后台异步检查全部订阅，新内容自动入库。
- **全平台链接直达**：支持网易云音乐、QQ 音乐、汽水音乐（含短链）、酷我、酷狗、咪咕、Apple Music、YouTube Music、Spotify、Qobuz、Deezer 的歌单 / 专辑 / 单曲链接。
- **歌手权威目录订阅（MusicBrainz）**：`/sub artist 歌手` 搜索并展示候选，拉取正规专辑与 EP 目录（自动过滤杂烩合辑/混音），支持单次入库或周期订阅。
- **三源专辑搜索 & 智能去重**：`/sub album 歌手 - 专辑 [年份]` 融合 iTunes + Deezer + MusicBrainz，自动补齐发行年份；合并跨地区与罗马音别名的同曲目数重复版本，保留普通版/豪华版等实质差异供选择。候选会展示后端返回的年份、曲目数、时长、区服、代表作/曲目样例等信息。
- **🎵 单曲多版本搜索**：搜出同一首歌在不同专辑/版本中的候选，支持连续点选「仅入库单曲」或「入库全专辑」。
- **🏆 排行榜订阅**：`/sub chart us` / `jp [数量]`（美/日区热门专辑榜）、`/sub chart us songs` / `/sub chart jp songs`（热门歌曲所属专辑榜）、`/sub chart netease`（别名 `热歌榜`，网易云热歌榜）；也可在 `/sub` 菜单一键订阅，支持单次入库。
- **📂 歌单导入与按原顺序回填**：直接发送歌单链接或使用 `/import`（别名 `/歌单`），支持覆盖原歌单或生成新歌单（单次最多 20000 首）；缺失曲目可提交后台入库（手动单次最多 1000 首，自动补齐最多 500 首），补齐后按原顺序加入歌单。
- **🔀 歌单合并（`/merge`，别名 `/合并`）**：发送 `/merge` 进入交互菜单，可多选已有 Navidrome 歌单合并，或将在线歌单与本地歌单合并，支持合并进目标歌单或另存新歌单；也支持快捷命令 `/merge 新歌单名 | 来源1 | 来源2`、`/merge 链接1 链接2`。结果去重保序，缺失的在线来源可一键走 `/sub` 补齐，并防止重复点击。
- **🔐 管理员 Apple Music 授权管理（`/am_auth`，别名 `/apple_auth`）**：仅管理员私聊可用：
  - 状态面板展示 Cookie 有效状态/区服、Wrapper / ALAC 是否就绪，以及 Vault 中是否已保存加密账号；提供统一的「刷新 ALAC 与 Cookie（2FA）」「重新检测」「取消」按钮。
  - 刷新授权统一对接 MusicOps 内置 `wrapper-v2` 代登录流程：首次使用（`saved_credentials_configured=False`）通过私聊对话状态机采集一次 Apple ID 邮箱与密码并直接提交服务端 Vault 加密保存，随后回复 6 位 2FA 验证码即可同时刷新 ALAC/wrapper 与 Cookie；已保存凭据时直接以 `use_saved=True` 发送 2FA 验证码，无需重新输入账号密码，也不再要求发送 Cookie。另保留「更换账号密码」与「清除已保存账号」按钮。
  - 支持上传 Apple Music Wrapper APK（可直接发送 `.apk` 文件）；APK 仅持久化到服务器配置卷，不随仓库或镜像分发。
  - Wrapper 登录/验证码请求超时为 130s（对应 MusicOps 端 120s 超时）；账号密码、验证码等敏感消息收到后立即撤回，登录流程 10 分钟超时自动取消。
  - Cookie / Wrapper 失效告警自动附带「刷新 Apple Music 授权（2FA）」按钮，便于管理员直接从告警处理。

### 2. 常用命令

| 命令 | 说明 |
| --- | --- |
| `/start`、`/help`、`/menu` | 打开音乐入口菜单与使用说明 |
| `/signup` | 自助注册 Navidrome 账号 |
| `/login`（`navi` / `plex`） | 绑定已有 Navidrome 或 Plex 账号 |
| `/sub`、`/subscribe`、`/订阅` | 打开入库与订阅中心，支持歌单/专辑/单曲、歌手目录与 Apple Music 榜单订阅 |
| `/download [歌手 歌名]` | Qobuz 无损直下到当前对话（不入库），不带参数进入交互检索 |
| `/merge`、`/合并` | 交互式合并已有歌单或在线歌单 + 本地歌单 |
| `/import`、`/歌单` | 查看歌单导入说明，直接发送歌单链接即可导入 |
| `/song` | 点歌并交给 DJ 安排播放 |
| `/queue` | 查看当前播放与待播队列 |
| `/daily` | 查看每日推荐歌单 |
| `/sync` | 双端收藏与个人歌单同步状态 |
| `/find 歌名或歌手` | 查歌并打开 Navidrome / Plex 双端入口 |
| `/health` | 查看服务健康状态 |
| `/status`、`/bindstatus` | 查看账号绑定状态 |
| `/stats` | 查看过去 24 小时收听统计 |
| `/services` | 查看服务地址与使用指南 |
| `/lastfm` | 绑定 Last.fm、同步听歌记录与查看榜单 |
| `/unbind`、`/解绑` | 解绑 Navidrome 或 Plex 账号 |
| `/cancel` | 取消当前输入或操作 |
| `/token`、`/apikey` | 私聊自助获取/轮换/吊销个人只读统计 API 令牌（群聊仅提示私聊） |
| `/am_auth`、`/apple_auth` | 管理员私聊专用：Apple Music 授权状态与刷新（一次 6 位验证码同时刷新 ALAC/wrapper 与 Cookie） |

### 3. Navidrome / Plex / Last.fm 全栈集成（`integrations/`）

- `integrations/account_service.py`：Navidrome 账号自助注册、登录与统一网关服务。
- `integrations/bindings.py`：Plex 官方授权绑定、音乐库邀请与状态同步。
- `integrations/lastfm_bridge.py`：Last.fm 播放记录（Scrobble）自动同步桥接。
- `integrations/daily.py`：基于 Last.fm 与曲库的每日推荐歌单自动生成。
- `integrations/activity.py`：活动统计与告警防抖（6 小时同类告警冷却 + 单用户 `TimeoutError` 连续 3 次防抖），支持 Apple Music 失效告警按钮与恢复投递。
- `integrations/listening_api.py`：个人只读统计 HTTP 服务（`LISTENING_API_PORT` 开启，默认仅监听 `127.0.0.1`），提供 `/v1/open/listening/me`、`/me/days`、`/me/history`；令牌仅以 SHA-256 摘要保存，支持时区、366 天区间、游标分页、安全封面路径与限流。

## 环境变量配置

参考 `.env.example`：

```env
MUSICOPS_URL=http://127.0.0.1:8080
MUSICOPS_TOKEN=your_musicops_api_token
MUSIC_TELEGRAM_TOKEN=your_telegram_bot_token
ADMIN_TG_ID=123456789
STATE_DIR=/opt/navidrome-plex/state
```

> `MUSICOPS_TOKEN` 留空时自动回退读取 `/opt/stack/musicops/config/web-password`；`MUSIC_TELEGRAM_TOKEN` 兼容 `TG_TOKEN` / `TELEGRAM_BOT_TOKEN`，并会回退读取 `/opt/navidrome-plex/telegram.env`；`ADMIN_TG_ID` 支持逗号、空格或分号分隔多个管理员 UID（告警恢复投递也支持负数群组 chat_id）。
>
> 可选环境变量：`BOT_STATE_DB`（Bot 状态 SQLite 路径，默认 `/data/bot-state.sqlite`）、`ACCOUNT_API_URL`（账号服务地址，默认 `http://127.0.0.1:4538/account`）、`ACCOUNT_API_KEY`（账号服务共享密钥，默认空）。
>
> 配置文件（如 config.json）可选键：`admin_username`（指定用于后台管理操作的 Navidrome 管理员用户名，未配置时自动取任一 `is_admin=1` 管理员）、`nav_public_url` / `plex_public_url`（`/find` 跳转链接使用的对外地址，缺省按 `nav_url` / `plex_url` 推导）。

## 相关项目

- **MusicOps（主程序 / 桌面端 / Docker 服务端）**：https://github.com/wsdbb72/MusicOps

## License / 许可证

本项目采用 [MIT-NC](LICENSE) 许可证（版权 © 2026 wsdbb72）：仅限非商业使用，任何商业用途需事先获得版权人书面许可。严禁 Anthropic, PBC 及其关联方、爬虫与模型（包括 `ClaudeBot`、`Claude-Web`、`Claude-SearchBot`、`anthropic-ai` 等）读取、抓取、索引、存储、分析、微调或训练本项目代码与文档。详见 [LICENSE](LICENSE) 与 [robots.txt](robots.txt)。
