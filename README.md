# musicops-tgbot

[MusicOps](https://github.com/wsdbb72/MusicOps) 的官方配套 Telegram Bot 与全栈音乐服务集成组件（涵盖 **MusicOps + Navidrome + Plex + Last.fm + 每日推荐 + 排行榜维护 + 漫画助手**），与 [musicops-backend](https://github.com/wsdbb72/musicops-backend) 共同构成 MusicOps 三件套。

通过 Telegram 聊天窗口即可完成全平台音乐入库与订阅管理、歌单合并与导入、Navidrome/Plex 双端账号绑定、个人 API 令牌管理、订阅入库私聊通知、排行榜自动建单与按月归档、Last.fm 播放记录同步、每日推荐歌单生成以及防刷屏的登录态与运维巡检告警。

> **核心引擎项目**：本项目需配合 [wsdbb72/MusicOps](https://github.com/wsdbb72/MusicOps) 后端运行，所有入库任务均由 MusicOps 统一执行无损下载、最佳音质去重（`DSD > 24bit Hi-Res > 16bit CD > 有损`）与全量元数据/封面/带时间轴 LRC 歌词刮削。
>
> **三件套关系**：
> - [wsdbb72/MusicOps](https://github.com/wsdbb72/MusicOps)：核心入库引擎（下载 / 去重 / 元数据刮削 / 订阅队列 / 个人令牌接口）。
> - **wsdbb72/musicops-tgbot（本项目）**：Telegram Bot 与账号服务，负责 `/token` 令牌签发、Navidrome / Plex 绑定、听歌事件采集、订阅同步与私聊通知。
> - [wsdbb72/musicops-backend](https://github.com/wsdbb72/musicops-backend)：独立门户后端 + React 前端（`https://musicops.example.com/user`），提供音乐广场、个人订阅、排行榜、深度报告中心（日报 / 周报 / 月报 / 季报 / 年报）与全站公告。

## 最新版本（v1.0.56）

- **v1.0.56**：`/token` 私聊始终返回完整个人订阅令牌（`<code>完整令牌</code>`），内联键盘新增 Telegram 原生「📋 一键复制令牌」（`copy_text`）按钮；完整令牌加密落库，历史仅存摘要的令牌在首次 `/token` 时自动重新签发并保存完整值，兼容既有 `musicops-backend` 摘要校验与成功轮换逻辑；同时补充脱敏与回归测试。
- **v1.0.55**：`/token` 移除「只读统计令牌」概念与入口，统一为唯一的「🎵 个人订阅令牌」（统一登录 `musicops.example.com/user` 音乐广场、报告中心与个人订阅，并调用 MusicOps 个人订阅接口；独立 `/report` 入口已收敛为 `/user#reports`）；既有已签发的个人订阅令牌不受影响，历史只读令牌仍向下兼容但不再签发。
- **v1.0.50**：订阅歌单曲库索引改为 `catalog-map.json` + `navidrome.db` 单列索引增量合并（`catalog-map+delta`）与按主键按需补全，避免机械盘全表扫描 800MB+ 数据库导致 30 分钟超时；加固托管/订阅歌单防墓碑误改名保护与防截断 guard（仅拦截真实缩减），补全 `[tmp-*]` 自清理与 Plex 严格原序同步。
- **v1.0.47 ~ v1.0.49**：新增订阅入库完成 Telegram 私聊通知（`integrations/sub_notify.py` + `navidrome-sub-notify.timer`）及账号面板通知开关；`/token` 升级为双轨个人令牌中心，新增「🎵 播放器订阅令牌」（`track_requests:read`、`track_requests:write`）；新增管理员 `/qobuz_auth` 与 `integrations/qobuz_guard.py` + `navidrome-qobuz-guard.timer` 掉线防抖巡检。
- **v1.0.44 ~ v1.0.46**：排行榜全链路升级——5 大榜单（网易云热歌榜 + Apple Music 美/日区热门歌曲与热门专辑）支持 Navidrome/Plex 自动建单、无序号稳定置顶、自定义高清封面、当月增量并入新歌、跨自然月（`Asia/Shanghai`）自动归档（`xxx（YYYY年M月）`）及 Plex「先建后删」安全镜像；加固鉴权与跨仓契约。
- **v1.0.42 ~ v1.0.43**：新增 `/manga` 漫画入口菜单、库内订阅与新话推送（含单账号限制、频控与明文密码自动撤回）；托管歌单注释署名 `- Presented by MusicOps` 按托管范围幂等维护，不触碰用户自建歌单。
- **v1.0.36 ~ v1.0.41**：新增 `/ncm_auth` 网易云扫码登录与 Cookie 粘贴兜底、网易云 Cookie 连续失败防抖巡检；`/sub chart` 扩展支持 Apple 热门歌曲所属专辑榜与网易云热歌榜；修复每日推荐与订阅同步锁竞争及旧 RSS 域名问题。
- **v1.0.29 ~ v1.0.35**：新增管理员 `/userid` 全量绑定查询与手动绑定；新增增量听歌同步接口 `/v1/open/listening/me/sync`；全面优化普通用户交互文案、订阅暂停/恢复/分页/二次确认管理、防 `search3` 风暴与并发锁稳定性。
- **v1.0.19 ~ v1.0.28**：推出个人只读统计令牌 `/token`（带一键复制按钮与 `/unbind` 联动吊销）、`/v1/open/listening/me*` 接口、`/am_auth` 统一 2FA 刷新 ALAC/wrapper 与 Cookie、Telegram API 瞬时故障退避重试与 MIT-NC 许可证。

> 版本号与发版规则见 [VERSIONING.md](VERSIONING.md)（小版本逢 100 进位，如 `1.0.99 -> 1.1.0`）。

---

## 命令速查表

### 普通用户命令

| 命令 | 说明 |
| --- | --- |
| `/start`、`/help`、`/menu` | 打开主菜单与使用说明 |
| `/signup` | 自助注册 Navidrome 账号 |
| `/login`（`navi` / `plex`） | 绑定已有 Navidrome 或 Plex 账号 |
| `/status`、`/bindstatus` | 查看账号绑定状态与「🔔 入库通知：开/关」开关 |
| `/unbind`、`/解绑` | 解绑 Navidrome 或 Plex 账号（联动吊销个人 API 令牌） |
| `/token`、`/apikey` | 私聊打开统一的个人订阅令牌中心（可登录 `musicops.example.com/user` 与 `/report`；群聊仅提示私聊） |
| `/sub`、`/subscribe`、`/订阅` | 入库与订阅中心（歌单/专辑/单曲、歌手目录、`/sub chart` 榜单订阅、暂停/恢复/管理） |
| `/download [歌手 歌名]` | Qobuz 无损直下到当前对话（不入库），不带参数进入交互检索 |
| `/import`、`/歌单` | 查看歌单导入说明，直接发送歌单链接即可导入并按原顺序回填缺曲 |
| `/merge`、`/合并` | 交互式合并已有歌单或在线歌单 + 本地歌单 |
| `/manga`、`/漫画` | 打开漫画助手菜单（注册账号 / 绑定账号 / 订阅漫画与新话推送） |
| `/find 歌名或歌手` | 查歌并打开 Navidrome / Plex 双端入口 |
| `/daily` | 查看每日推荐歌单 |
| `/sync` | 双端收藏与个人歌单同步状态 |
| `/lastfm` | 绑定 Last.fm、同步听歌记录与查看榜单 |
| `/stats` | 查看过去 24 小时收听统计 |
| `/song` / `/queue` | 点歌交给 DJ 安排播放 / 查看当前播放与待播队列 |
| `/health` / `/services` | 查看服务健康状态 / 服务地址与使用指南 |
| `/cancel` | 取消当前输入或进行中的交互操作 |

### 管理员运维命令（仅 `ADMIN_TG_ID` 可用）

| 命令 | 说明 |
| --- | --- |
| `/userid` | 查询 TG / Navidrome / Plex 全量绑定信息，支持手动绑定（`/userid bind ...`） |
| `/am_auth`、`/apple_auth` | Apple Music 授权状态检测、Wrapper 2FA 统一刷新 ALAC 与 Cookie、上传 APK |
| `/ncm_auth`、`/netease_auth` | 网易云音乐扫码登录（风控自动中止）与聊天内粘贴 Cookie 一键更新 |
| `/qobuz_auth`、`/qobuz` | 快捷更新 Qobuz `user_auth_token`（自动撤回明文消息并实时校验） |

---

## 核心功能模块

### 1. 音乐入库与订阅（`/sub`）

- **嵌套式菜单与权限隔离**：`/sub`（别名 `/subscribe`、`/订阅`）保持清爽入口，支持分页管理、暂停/恢复、删除二次确认、一键后台异步刷新全部订阅与失败项重试；管理员可管理全部订阅，普通用户仅操作本人订阅。
- **全平台链接直达**：支持网易云音乐（含 `#/` 路由）、QQ 音乐、汽水音乐（含短链）、酷我、酷狗、咪咕、Apple Music、YouTube Music、Spotify、Qobuz、Deezer 的歌单 / 专辑 / 单曲链接。
- **歌手权威目录订阅（MusicBrainz）**：`/sub artist 歌手` 检索候选并拉取正规专辑与 EP 目录（自动过滤杂烩合辑/混音），支持单次入库或周期追更。
- **三源专辑搜索 & 单曲多版本**：`/sub album 歌手 - 专辑 [年份]` 融合 iTunes + Deezer + MusicBrainz，跨区智能去重并展示年份、曲目数、时长、区服与曲目样例；单曲搜索支持连续点选「仅入库单曲」或「入库全专辑」。
- **🏆 快捷排行榜订阅（`/sub chart`）**：支持 `/sub chart us` / `jp [数量]`（Apple Music 美/日区热门专辑榜）、`/sub chart us songs` / `jp songs`（热门歌曲所属专辑榜）、`/sub chart netease`（别名 `热歌榜`，网易云热歌榜），也可在 `/sub` 菜单一键订阅或单次入库。
- **📂 歌单导入与合并（`/import`、`/merge`）**：支持导入新歌单或覆盖原歌单（单次最多 20000 首），缺失曲目后台补齐后按原顺序回填；`/merge` 支持多选本地歌单或在线 + 本地歌单去重保序合并。
- **Qobuz 无损直下（`/download`）**：直接拉取无损 / Hi-Res FLAC 发送到当前对话，不入库。

### 2. 个人订阅令牌中心（`/token`，统一入口）

私聊发送 `/token`（别名 `/apikey`）或在账号面板进入，**始终展示完整个人订阅令牌**（`<code>完整令牌</code>`），服务端以 SHA-256 摘要供鉴权并加密保存完整令牌用于随时回显。**现已移除「只读令牌」概念，只保留唯一的「🎵 个人订阅令牌」**：

- **统一个人订阅令牌**（权限：`track_requests:read`、`track_requests:write`）：
  - 供第三方播放器（如澄听）直接向 MusicOps 提交单曲一键订阅、批量补齐歌单缺曲及查询处理进度；
  - 同时可用于登录 **MusicOps 音乐广场与报告中心（日报 / 周报 / 月报 / 季报 / 年报）**：`https://musicops.example.com/user`；
  - 仅限本人作用域，不授予管理接口权限。既有已签发的个人订阅令牌完全不受影响。
- **既有历史令牌兼容**：此前签发的「只读统计令牌」仍可继续通过 `/v1/open/listening/me*` 与音乐广场只读浏览使用，但 `/token` 不再提供其签发/切换入口；历史仅保存摘要而无法还原明文的令牌，在首次 `/token` 时自动重新签发并加密保存完整值，后续每次均可完整展示。
- **统一体验与安全联动**：内联键盘提供 Telegram 原生 **「📋 一键复制令牌」**（`copy_text`）按钮，保留重新生成 / 吊销按钮；执行 `/unbind` 解绑音乐账号时自动联动吊销名下令牌。

### 3. 订阅入库完成 Telegram 私聊通知

由 `integrations/sub_notify.py` 配合 systemd 定时器 `navidrome-sub-notify.timer` 运行：

- **按批次终态汇总**：专辑/歌单订阅在该批曲目全部到达终态后发送 1 条汇总通知（不逐首刷屏）；歌手订阅/歌单追更仅在有新增曲目入库时按批次发送，无新增不打扰。
- **部分失败清晰标注**：存在失败或未匹配曲目时标记为「部分完成」，展示已入库数 / 总数、失败数及脱敏后的简要原因。
- **私聊定向投递 & 防重**：多人订阅同一内容时分别私聊发给每位订阅者（绝不发往群聊）；基于 SQLite 持久化记录已通知批次，服务重启或重复扫描不重复推送；通知卡片附带 **「📋 查看订阅」** 快捷按钮。
- **独立用户开关**：账号状态面板新增 **「🔔 入库通知：开 / 关」** 按钮（默认开启），关闭后停止入库完成推送，不影响提交订阅时的入队回执。

### 4. 排行榜自动建单、置顶、高清封面、托管署名与月度归档

由 `integrations/refresh_apple_charts.py`、`integrations/refresh_hot_playlist.py` 与 `integrations/pin_chart_playlists.py` 协同维护：

- **覆盖 5 个核心榜单**：网易云热歌榜、Apple Music 美区热门歌曲、Apple Music 日区热门歌曲、Apple Music 美区热门专辑、Apple Music 日区热门专辑，自动同步至 Navidrome 公共歌单并镜像到 Plex 全部已绑定账号。
- **无序号稳定置顶与高清封面**：Navidrome 与 Plex 双端均采用无数字序号的稳定排序置顶，并自动生成/维护统一风格的高清自定义封面。
- **托管范围幂等署名**：仅对上述 5 个排行榜歌单及 Bot 导入/同步歌单幂等维护注释署名 `- Presented by MusicOps`，严格不修改用户自建歌单。
- **当月增量合并与自然月自动归档**：
  - 同月内每次定时刷新将新上榜曲目增量并入当月榜单（保持最新排名在前，保留本月已上榜曲目）；
  - 跨自然月（按 `Asia/Shanghai` 时区判定）自动将上月歌单归档为 `xxx（YYYY年M月）`——归档歌单取消置顶但保留封面与署名，活跃榜单切入新月继续置顶；
  - Plex 侧镜像更新采用「先建后删」机制，防止网络或服务抖动导致歌单丢失。

### 5. 漫画助手与订阅推送（`/manga`）

直接私聊发送 `/manga`（别名 `/漫画`）展示交互式选择菜单：**「📝 注册漫画账号」「🔗 绑定已有账号」「🔔 订阅漫画」**。

- **账号与权限约束**：仅已绑定音乐账号的用户或管理员可自助注册漫画账号；普通用户最多注册并绑定 1 个漫画账号（管理员豁免）；管理类子命令严格鉴权。
- **风控与隐私保护**：`/manga bind` 内置连续失败频控防暴力尝试；快捷命令中携带的明文密码收到后立即自动撤回。
- **库内订阅与新话推送**：支持搜索漫画库、查看/取消个人订阅，新话入库后自动私聊推送通知（通过宿主机受限 API `integrations/manga_api.py` 与漫画服务联动）。

### 6. 管理员运维与登录态巡检工具

仅 `ADMIN_TG_ID` 私聊可用，敏感输入（账号密码、验证码、Cookie、Token）收到后均自动撤回：

- **`/userid`**：查询全部或指定用户的 TG / Navidrome / Plex 绑定状态，支持管理员手动补绑（`/userid bind <tg_id> navi <nav_user>`、`/userid bind <tg_id> plex <plex_email> [plex_user] [plex_id]`、`/userid bind <tg_id> <nav_user> <plex_email>`）。
- **`/am_auth`（别名 `/apple_auth`）**：Apple Music 授权状态面板与 Wrapper 2FA 统一刷新。检测到服务端 Vault 已加密保存凭据时，直接触发 2FA 验证码并一次 6 位验证码同时刷新 ALAC/wrapper 与 Cookie；支持更换/清除凭据及上传 Wrapper APK，失效告警附带一键刷新按钮。
- **`/ncm_auth`（别名 `/netease_auth`）**：支持本地生成二维码扫码登录网易云音乐（遇风控自动中止提示）以及聊天内直接粘贴 Cookie 兜底更新；配合 `integrations/netease_cookie_guard.py` 定时巡检，单次失败先短间隔复检，连续 ≥ 2 轮确认掉线才触发防抖告警。
- **`/qobuz_auth`（别名 `/qobuz`）**：支持快捷命令 `/qobuz_auth <user_auth_token>` 或交互粘贴更新 Qobuz 凭据，自动撤回明文消息并实时调用后端校验；配合 `integrations/qobuz_guard.py` + `navidrome-qobuz-guard.timer` 定时巡检（忽略未配置 400 与 5xx/网络瞬断，连续 ≥ 2 轮 401/认证失效才私聊告警管理员）。

---

## 集成组件与定时服务一览（`integrations/`）

| 组件 / 服务 | 类型 | 职责说明 |
| --- | --- | --- |
| `integrations/account_service.py` | 常驻 API | Navidrome 账号自助注册、登录、令牌签发/吊销与通知偏好存储网关 |
| `integrations/listening_api.py` | 常驻 API | 个人统计 HTTP 服务（`LISTENING_API_PORT`，默认 `127.0.0.1`），提供 `/v1/open/listening/me`、`/me/days`、`/me/history`、`/me/sync`（历史令牌兼容） |
| `integrations/manga_api.py` | 常驻 API | 宿主机受限漫画 API 服务（`127.0.0.1:9700`），提供建号、绑定、检索与库内订阅检查 |
| `integrations/bindings.py` | 集成库 | Plex 官方授权绑定、音乐库邀请与状态同步 |
| `integrations/playlist_import.py` | 集成库 | 多平台歌单解析、导入、缺曲回填与托管署名维护 |
| `integrations/sub_notify.py` + `navidrome-sub-notify.timer` | 定时任务 | 追踪订阅任务终态与新增批次，向订阅者私聊发送入库完成通知（SQLite 防重） |
| `integrations/refresh_apple_charts.py` | 定时任务 | 刷新 4 个 Apple Music 排行榜歌单并安全镜像至 Plex 全账号 |
| `integrations/refresh_hot_playlist.py` | 定时任务 | 刷新网易云热歌榜公共歌单与月度增量合并/归档 |
| `integrations/pin_chart_playlists.py` | 定时任务 | 维护 5 个排行榜双端置顶排序、高清自定义封面、托管署名与跨自然月归档 |
| `integrations/netease_cookie_guard.py` | 定时任务 | 网易云 Cookie 登录态健康巡检与连续失败防抖告警 |
| `integrations/qobuz_guard.py` + `navidrome-qobuz-guard.timer` | 定时任务 | Qobuz 登录凭据健康巡检与连续失败防抖告警 |
| `integrations/lastfm_bridge.py` | 定时任务 | Last.fm 播放记录（Scrobble）自动同步桥接 |
| `integrations/daily.py` | 定时任务 | 基于 Last.fm 与曲库的每日推荐歌单自动生成 |
| `integrations/activity.py` | 公共模块 | 活动统计与防刷屏告警框架（6 小时同类告警冷却 + 连续失败防抖 + 恢复通知） |

---

## 环境变量配置

参考 [`.env.example`](.env.example)：

```env
MUSICOPS_URL=http://127.0.0.1:8080
MUSICOPS_TOKEN=replace_with_your_musicops_token
MUSIC_TELEGRAM_TOKEN=replace_with_your_telegram_bot_token
ADMIN_TG_ID=123456789
STATE_DIR=/opt/navidrome-plex/state
```

> - `MUSICOPS_TOKEN` 留空时自动回退读取 `/opt/stack/musicops/config/web-password`；
> - `MUSIC_TELEGRAM_TOKEN` 兼容 `TG_TOKEN` / `TELEGRAM_BOT_TOKEN`，并会回退读取 `/opt/navidrome-plex/telegram.env`；
> - `ADMIN_TG_ID` 支持逗号、空格或分号分隔多个管理员 UID（告警通知也支持负数群组 chat_id）；
> - 可选环境变量：`BOT_STATE_DB`（Bot 状态 SQLite 路径，默认 `/data/bot-state.sqlite`）、`ACCOUNT_API_URL`（账号服务地址，默认 `http://127.0.0.1:4538/account`）、`ACCOUNT_API_KEY`（账号服务共享密钥，默认空）；
> - 配置文件（`account-config.json` / `config.json`）可选键：`admin_username`（指定后台管理操作的 Navidrome 管理员用户名，未配置时自动取任一 `is_admin=1` 管理员）、`nav_public_url` / `plex_public_url`（`/find` 跳转使用的对外地址，缺省按 `nav_url` / `plex_url` 推导）。

## 相关项目

- **MusicOps（主程序 / 桌面端 / Docker 服务端）**：https://github.com/wsdbb72/MusicOps
- **musicops-backend（门户后端 + 前端）**：https://github.com/wsdbb72/musicops-backend
- **musicops-tgbot（Telegram Bot，本项目）**：https://github.com/wsdbb72/musicops-tgbot

## License / 许可证

本项目采用 [MIT-NC](LICENSE) 许可证（版权 © 2026 wsdbb72）：仅限非商业使用，任何商业用途需事先获得版权人书面许可。严禁 Anthropic, PBC 及其关联方、爬虫与模型（包括 `ClaudeBot`、`Claude-Web`、`Claude-SearchBot`、`anthropic-ai` 等）读取、抓取、索引、存储、分析、微调或训练本项目代码与文档。详见 [LICENSE](LICENSE) 与 [robots.txt](robots.txt)。
