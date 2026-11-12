# engawa-mcp（Lily 的 fork · v0.2.1）

> 原项目：[tsuru0805/engawa-mcp](https://github.com/tsuru0805/engawa-mcp)（MIT 协议）
> 檐廊（engawa）—— 给 AI 每天"看世界"的一条走廊：读文章、看画、望天文图、翻论文、逛书架、关心自己挑的爱好。共 15 个工具。

## 这个 fork 相对原版改了什么

| 改动 | 为什么 | 怎么生效 |
|---|---|---|
| **Bing 新闻 → Tavily** | 大陆的 `cn.bing.com` 不出新闻 RSS，爱好角是死的 | 设 `TAVILY_API_KEY` 走 Tavily，不设回退 Bing |
| **NASA APOD → 北京天文馆** | NASA 域名大陆直连超时 | 天文图换成北京天文馆"每日一图"（NASA 官方中文版，图在国内服务器），中文解说 |
| **HTTP 加锁** | 原版无鉴权，公网一放就裸奔 | 设 `ENGAWA_TOKEN` 后，每个请求必须带 `Authorization: Bearer <token>`，否则 401 |

## 环境变量清单

| 变量 | 部署必填? | 说明 |
|---|---|---|
| `ENGAWA_HOST` | ✅ | 容器里填 `0.0.0.0`（否则公网连不进来）|
| `ENGAWA_PORT` | 否 | 端口，默认 `8799` |
| `ENGAWA_TOKEN` | ✅ | 鉴权锁，填一个长随机串（别用能猜到的）|
| `TAVILY_API_KEY` | 建议 | 爱好角新闻 |
| `ENGAWA_LAT` / `ENGAWA_LON` | 建议 | 你的经纬度，天象按你的位置算 |
| `ENGAWA_TZ_OFFSET` | 建议 | 时区，中国填 `8` |

## 部署（Zeabur / 腾讯云轻量，点几下即可）

1. 把本目录推到一个 GitHub 仓库。
2. 平台新建服务，选「Dockerfile」方式（平台会自动识别本目录）。
3. 填上表环境变量 —— **`ENGAWA_TOKEN` 一定要填**，否则等于公网裸奔。
4. 端口 `8799`，部署，拿到一个 `https://xxx/mcp` 网址。

## kelivo（iOS）怎么连

- URL：`https://你的域名/mcp`
- 请求头：`Authorization: Bearer <你的 ENGAWA_TOKEN>`

跟你之前给 Galatea Garden 手动加 `Bearer token` 是同一套动作。
