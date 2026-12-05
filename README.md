# musicops-tgbot

[MusicOps](https://github.com/wsdbb72/MusicOps) 的官方配套 Telegram Bot 交互与多平台入库桥接组件。

通过 Telegram 聊天窗口即可完成全平台音乐链接（歌单 / 专辑 / 单曲）解析、MusicBrainz 歌手正规专辑/EP 订阅、三源专辑模糊搜索确认，以及按 Telegram UID 权限隔离的订阅管理。

> **核心引擎项目**：本项目需配合 [wsdbb72/MusicOps](https://github.com/wsdbb72/MusicOps) 后端运行，所有入库任务均由 MusicOps 统一执行无损下载、最佳音质去重（`DSD > 24bit Hi-Res > 16bit CD > 有损`）与全量元数据/封面/带时间轴 LRC 歌词刮削。

## 核心特性

- **嵌套式 `/sub` 菜单 & 权限隔离**：主菜单保持清爽 3 排入口，点击「管理订阅」后才展开列表；管理员（`ADMIN_TG_ID`）可查看和管理全部订阅，普通用户仅查看和管理本人的订阅。
- **全平台歌单 / 专辑 / 单曲链接直达**：支持网易云音乐、QQ 音乐、汽水音乐（含短链）、酷我、酷狗、Apple Music、YouTube Music、Spotify、Qobuz、Deezer。
- **歌手权威目录订阅（MusicBrainz）**：按歌手名搜索并展示候选，拉取正规专辑与 EP 目录（自动过滤杂烩合辑/混音），支持单次入库或周期订阅。
- **三源专辑搜索确认**：融合 iTunes + Deezer + MusicBrainz，原生支持「歌手 专辑」自然空格输入与发行年份补全。

## 环境变量配置

参考 `.env.example`：

```env
MUSICOPS_URL=http://127.0.0.1:8787
MUSICOPS_TOKEN=your_musicops_api_token
ADMIN_TG_ID=123456789
STATE_DIR=/var/lib/musicops-tgbot
```

## 相关项目

- **MusicOps（主程序 / 桌面端 / Docker 服务端）**：https://github.com/wsdbb72/MusicOps
