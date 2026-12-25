# MusicDL Web

给 [musicdl](https://github.com/CharlesPikachu/musicdl) 套了个网页壳。搜歌、试听、下载、翻歌词，全在浏览器里点。

![界面](docs/desktop.png)

> **这是 vibe coding 的产物。**
> 界面和大部分代码是跟 AI 你一句我一句聊出来的，没按严格工程规范写，能用、够用就行。
> 你要拿去正经用，建议自己再读一遍代码。

## 能干什么

- 多平台搜歌，50 多个源随便勾，哪个源挂了会直接告诉你
- 在线试听，有音量条和静音，进度能拖
- 下载，字节进度、转速环、日志都有
- 歌词机翻（任何 OpenAI 兼容接口，默认 `deepseek-flash`）：任意非中文语种
  （英 / 日 / 韩 / 俄 / 法…）都译成中文，中英夹杂与纯中文原样保留；
  译文用「」排在原歌词下方
- 歌单批量下载：支持 QQ 音乐歌单、酷狗音乐歌单、网易云音乐歌单与 TXT 歌单。
  解析出每首歌的歌名、版本（Live / 伴奏 / Remix 等）与歌手，逐首搜索匹配，
  命中后挑音质最好的资源，并按与单曲相同的流程完成刮削、翻译、重命名
- QQ 音乐官方解析（可选）：填自己的 QQ 音乐会员 Cookie 后开启，走官方接口解析下载；
  没开或 Cookie 不可用时自动回退到普通解析
- 毛玻璃界面，手机上也正常

## 跑起来

**Docker：**

```bash
docker build -t musicdl-web:2.1-beta .

docker run -d --name musicdl-web -p 8000:8000 \
  -v "$PWD/downloads:/app/downloads" \
  -v "$PWD/.cache:/app/.cache" \
  musicdl-web:2.1-beta
```

国内构建慢，加两个参数换源：

```bash
docker build --build-arg DEBIAN_MIRROR=mirrors.tuna.tsinghua.edu.cn \
             --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
             -t musicdl-web:2.1-beta .
```

**不想用 Docker：** 装好 Python 3.12 和 ffmpeg，然后

```bash
pip install musicdl==2.14.1
MUSICDL_PORT=8000 MUSICDL_OUTPUT=./downloads python app/web/server.py
```

Windows 直接双击不了，用 `powershell -ExecutionPolicy Bypass -File scripts/run-local.ps1`。

打开 <http://localhost:8000>，输中文歌名就行。

## 设置

右下角齿轮，三页：

| | |
|---|---|
| 背景 | 图片直链、模糊、亮度、面板透明度 |
| Cookie | QQ 音乐官方解析（开关 + 会员 Cookie）、夸克网盘、TIDAL —— 填了才解锁对应来源 |
| AI 翻译 | API 地址、Key、模型、目标语言 |

都存 `/app/.cache`，挂卷就不会丢。

### QQ 音乐官方解析

在「设置 → Cookie → QQ 音乐 · 官方解析」里打开开关并粘贴你在 y.qq.com 登录后的 Cookie。
开启后，QQ 音乐来源的搜索与下载会使用这份会员 Cookie 走官方接口；未开启、未填写 Cookie
或官方接口没有可用结果 / 下载失败时，会自动回退到现有的第三方解析方式。
歌单批量下载时，QQ 音乐歌单也会优先尝试官方解析，失败再回退。

## 真无损校验 · ISRC 去重 · Soulseek 源

借鉴 [FLACidal](https://github.com/kushiemoon-dev/FLACidal) 的三项能力，已内置：

- **真无损校验**（`quality.py`）：下载完成后自动跑。`ffprobe` 读编码参数，
  再把音频解码成 PCM 做 FFT 频带分析；有损转无损会在截止频率处出现能量断崖
  （相邻 500Hz 频带能量落差 200 倍以上），真无损则是自然滚降。
  判定结果 `true_lossless` / `lossy_transcoded`（疑似转码）/ `lossy` / `unknown`，
  写入 `/app/.cache/quality-index.json`，下载日志会打印一行「真伪检测：…」。
  批量扫描：`POST /api/quality/scan`，汇总：`GET /api/quality/status`。
- **ISRC 去重**（`server.py` / `tagger.py`）：标签写入支持 ISRC
  （ID3 `TSRC` / Vorbis `ISRC` / MP4 freeform），曲库索引也会读出来。
  重复检测时两边 ISRC 一致即判重复（优先级最高），冲突点里显示 `ISRC`。
- **Soulseek P2P 源**（`soulseek_source.py`，依赖 `aioslsk`）：默认关闭。
  设 `SOULSEEK_ENABLED=1` + `SLSK_USER` / `SLSK_PASS` 后，`/api/sources`
  会多出 `Soulseek`。只收录无损容器（flac/wav/ape/aiff/alac/dsf），按
  有无空闲槽位、传输速度排序。**注意**：Soulseek 传输由对端回连你的
  `SLSK_LISTEN_PORT`（默认 60000/60001），Docker 跑需要把这两个端口映射
  出去并在路由器开端口转发或 `SLSK_UPNP=1`；否则能搜到但下载会超时。

```bash
# 开启 Soulseek 源
docker run -d --name musicdl-web -p 8000:8000 -p 60000:60000 -p 60001:60001 \
  -e SOULSEEK_ENABLED=1 -e SLSK_USER=xxx -e SLSK_PASS=xxx \
  -v $PWD/downloads:/app/downloads -v $PWD/.cache:/app/.cache \
  musicdl-web:2.1-beta
```

## 说明

- 搜索、解析、下载全是上游 [musicdl](https://github.com/CharlesPikachu/musicdl) 在干活，这边只是套壳。
- 上游是 **PolyForm Noncommercial 1.0.0**，所以这个项目也只能**非商业**使用。详见 [LICENSE](LICENSE)、[NOTICE](NOTICE)。
- 不存音乐文件，版权归各平台。

<details>
<summary>HTTP 接口</summary>

| 方法 | 路径 | 干什么 |
|---|---|---|
| GET | `/api/health` | 后端和 musicdl 是否就绪 |
| GET | `/api/sources` | 可用音乐源 |
| GET/POST | `/api/cookies` | 读 / 存凭证并重新探测 |
| GET/POST | `/api/ai` | 读 / 存 AI 配置；`/api/ai/test` 测试连接 |
| POST | `/api/search` · `/api/search/stream` | 搜索（后者 NDJSON 流式，带进度和日志） |
| GET | `/api/stream?id=` | 音频代理，转发 Range，给 `<audio>` 用 |
| GET | `/api/cover?id=` | 封面代理，只认本次搜索结果 |
| POST | `/api/download` · `/api/download/stream` | 下载 |
| GET | `/api/quality/status` | 无损校验索引汇总 |
| POST | `/api/quality/scan` | 批量校验下载目录（`force`/`limit`） |
| POST | `/api/playlist/parse` | 解析歌单（QQ / 酷狗 / 网易云链接或 ID，TXT 文本） |
| POST | `/api/playlist/download/stream` | 歌单逐首批量下载（NDJSON 流式，单首失败跳过） |

</details>

<details>
<summary>手机上的样子</summary>

<img src="docs/mobile.png" width="320" alt="手机界面">

</details>
