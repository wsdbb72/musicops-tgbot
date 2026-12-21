# musicops-tgbot

[MusicOps](https://github.com/wsdbb72/MusicOps) 的官方配套 Telegram Bot 与全栈音乐服务集成组件（涵盖 **MusicOps + Navidrome + Plex + Last.fm + 每日推荐**）。

通过 Telegram 聊天窗口即可完成全平台音乐入库与订阅管理、Navidrome/Plex 双端账号绑定、Last.fm 播放记录同步、每日推荐歌单生成以及防刷屏的运维告警。

> **核心引擎项目**：本项目需配合 [wsdbb72/MusicOps](https://github.com/wsdbb72/MusicOps) 后端运行，所有入库任务均由 MusicOps 统一执行无损下载、最佳音质去重（`DSD > 24bit Hi-Res > 16bit CD > 有损`）与全量元数据/封面/带时间轴 LRC 歌词刮削。

## 核心特性

### 1. 音乐入库与订阅（`/sub`）
- **Qobuz 直下（`/download 歌手 歌名`）**：直接从 Qobuz 拉取无损 / Hi-Res FLAC 并发送到当前 Telegram 对话，不入库；`/download` 不带参数时进入交互检索，多条候选点选后发送到当前对话。
- **嵌套式 `/sub` 菜单 & 权限隔离**：主菜单保持清爽 3 排入口，点击「管理订阅」后才展开列表；管理员（`ADMIN_TG_ID`）可查看、刷新和管理全部订阅，普通用户仅操作自己的订阅。
- **⚡ 一键刷新全部订阅**：在「管理订阅」中一键后台异步触发全部订阅检查，新发现的专辑/曲目自动入队去重与刮削。
- **全平台歌单 / 专辑 / 单曲链接直达**：支持网易云音乐、QQ 音乐、汽水音乐（含短链）、酷我、酷狗、Apple Music、YouTube Music、Spotify、Qobuz、Deezer。
- **歌手权威目录订阅（MusicBrainz）**：按歌手名搜索并展示候选，拉取正规专辑与 EP 目录（自动过滤杂烩合辑/混音），支持单次入库或周期订阅。
- **三源专辑搜索 & 跨地区智能去重**：融合 iTunes + Deezer + MusicBrainz，自动补齐发行年份；合并跨地区与罗马音别名的同曲目数重复版本，同时保留普通版/豪华版等实质曲目数差异供选择。
- **🎵 单曲多版本搜索**：搜出同一首歌在不同专辑/版本中的候选，支持连续点选 **「仅入库此单曲」** 或 **「入库所属全专辑」**。
- **🏆 Apple Music 排行榜订阅**：`/sub chart 美区` / `/sub chart 日区 [数量]`（或 `/sub once chart 美区`），也可在 `/sub` 菜单一键订阅美/日区热门专辑榜。
- **📂 歌单后台按原顺序回填**：缺失曲目后台补齐后会自动按原顺序加入歌单。
- **🔐 管理员 Apple Music 授权管理（`/am_auth`，别名 `/apple_auth`）**：仅管理员私聊可用，查看 Cookie / Wrapper / ALAC 状态，按按钮完成 Apple ID 短信登录、Cookie 文本或文件刷新；失效告警自动附带刷新按钮，敏感消息收到后立即撤回。

> 版本号与发版规则见 [VERSIONING.md](VERSIONING.md)（小版本逢 100 进位，如 `1.0.99 -> 1.1.0`）。

### 2. Navidrome / Plex / Last.fm 全栈集成（`integrations/`）
- `integrations/account_service.py`：Navidrome 账号自助注册、登录与统一网关服务。
- `integrations/bindings.py`：Plex 官方授权绑定、音乐库邀请与状态同步。
- `integrations/lastfm_bridge.py`：Last.fm 播放记录（Scrobble）自动同步桥接。
- `integrations/daily.py`：基于 Last.fm 与曲库的每日推荐歌单自动生成。
- `integrations/activity.py`：活动统计与告警防抖（6 小时同类告警冷却 + 单用户 `TimeoutError` 连续 3 次防抖）。

## 环境变量配置

参考 `.env.example`：

```env
MUSICOPS_URL=http://127.0.0.1:8080
MUSICOPS_TOKEN=your_musicops_api_token
MUSIC_TELEGRAM_TOKEN=your_telegram_bot_token
ADMIN_TG_ID=123456789
STATE_DIR=/opt/navidrome-plex/state
```

> `MUSICOPS_TOKEN` 留空时自动回退读取 `/opt/stack/musicops/config/web-password`；`ADMIN_TG_ID` 支持逗号、空格或分号分隔多个管理员 UID（告警恢复投递也支持负数群组 chat_id）。
>
> 配置文件（如 config.json）可选键：`admin_username`（指定用于后台管理操作的 Navidrome 管理员用户名，未配置时自动取任一 `is_admin=1` 管理员）、`nav_public_url` / `plex_public_url`（`/find` 跳转链接使用的对外地址，缺省按 `nav_url` / `plex_url` 推导）。

## 相关项目

- **MusicOps（主程序 / 桌面端 / Docker 服务端）**：https://github.com/wsdbb72/MusicOps
