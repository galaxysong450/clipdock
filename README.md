# ClipDock — 在线视频、音频与字幕下载工具站

面向公网部署的极简在线媒体下载工具，基于 Python 3 标准库 + `yt-dlp` + `ffmpeg`，支持 Docker 一键部署到 Railway、Zeabur、Fly.io 或任意 VPS。

## 核心特性

- **多平台与脏文案解析**：支持 Bilibili、YouTube、X / Twitter、TikTok、抖音、小红书、Instagram 等 1000+ 站点，直接粘贴 App 分享文案自动提取链接。
- **四种下载模式**：高清视频（MP4，支持最佳/4K/1080p/720p/480p）、提取音频（MP3）、下载字幕（SRT）、批量下载。
- **解析预览与封面保存**：下载前可预览封面、标题、UP 主与可选清晰度，一键保存高清封面图。
- **公网安全与隐私隔离**：
  - 浏览器直连流式下载（`/api/files/<id>`），临时文件默认 **30 分钟后自动清理**。
  - 按匿名 `X-Client-ID` 隔离任务队列，历史记录仅存在用户自己的浏览器 `localStorage`。
  - 内置 **SSRF 防护**（拦截内网/本机地址）、**IP 频率限制**、单文件体积上限与安全响应头。

---

## 快速部署（通用 Docker）

### 方式一：一键部署到云平台（最省事）
把本目录推送到 GitHub 仓库后，直接在以下任一平台导入仓库即可（平台会自动识别 `Dockerfile` 并自动配置 HTTPS 域名）：
- **Zeabur**：新建项目 → Deploy New Service → 选择 GitHub 仓库。
- **Railway**：New Project → Deploy from GitHub repo。
- **Fly.io**：在目录内执行 `fly launch` → `fly deploy`。

> 平台会自动注入 `PORT` 环境变量，`server.py` 已原生适配，无需修改端口配置。

### 方式二：自有 VPS（Docker Compose）
```bash
cp .env.example .env
docker compose up -d --build
```
然后用 Caddy 或 Nginx 反向代理到 `127.0.0.1:8765` 并开启 HTTPS 即可。

### 方式三：本地调试运行
```bash
./start.sh
```
打开 `http://127.0.0.1:8765`。

---

## 运维建议

1. **定期更新 `yt-dlp`**：视频平台反爬策略变化频繁，建议每周重新构建一次镜像（或执行 `docker compose build --no-cache && docker compose up -d`）以保持最新 `yt-dlp`。
2. **可选配置 Cookie / 代理**：如需提升 B站 1080P+ 或 YouTube 机房 IP 成功率，可在 `.env` 中配置 `CLIPDOCK_COOKIES_FILE` 或 `CLIPDOCK_PROXY`。
3. **健康检查**：内置 `GET /api/health` 接口，返回 `{"ok": true, "service": "clipdock"}`。
