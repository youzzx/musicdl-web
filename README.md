# MusicDL Web

给 [musicdl](https://github.com/CharlesPikachu/musicdl) 套的网页壳：搜索、试听、下载、歌单解析与批量下载。

![界面](docs/desktop.png)

> 界面和代码主要由 AI 辅助生成，使用前建议读一遍代码。

## 当前架构

仓库里有两个入口：

- **Node.js / Express 网关（`server.js`）**：提供 WebUI 和统一 API。默认会在 `127.0.0.1:8701` 拉起仓库里的 Python 后端，搜索、试听、封面与歌单搜索走该后端，下载文件落本机 `MUSICDL_OUTPUT`。
- **独立 Python 后端（`backend/server.py`）**：自带同一套静态页面与完整接口，直接依赖 `musicdl`，提供 50+ 音乐来源、质量检测、Soulseek 配置与 AI 歌词翻译。

Node 启动时如果找不到 Python 后端，会回退到内置的 6 个 Node 来源（iTunes、Deezer、Audius、网易云音乐、QQ 音乐、酷狗音乐）；也可以用 `MUSICDL_REMOTE` 指向另一台同接口的 MusicDL 服务。

## 功能

- 多平台搜索、在线试听、音量控制、进度拖动
- 默认来源为 QQ 音乐、酷狗音乐、网易云音乐；来源选择会自动保存在浏览器，下次打开继续使用上次的选择
- 下载支持 NDJSON 进度与日志；Node 模式下载落本机，独立 Python 模式落 `MUSICDL_OUTPUT`；搜索结果与歌单自动选源优先 FLAC
- 歌单解析与批量下载：QQ 音乐、网易云音乐、酷狗音乐歌单，以及 TXT 歌单；支持**单曲复选框勾选、全选、反选**选择性下载
- **歌单实时监控与自动追新**（`backend/playlist_watcher.py`）：支持订阅 QQ 音乐 / 网易云音乐 / 酷狗音乐公开歌单，默认「仅追新」（记录当前存量基线，后台定时轮询发现新歌自动按最高音质下载），也支持勾选「含存量」补齐整张歌单
- **多维版本感知查重**（`backend/dedup.py`）：综合 ISRC、基础标题、版本修饰词（自动区分原版、`Live`/不同场次演唱会、`Remix`、伴奏、`Acoustic`、`Taylor's Version`、语种版、变速版）、歌手集合、时长剪辑差异与音质等级；不同版本或翻唱自动放行，库内仅有 MP3 / 假无损而新源为真无损或 Hi-Res 时识别为「音质升级」并默认勾选继续
- **严格设置预校验**：外观背景图直链实测加载成功才保存；各平台 VIP Cookie 校验关键鉴权字段并试初始化通过才保存；AI 翻译在保存前强制跑一次实连翻译测试，测试不通过不保存
- QQ 音乐 / 网易云音乐 / 酷狗音乐官方解析（可选）：各自配置会员/登录 Cookie 并打开开关后走官方接口，失败或空结果自动回退普通解析；默认来源选择会记住上次勾选
- 独立 Python 版额外提供：音频真无损/转码检测、Soulseek 来源（需安装 `aioslsk` 并开启）、AI 歌词翻译

- 歌单批量下载采用两阶段并发流水线：默认 **4 首并行搜索 + 3 首并行下载**，另允许最多 6 首等待下载；搜索完成并匹配成功后会立即进入下载队列，不等整张歌单搜索结束。Node 与独立 Python 后端使用同名配置项与相同默认值。

**当前限制**：并发下载默认采用保守值（4/3/6），可由环境变量调整并做范围钳制；并发数过高可能触发来源限流。AI 翻译默认关闭，Soulseek 默认关闭，未配置夸克 Cookie 时相关来源不可用。

## 安装与运行

### 方式一：Node 网关（默认自动拉起 Python 后端）

需要 Node.js 20+、Python 3.12、`ffmpeg`，以及 Python 依赖 `musicdl==2.14.2`。

```bash
npm install --omit=dev
npm start
```

默认监听 `http://127.0.0.1:3000`。修改端口或绑定地址：

```bash
MUSICDL_HOST=127.0.0.1 MUSICDL_PORT=3000 npm start
```

Node 查找 Python 的顺序：`MUSICDL_PYTHON` → `.tools/python/python.exe` → dsh 运行时 Python → PATH 里的 `python`；`MUSICDL_BACKEND_PORT` 可改后端端口（默认 8701）。本机存在仓库上级的 `.pylibs` 时会自动作为 `PYTHONPATH`。

配置项见 [.env.example](.env.example)。服务不会自动读取 `.env`，请在终端或容器环境中设置。

### 方式二：独立运行 Python 后端

需要 Python 3.12、`ffmpeg`，以及：

```bash
pip install -r backend/requirements.txt
cd backend
MUSICDL_HOST=127.0.0.1 MUSICDL_PORT=8000 MUSICDL_OUTPUT=../downloads MUSICDL_CACHE=../.cache python server.py
```

打开 `http://127.0.0.1:8000`。也可以用 `-m` 或绝对路径运行 `server.py`，工作目录需能导入同目录模块。

### Windows 本地启动脚本

脚本启动的是 Node 网关：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run-local.ps1
```

可用参数：`-Port`、`-HostAddress`、`-Remote`、`-OutputDir`。

### 测试与自检

```bash
npm run lint
npm test
npm run test:python
```

测试覆盖端点校验、上游 URL 安全校验、来源注册、重复检测辅助函数，以及歌单流水线的并发上限、搜索/下载重叠、有界下载队列、换源单终态、断连停止派发与临时目录清理、搜索/下载超时隔离、`finished` 计数守恒、同名文件不覆盖、两套前端状态映射一致与乱序索引更新。`npm run test:python` 需使用安装了 `backend/requirements.txt` 依赖的 Python 环境（本机可通过 `PYTHONPATH` 指向 `.pylibs`）。

## Docker

### Node 网关镜像

```bash
docker build --platform linux/amd64 -t musicdl-web:2.5-node .
docker run -d --name musicdl-web -p 127.0.0.1:8000:8000 \
  -e MUSICDL_REMOTE=http://your-musicdl-host:3000 \
  -v "$PWD/downloads:/app/downloads" \
  -v "$PWD/.cache:/app/.cache" \
  musicdl-web:2.5-node
```

或 `docker compose up -d`。

**注意**：该镜像只包含 Node 代码，不包含 `backend/`、Python 或 `musicdl`。不设置 `MUSICDL_REMOTE` 时会回退到内置 6 来源模式，无法使用 Python 版的 50+ 来源、歌单实时监控、质量检测与 AI 翻译。

### 独立 Python 镜像（x86_64 / `linux/amd64`）

```bash
cd backend
docker build --platform linux/amd64 -t musicdl-web:2.5 .
docker run -d --name musicdl-web -p 127.0.0.1:3000:3000 \
  -v "$PWD/../downloads:/app/downloads" \
  -v "$PWD/.cache:/app/.cache" \
  musicdl-web:2.5
```

镜像内服务监听 `0.0.0.0:3000`（容器内已设置 `MUSICDL_PORT=3000`），包含 `ffmpeg` 和 `musicdl==2.14.2`。

部署到局域网或公网前请自行增加鉴权或反向代理：本服务没有用户登录，凭证和 AI 配置接口可读写本机缓存中的敏感数据。

## 配置项

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MUSICDL_HOST` | `127.0.0.1` | 监听地址 |
| `MUSICDL_PORT` | Node 3000 / Python 8000 | 监听端口；Node 版也兼容 `PORT` |
| `MUSICDL_OUTPUT` | `./downloads` | 下载与曲库目录 |
| `MUSICDL_CACHE` | `./.cache` | 凭证、AI 配置、质量索引等缓存目录 |
| `MUSICDL_SEARCH_TIMEOUT` | `180` | 单次搜索超时（秒） |
| `MUSICDL_NETEASE_SEARCH_TIMEOUT` | `300` | 网易云单源搜索等待上限（秒），其它源仍用各自超时 |
| `MUSICDL_PLAYLIST_TRACK_TIMEOUT` | `180` | 歌单单曲搜索超时（秒） |
| `MUSICDL_PLAYLIST_SEARCH_WORKERS` | `4` | 同时搜索的歌曲数（允许 1–16） |
| `MUSICDL_PLAYLIST_DOWNLOAD_WORKERS` | `3` | 同时下载的歌曲数（允许 1–16） |
| `MUSICDL_PLAYLIST_DOWNLOAD_QUEUE` | `6` | 匹配成功后等待下载的歌曲上限（允许 0–64）；搜索中 + 下载中 + 等待下载不超过下载并发 + 队列，默认 9 |
| `MUSICDL_AI_ALLOW_PRIVATE` | `0` | 设为 `1` 才允许 AI 接口访问回环/私网地址 |
| `MUSICDL_REMOTE` | 空 | Node 模式使用的远端 MusicDL API 地址 |
| `MUSICDL_PYTHON` | 自动查找 | Node 拉起本地 Python 后端时使用的解释器 |
| `MUSICDL_BACKEND_PORT` | `8701` | Node 启动的本地 Python 后端端口 |
| `SOULSEEK_ENABLED` | `0` | Python 版设为 `1` 才尝试 Soulseek（还需安装 `aioslsk`） |

凭证保存在 `MUSICDL_CACHE/credentials.json`，AI 配置保存在同目录的 `ai-config.json`。接口读取时返回掩码或“已设置”状态；Node 版清空全部凭证需要显式提交 `clear: true`。

## HTTP 接口

Node 网关和独立 Python 后端共用下列主要接口；质量检测接口目前只有 Python 后端提供。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/health` | 服务状态与可用来源数 |
| GET | `/api/sources` | 可用音乐来源与缺失项 |
| GET/POST | `/api/cookies` | 读取掩码凭证 / 保存凭证 |
| GET/POST | `/api/ai` | 读取掩码 AI 配置 / 保存配置 |
| POST | `/api/ai/test` | 测试 AI 接口连接 |
| POST | `/api/search` · `/api/search/stream` | 搜索；后者为 NDJSON 流 |
| GET | `/api/stream?id=` | 音频代理，转发 Range |
| GET | `/api/cover?id=` | 封面代理，限制 4 MB |
| POST | `/api/download` · `/api/download/stream` | 下载音频 |
| POST | `/api/check-duplicates` | 检查重复文件 |
| POST | `/api/playlist/parse` | 解析歌单 |
| POST | `/api/playlist/download/stream` | 歌单并发流水线批量下载（支持 `indices` 勾选子集），NDJSON 流（事件含 `track_start`/`track_selected`/`track_queued`/`track_downloading`/`track_processing`/`track_retry`/`track_done`/`track_error`/`track_skipped`/`finished`） |
| GET/POST | `/api/playlists` | 查看歌单实时监控状态 / 添加监控订阅（含 `/config` `/check` `/toggle` `/remove` `/clear-events`） |
| GET | `/api/quality/status` | Python 版：质量检测索引汇总 |
| POST | `/api/quality/scan` | Python 版：扫描下载目录进行质量检测 |

## 目录结构

| 路径 | 职责 |
|---|---|
| `server.js` | Node 网关：API、静态页、下载、歌单流程、远端/本地后端切换 |
| `lib/backend.js` | Node 拉起本地 Python 后端并等待健康检查就绪 |
| `lib/remote.js` | 远端 MusicDL API 的 JSON、NDJSON 与二进制代理 |
| `lib/sources.js` | Node 内置来源与搜索适配 |
| `lib/playlist.js`、`lib/translator.js` | 歌单匹配、AI 配置校验与翻译辅助 |
| `lib/playlist-pipeline.js` | Node 侧歌单两阶段并发调度器（搜索池 / 下载池 / 有界队列 / 单终态事件） |
| `lib/output-path.js` | 同步选择不重名的最终输出路径 |
| `public/static/playlist-state.js` | 前端歌单状态机（与 Python 静态目录副本一致） |
| `public/static/` | Node 版 WebUI 静态资源 |
| `backend/server.py` | 独立 Python 后端主程序 |
| `backend/dedup.py` | 多维版本感知曲库查重与音质升级判定引擎 |
| `backend/playlist.py` | Python 歌单解析与逐曲匹配打分 |
| `backend/playlist_watcher.py` | 歌单实时监控与自动追新下载守护模块 |
| `backend/quality.py` | 音频质量检测与索引 |
| `backend/scraper.py`、`backend/tagger.py`、`backend/translator.py` | 下载后刮削、标签读写、AI 歌词翻译 |
| `backend/static/` | 独立 Python 版 WebUI 静态资源 |
| `backend/Dockerfile` | 独立 Python 镜像构建文件 |
| `test/` | Node 与 Python 自动化测试（含歌单并发调度测试） |

## 说明

- 上游 [musicdl](https://github.com/CharlesPikachu/musicdl) 使用 **PolyForm Noncommercial 1.0.0**，本项目按仓库 [LICENSE](LICENSE)、[NOTICE](NOTICE) 的非商业条款使用。
- 项目不存储、不传播音乐文件；搜索与下载依赖第三方音乐平台接口，部分来源可能变慢或失效。
- 下载后的后处理会写入标签、封面和歌词，并非只保留原始音频。
- Node 模式优先使用内置 Python 后端执行搜索/解析；下载器、歌单下载流程与部分配置仍由 Node 实现。两种模式的来源数量与功能因此不同，以 `/api/health`、`/api/sources` 实际返回为准。
- 版本 `2.4.0` 的歌单并发优化点在本地标签 `pre-playlist-concurrency`（基线提交 `b7387a5`）之后；回滚到优化前可执行 `git switch --detach pre-playlist-concurrency`。
- Python 并发说明：`MusicClient` 的 session/audio_link_tester 会按请求重建，不能共享缓存实例，因此 `get_client` 改为每次创建独立客户端；歌单任务使用 `.temp/playlist/<run>/task_<index>` 独立目录，`_flatten_output`/`_tidy_output` 只处理当前任务目录，最终文件名在锁内选名后移动，避免覆盖。超时由请求级超时与协作取消共同处理，`Future.cancel()` 只取消未开始任务；客户端断开后停止派发新任务并等待正在运行任务（最多 5 秒）清理临时目录。
- Node 与 Python 的单曲搜索到超时都会带着已返回的候选继续匹配；主调度在单曲超时后先记失败，但保留工作槽位直到实际 worker 退出，避免真实并发超过配置上限。Node 下载后的 `track_processing` 目前只是事件状态，不存在 Python 版那样的刮削/标签后处理。

<details>
<summary>手机上的样子</summary>

<img src="docs/mobile.png" width="320" alt="手机界面">

</details>
