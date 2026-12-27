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
- 下载支持 NDJSON 进度与日志；Node 模式下载落本机，独立 Python 模式落 `MUSICDL_OUTPUT`
- 歌单解析与批量下载：QQ 音乐、网易云音乐、酷狗音乐歌单，以及 TXT 歌单
- 重复文件提示：Node 版按文件名和标题段判断，默认跳过重复项；Python 版另外支持按 ISRC 查重
- QQ 音乐官方解析（可选）：配置会员 Cookie 后走官方接口，失败自动回退普通解析
- 独立 Python 版额外提供：音频真无损/转码检测、Soulseek 来源（需安装 `aioslsk` 并开启）、AI 歌词翻译

**当前限制**：歌单批量下载按歌曲串行执行，每一首内部并行搜索多个来源；尚未实现多首歌同时搜索/下载。AI 翻译默认关闭，Soulseek 默认关闭，未配置夸克 Cookie 时相关来源不可用。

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
```

当前测试覆盖端点校验、上游 URL 安全校验、来源注册与重复检测辅助函数。

## Docker

### Node 网关镜像

```bash
docker build -t musicdl-web:2.1.0-beta.1 .
docker run -d --name musicdl-web -p 127.0.0.1:8000:8000 \
  -e MUSICDL_REMOTE=http://your-musicdl-host:3000 \
  -v "$PWD/downloads:/app/downloads" \
  -v "$PWD/.cache:/app/.cache" \
  musicdl-web:2.1.0-beta.1
```

或 `docker compose up -d`。

**注意**：该镜像只包含 Node 代码，不包含 `backend/`、Python 或 `musicdl`。不设置 `MUSICDL_REMOTE` 时会回退到内置 6 来源模式，无法使用 Python 版的 50+ 来源、质量检测与 AI 翻译。

### 独立 Python 镜像

```bash
cd backend
docker build -t musicdl-web:2.1 .
docker run -d --name musicdl-web -p 127.0.0.1:3000:3000 \
  -v "$PWD/../downloads:/app/downloads" \
  -v "$PWD/.cache:/app/.cache" \
  musicdl-web:2.1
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
| `MUSICDL_SEARCH_TIMEOUT` | `120` | 单次搜索超时（秒） |
| `MUSICDL_PLAYLIST_TRACK_TIMEOUT` | `180` | 歌单单曲搜索超时（秒） |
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
| POST | `/api/playlist/download/stream` | 歌单串行批量下载，NDJSON 流 |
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
| `public/static/` | Node 版 WebUI 静态资源 |
| `backend/server.py` | 独立 Python 后端主程序 |
| `backend/playlist.py` | Python 歌单解析与逐曲匹配打分 |
| `backend/quality.py` | 音频质量检测与索引 |
| `backend/scraper.py`、`backend/tagger.py`、`backend/translator.py` | 下载后刮削、标签读写、AI 歌词翻译 |
| `backend/static/` | 独立 Python 版 WebUI 静态资源 |
| `backend/Dockerfile` | 独立 Python 镜像构建文件 |
| `test/` | Node 安全与辅助函数测试 |

## 说明

- 上游 [musicdl](https://github.com/CharlesPikachu/musicdl) 使用 **PolyForm Noncommercial 1.0.0**，本项目按仓库 [LICENSE](LICENSE)、[NOTICE](NOTICE) 的非商业条款使用。
- 项目不存储、不传播音乐文件；搜索与下载依赖第三方音乐平台接口，部分来源可能变慢或失效。
- 下载后的后处理会写入标签、封面和歌词，并非只保留原始音频。
- Node 模式优先使用内置 Python 后端执行搜索/解析；下载器、歌单下载流程与部分配置仍由 Node 实现。两种模式的来源数量与功能因此不同，以 `/api/health`、`/api/sources` 实际返回为准。

<details>
<summary>手机上的样子</summary>

<img src="docs/mobile.png" width="320" alt="手机界面">

</details>
