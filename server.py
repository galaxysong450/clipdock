#!/usr/bin/env python3
"""
ClipDock — Public Web Video Downloader Server
Production-ready Python 3 standard-library HTTP server powered by yt-dlp + ffmpeg.

Features for public deployment:
- Browser-direct file streaming (/api/files/<task_id>) with RFC 5987 UTF-8 filenames
- Background janitor auto-deleting expired temp files (TTL configurable)
- Per-client task isolation via anonymous X-Client-ID header
- SSRF protection (blocks loopback/private/link-local/reserved IPs & non-http schemes)
- Per-IP rate limiting, per-client concurrency caps, and max filesize limits
- Health check endpoint (/api/health) for Docker / Railway / Zeabur / Fly.io
"""

import ipaddress
import json
import mimetypes
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import deque
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TMP_DOWNLOAD_DIR = Path(os.environ.get("CLIPDOCK_TMP_DIR", str(BASE_DIR / "tmp_downloads")))
TMP_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Configurable operational limits (via environment variables)
PORT = int(os.environ.get("PORT", os.environ.get("CLIPDOCK_PORT", "8765")))
HOST = os.environ.get("CLIPDOCK_HOST", "0.0.0.0")
MAX_WORKERS = int(os.environ.get("CLIPDOCK_WORKERS", "3"))
FILE_TTL_MINUTES = int(os.environ.get("CLIPDOCK_FILE_TTL_MINUTES", "30"))
MAX_FILESIZE = os.environ.get("CLIPDOCK_MAX_FILESIZE", "500M")
MAX_ACTIVE_PER_CLIENT = int(os.environ.get("CLIPDOCK_MAX_ACTIVE_PER_CLIENT", "3"))
MAX_BATCH_URLS = int(os.environ.get("CLIPDOCK_MAX_BATCH_URLS", "10"))
RATE_LIMIT_PER_MIN = int(os.environ.get("CLIPDOCK_RATE_LIMIT_PER_MIN", "20"))
COOKIES_FILE = os.environ.get("CLIPDOCK_COOKIES_FILE", "").strip()
PROXY_URL = os.environ.get("CLIPDOCK_PROXY", "").strip()
TRUST_PROXY = os.environ.get("CLIPDOCK_TRUST_PROXY", "1") == "1"

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_DOUYIN_TTWID_CACHE: Dict[str, Any] = {"value": "", "expires": 0.0}
_DOUYIN_TTWID_LOCK = threading.Lock()


def get_douyin_ttwid() -> str:
    """Fetch and cache an anonymous (non-logged-in) ttwid cookie from Douyin."""
    now = time.time()
    with _DOUYIN_TTWID_LOCK:
        if _DOUYIN_TTWID_CACHE["value"] and now < _DOUYIN_TTWID_CACHE["expires"]:
            return _DOUYIN_TTWID_CACHE["value"]

    import http.cookiejar

    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    payload = json.dumps(
        {
            "region": "cn",
            "aid": 6383,
            "needFid": False,
            "service": "www.douyin.com",
            "migrate_info": {"ticket": "", "source": "node"},
            "cbUrlProtocol": "https",
            "union": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://ttwid.bytedance.com/ttwid/union/register/",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": DESKTOP_UA},
    )
    opener.open(req, timeout=12)
    ttwid = next((c.value for c in cj if c.name == "ttwid"), "")
    if ttwid:
        with _DOUYIN_TTWID_LOCK:
            _DOUYIN_TTWID_CACHE["value"] = ttwid
            _DOUYIN_TTWID_CACHE["expires"] = now + 1200  # 20 minutes
    return ttwid


def is_douyin_url(url: str) -> bool:
    lower = url.lower()
    return "douyin.com" in lower or "iesdouyin.com" in lower


def is_twitter_url(url: str) -> bool:
    lower = url.lower()
    return "twitter.com/" in lower or "x.com/" in lower


def extract_douyin_aweme_id(url: str) -> Optional[str]:
    """Resolve short v.douyin.com links and extract the 18-19 digit aweme_id."""
    patterns = [
        r"/(?:video|note|slides)/(\d{15,22})",
        r"[?&]modal_id=(\d{15,22})",
        r"/share/(?:video|note)/(\d{15,22})",
    ]
    for p in patterns:
        m = re.search(p, url)
        if m:
            return m.group(1)

    # Follow short link redirect (e.g., https://v.douyin.com/xxxx/)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": MOBILE_UA})
        with urllib.request.urlopen(req, timeout=12) as resp:
            final_url = resp.geturl()
        for p in patterns:
            m = re.search(p, final_url)
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def resolve_douyin_video(url: str) -> Optional[Dict[str, Any]]:
    """Parse Douyin video metadata & watermark-free MP4 URL without login."""
    aweme_id = extract_douyin_aweme_id(url)
    if not aweme_id:
        return None

    ttwid = get_douyin_ttwid()
    if not ttwid:
        return None

    share_url = f"https://www.iesdouyin.com/share/video/{aweme_id}/"
    req = urllib.request.Request(
        share_url,
        headers={
            "User-Agent": MOBILE_UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Cookie": f"ttwid={ttwid}",
        },
    )
    html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace")
    m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})</script>", html)
    if not m:
        return None

    data = json.loads(m.group(1))
    item = None
    for _, v in (data.get("loaderData") or {}).items():
        if isinstance(v, dict) and "videoInfoRes" in v:
            items = (v["videoInfoRes"] or {}).get("item_list") or []
            if items:
                item = items[0]
                break

    if not item:
        return None

    video = item.get("video") or {}
    play_urls = (video.get("play_addr") or {}).get("url_list") or []
    direct_url = play_urls[0].replace("playwm", "play") if play_urls else ""
    if not direct_url:
        return None

    cover_urls = (video.get("cover") or {}).get("url_list") or (video.get("origin_cover") or {}).get("url_list") or []
    duration_ms = video.get("duration") or item.get("duration") or 0
    duration_str = ""
    if isinstance(duration_ms, (int, float)) and duration_ms > 0:
        total_sec = int(duration_ms / 1000) if duration_ms > 1000 else int(duration_ms)
        mins, secs = divmod(total_sec, 60)
        duration_str = f"{mins}:{secs:02d}"

    title = (item.get("desc") or "").strip() or f"douyin_{aweme_id}"
    uploader = ((item.get("author") or {}).get("nickname") or "").strip()

    return {
        "url": url,
        "aweme_id": aweme_id,
        "title": title,
        "uploader": uploader,
        "platform": "抖音",
        "duration": duration_str,
        "thumbnail": cover_urls[0] if cover_urls else "",
        "direct_video_url": direct_url,
        "available_qualities": ["1080p", "720p"],
        "max_height": 1080,
    }


def resolve_twitter_fallback(url: str) -> Optional[Dict[str, Any]]:
    """Fallback X/Twitter parser via api.fxtwitter.com (also checks quoted tweets)."""
    m = re.search(r"/status/(\d+)", url)
    if not m:
        return None
    tweet_id = m.group(1)
    api_url = f"https://api.fxtwitter.com/status/{tweet_id}"
    req = urllib.request.Request(api_url, headers={"User-Agent": "ClipDock/1.0"})
    try:
        data = json.loads(urllib.request.urlopen(req, timeout=12).read().decode("utf-8", "replace"))
    except Exception:
        return None

    tweet = data.get("tweet") or {}
    videos = ((tweet.get("media") or {}).get("videos") or [])
    if not videos and isinstance(tweet.get("quote"), dict):
        videos = ((tweet["quote"].get("media") or {}).get("videos") or [])
    if not videos:
        return None

    best = videos[0]
    direct_url = best.get("url") or ""
    if not direct_url:
        return None

    dur = best.get("duration") or 0
    duration_str = ""
    if isinstance(dur, (int, float)) and dur > 0:
        mins, secs = divmod(int(dur), 60)
        duration_str = f"{mins}:{secs:02d}"

    author = (tweet.get("author") or {}).get("name") or (tweet.get("author") or {}).get("screen_name") or ""
    text = (tweet.get("text") or "").strip().splitlines()[0] if tweet.get("text") else f"tweet_{tweet_id}"

    return {
        "url": url,
        "title": text[:100],
        "uploader": author,
        "platform": "X",
        "duration": duration_str,
        "thumbnail": best.get("thumbnail_url") or "",
        "direct_video_url": direct_url,
        "available_qualities": ["1080p", "720p"],
        "max_height": 1080,
    }


def humanize_error(raw: str) -> str:
    low = (raw or "").lower()
    if "fresh cookies" in low:
        return "该平台当前需要 Cookie 验证，请稍后重试或换其他公开链接"
    if "no video could be found in this tweet" in low:
        return "该 X/Twitter 推文未检测到公开视频（可能仅含图片/文字、为敏感需登录内容，或推文已删除）"
    if "sign in to confirm" in low or "not a bot" in low:
        return "YouTube 临时触发了人机校验，请稍后重试"
    if "private video" in low or "members-only" in low or "login required" in low:
        return "该视频为私密或会员专享内容，无法公开解析"
    if "video unavailable" in low or "not found" in low:
        return "视频不存在、已被删除或存在地区限制"
    return raw


def find_binary(name: str) -> Optional[str]:
    """Locate a CLI binary in local .venv, PATH, or common Homebrew locations."""
    venv_bin = BASE_DIR / ".venv" / "bin" / name
    if venv_bin.exists() and os.access(venv_bin, os.X_OK):
        return str(venv_bin)

    found = shutil.which(name)
    if found:
        return found

    for extra_dir in ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin")):
        candidate = Path(extra_dir) / name
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def extract_urls_from_text(raw_text: str) -> List[str]:
    """Extract clean http/https URLs even from messy mobile app share strings."""
    if not raw_text:
        return []
    matches = re.findall(r"https?://[^\s<>\"'\]）】》]+", raw_text)
    cleaned: List[str] = []
    seen = set()
    for m in matches:
        url = m.rstrip(".,;:!?，。；：！？)）]】》\"'")
        if url and url not in seen:
            seen.add(url)
            cleaned.append(url)
    return cleaned


def validate_public_url(url: str) -> Tuple[bool, str]:
    """Basic SSRF defense: ensure http/https scheme and non-private target host."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False, "无效的链接格式"

    if parsed.scheme not in ("http", "https"):
        return False, "仅支持 http / https 链接"

    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "0.0.0.0") or host.endswith(".local") or host.endswith(".internal"):
        return False, "不允许访问本地或内网地址"

    # Check if host is a literal IP
    try:
        ip_obj = ipaddress.ip_address(host)
        if not ip_obj.is_global:
            return False, "不允许访问内网或保留 IP 地址"
        return True, ""
    except ValueError:
        pass

    # Resolve DNS if network is available; block any resolved private IP
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        for info in infos:
            addr = info[4][0]
            ip_obj = ipaddress.ip_address(addr)
            if not ip_obj.is_global:
                return False, "目标域名解析到内网地址，已拒绝"
    except socket.gaierror:
        # Let yt-dlp report DNS/network errors cleanly if offline
        pass
    except Exception:
        pass

    return True, ""


def detect_platform(url: str) -> str:
    lower = url.lower()
    if "bilibili.com" in lower or "b23.tv" in lower:
        return "Bilibili"
    if "youtube.com" in lower or "youtu.be" in lower:
        return "YouTube"
    if "twitter.com" in lower or "x.com" in lower:
        return "X"
    if "tiktok.com" in lower:
        return "TikTok"
    if "douyin.com" in lower or "iesdouyin.com" in lower:
        return "抖音"
    if "xiaohongshu.com" in lower or "xhslink.com" in lower:
        return "小红书"
    if "instagram.com" in lower:
        return "Instagram"
    if "vimeo.com" in lower:
        return "Vimeo"
    if "twitch.tv" in lower:
        return "Twitch"
    try:
        host = urllib.parse.urlparse(url).netloc.replace("www.", "")
        return host.split(".")[0].capitalize() if host else "Web"
    except Exception:
        return "Web"


def format_bytes(num_bytes: Optional[float]) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(num_bytes)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return ""


class RateLimiter:
    """Sliding-window per-IP rate limiter."""

    def __init__(self, max_per_minute: int):
        self.max_per_minute = max_per_minute
        self.lock = threading.Lock()
        self.hits: Dict[str, Deque[float]] = {}

    def allow(self, ip: str) -> bool:
        now = time.time()
        cutoff = now - 60.0
        with self.lock:
            dq = self.hits.setdefault(ip, deque())
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_per_minute:
                return False
            dq.append(now)
            return True


class DownloadManager:
    """Thread-safe queue, worker pool, per-client SSE broadcaster, and file TTL janitor."""

    def __init__(self, max_workers: int = 3):
        self.lock = threading.RLock()
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.client_orders: Dict[str, List[str]] = {}
        self.processes: Dict[str, subprocess.Popen] = {}
        self.cancelled: set = set()
        self.job_queue: "queue.Queue[str]" = queue.Queue()
        self.subscribers: Dict[str, List["queue.Queue[str]"]] = {}

        for i in range(max_workers):
            t = threading.Thread(target=self._worker_loop, name=f"worker-{i}", daemon=True)
            t.start()

        janitor = threading.Thread(target=self._janitor_loop, name="file-janitor", daemon=True)
        janitor.start()

    def subscribe(self, client_id: str) -> "queue.Queue[str]":
        q: "queue.Queue[str]" = queue.Queue(maxsize=100)
        with self.lock:
            self.subscribers.setdefault(client_id, []).append(q)
        return q

    def unsubscribe(self, client_id: str, q: "queue.Queue[str]") -> None:
        with self.lock:
            subs = self.subscribers.get(client_id)
            if subs and q in subs:
                subs.remove(q)
            if subs is not None and not subs:
                self.subscribers.pop(client_id, None)

    def _broadcast_client(self, client_id: str, event_type: str, data: Any) -> None:
        msg = f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        with self.lock:
            subs = list(self.subscribers.get(client_id) or [])
            dead = []
            for sub in subs:
                try:
                    sub.put_nowait(msg)
                except queue.Full:
                    dead.append(sub)
            for d in dead:
                if client_id in self.subscribers and d in self.subscribers[client_id]:
                    self.subscribers[client_id].remove(d)

    @staticmethod
    def _public_task_view(task: Dict[str, Any]) -> Dict[str, Any]:
        """Strip internal filesystem paths before sending to browser."""
        has_file = bool(task.get("filepath") and os.path.exists(task["filepath"]))
        return {
            "id": task["id"],
            "url": task["url"],
            "platform": task["platform"],
            "mode": task["mode"],
            "quality": task["quality"],
            "title": task["title"],
            "thumbnail": task["thumbnail"],
            "duration": task["duration"],
            "status": task["status"],
            "progress": task["progress"],
            "speed": task["speed"],
            "eta": task["eta"],
            "filesize": task["filesize"],
            "filename": task["filename"],
            "file_ready": has_file and task["status"] == "done",
            "download_url": f"/api/files/{task['id']}" if has_file and task["status"] == "done" else "",
            "expires_at": task.get("expires_at", ""),
            "error": task["error"],
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
        }

    def list_tasks(self, client_id: str) -> List[Dict[str, Any]]:
        with self.lock:
            order = self.client_orders.get(client_id) or []
            return [
                self._public_task_view(self.tasks[tid])
                for tid in reversed(order)
                if tid in self.tasks
            ]

    def active_count_for_client(self, client_id: str) -> int:
        with self.lock:
            order = self.client_orders.get(client_id) or []
            return sum(
                1
                for tid in order
                if tid in self.tasks
                and self.tasks[tid]["status"] in ("queued", "preparing", "downloading", "merging")
            )

    def get_task_file(self, task_id: str, client_id: Optional[str] = None) -> Optional[Tuple[str, str]]:
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                return None
            if client_id and task.get("client_id") != client_id:
                return None
            fp = task.get("filepath")
            if fp and os.path.isfile(fp):
                return fp, task.get("filename") or os.path.basename(fp)
            return None

    def enqueue(
        self,
        client_id: str,
        url: str,
        mode: str = "video",
        quality: str = "best",
        title: Optional[str] = None,
        thumbnail: Optional[str] = None,
        duration: Optional[str] = None,
    ) -> Dict[str, Any]:
        task_id = uuid.uuid4().hex[:12]
        now = datetime.now().isoformat(timespec="seconds")
        valid_mode = mode if mode in ("video", "audio", "subtitle") else "video"
        task = {
            "id": task_id,
            "client_id": client_id,
            "url": url.strip(),
            "platform": detect_platform(url),
            "mode": valid_mode,
            "quality": quality or "best",
            "title": title or url.strip(),
            "thumbnail": thumbnail or "",
            "duration": duration or "",
            "status": "queued",
            "progress": 0.0,
            "speed": "",
            "eta": "",
            "filesize": "",
            "filepath": "",
            "filename": "",
            "expires_at": "",
            "expires_ts": 0.0,
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        with self.lock:
            self.tasks[task_id] = task
            order = self.client_orders.setdefault(client_id, [])
            order.append(task_id)
            # Keep last 50 tasks per client in memory
            if len(order) > 50:
                old_id = order.pop(0)
                self._remove_task_file(old_id)
                self.tasks.pop(old_id, None)
            view = self._public_task_view(task)
        self._broadcast_client(client_id, "task", view)
        self.job_queue.put(task_id)
        return view

    def cancel_task(self, client_id: str, task_id: str) -> bool:
        with self.lock:
            task = self.tasks.get(task_id)
            if not task or task.get("client_id") != client_id:
                return False
            self.cancelled.add(task_id)
            proc = self.processes.get(task_id)
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            if task["status"] in ("queued", "preparing", "downloading", "merging"):
                task["status"] = "cancelled"
                task["error"] = "已取消"
                task["updated_at"] = datetime.now().isoformat(timespec="seconds")
                self._broadcast_client(client_id, "task", self._public_task_view(task))
            return True

    def retry_task(self, client_id: str, task_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            old = self.tasks.get(task_id)
            if not old or old.get("client_id") != client_id:
                return None
            return self.enqueue(
                client_id=client_id,
                url=old["url"],
                mode=old["mode"],
                quality=old["quality"],
                title=old.get("title"),
                thumbnail=old.get("thumbnail"),
                duration=old.get("duration"),
            )

    def clear_finished_tasks(self, client_id: str) -> None:
        with self.lock:
            order = self.client_orders.get(client_id) or []
            keep = []
            for tid in order:
                t = self.tasks.get(tid)
                if t and t["status"] in ("queued", "preparing", "downloading", "merging"):
                    keep.append(tid)
                else:
                    self._remove_task_file(tid)
                    self.tasks.pop(tid, None)
            self.client_orders[client_id] = keep
        self._broadcast_client(client_id, "tasks_cleared", {"ok": True})

    def _remove_task_file(self, task_id: str) -> None:
        task_dir = TMP_DOWNLOAD_DIR / task_id
        if task_dir.exists():
            shutil.rmtree(task_dir, ignore_errors=True)

    def _janitor_loop(self) -> None:
        """Delete expired temporary files every 2 minutes to protect server disk."""
        while True:
            time.sleep(120)
            now = time.time()
            expired_ids: List[str] = []
            with self.lock:
                for tid, task in list(self.tasks.items()):
                    exp = task.get("expires_ts", 0.0)
                    if exp and now > exp and task.get("filepath"):
                        expired_ids.append(tid)
                for tid in expired_ids:
                    self._remove_task_file(tid)
                    t = self.tasks.get(tid)
                    if t:
                        t["filepath"] = ""
                        t["expires_at"] = "已过期清理"
                        self._broadcast_client(t["client_id"], "task", self._public_task_view(t))

            # Sweep orphan folders older than TTL + 15 min
            cutoff = now - (FILE_TTL_MINUTES + 15) * 60
            try:
                for child in TMP_DOWNLOAD_DIR.iterdir():
                    if child.is_dir() and child.stat().st_mtime < cutoff:
                        shutil.rmtree(child, ignore_errors=True)
            except Exception:
                pass

    def _update_task(self, task_id: str, **kwargs: Any) -> None:
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                return
            task.update(kwargs)
            task["updated_at"] = datetime.now().isoformat(timespec="seconds")
            client_id = task["client_id"]
            view = self._public_task_view(task)
        self._broadcast_client(client_id, "task", view)

    def _build_ytdlp_command(self, task: Dict[str, Any], ytdlp_bin: str, ffmpeg_bin: Optional[str]) -> List[str]:
        task_dir = TMP_DOWNLOAD_DIR / task["id"]
        task_dir.mkdir(parents=True, exist_ok=True)
        out_template = str(task_dir / "%(title).100B.%(ext)s")

        cmd = [
            ytdlp_bin,
            "--newline",
            "--no-playlist",
            "--no-color",
            "--geo-bypass",
            "--user-agent",
            DESKTOP_UA,
            "--restrict-filenames",
            "--max-filesize",
            MAX_FILESIZE,
            "--progress-template",
            "download:CLIPDOCK_PROG|%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s|%(progress._total_bytes_estimate_str)s|%(progress._total_bytes_str)s",
            "--print",
            "before_dl:CLIPDOCK_META|%(title)s|%(duration_string)s|%(thumbnail)s",
            "--print",
            "after_move:CLIPDOCK_FILE|%(filepath)s",
            "-o",
            out_template,
        ]

        # Platform-specific anti-bot / header tuning
        lower_url = task["url"].lower()
        if "youtube.com" in lower_url or "youtu.be" in lower_url:
            cmd.extend(["--extractor-args", "youtube:player_client=ios,android,web"])
        elif "bilibili.com" in lower_url or "b23.tv" in lower_url:
            cmd.extend(["--add-header", "Referer:https://www.bilibili.com/"])
        elif "xiaohongshu.com" in lower_url or "xhslink.com" in lower_url:
            cmd.extend(["--add-header", "Referer:https://www.xiaohongshu.com/"])

        if ffmpeg_bin:
            cmd.extend(["--ffmpeg-location", str(Path(ffmpeg_bin).parent)])

        if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
            cmd.extend(["--cookies", COOKIES_FILE])

        if PROXY_URL:
            cmd.extend(["--proxy", PROXY_URL])

        mode = task["mode"]
        quality = task["quality"]

        if mode == "subtitle":
            cmd.extend([
                "--skip-download",
                "--write-subs",
                "--write-auto-subs",
                "--sub-langs",
                "zh-Hans,zh-CN,zh-Hant,zh,en.*,en",
            ])
            if ffmpeg_bin:
                cmd.extend(["--convert-subs", "srt"])
        elif mode == "audio":
            if ffmpeg_bin:
                cmd.extend(["-x", "--audio-format", "mp3", "--audio-quality", "0"])
            else:
                cmd.extend(["-f", "bestaudio[ext=m4a]/bestaudio/best"])
        else:
            height_map = {"2160p": 2160, "1080p": 1080, "720p": 720, "480p": 480}
            max_h = height_map.get(quality)
            if ffmpeg_bin:
                if max_h:
                    fmt = f"bestvideo[height<={max_h}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={max_h}]+bestaudio/best[height<={max_h}]/best"
                else:
                    fmt = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
                cmd.extend(["-f", fmt, "--merge-output-format", "mp4"])
            else:
                if max_h:
                    fmt = f"best[height<={max_h}][ext=mp4]/best[height<={max_h}]/best"
                else:
                    fmt = "best[ext=mp4]/best"
                cmd.extend(["-f", fmt])

        cmd.append(task["url"])
        return cmd

    def _worker_loop(self) -> None:
        while True:
            task_id = self.job_queue.get()
            try:
                self._run_task(task_id)
            except Exception as exc:
                self._update_task(task_id, status="error", error=str(exc))
            finally:
                self.job_queue.task_done()

    def _download_direct_media(self, task_id: str, task: Dict[str, Any], meta: Dict[str, Any], ffmpeg_bin: Optional[str]) -> bool:
        """Download a resolved direct MP4 stream (used for Douyin & X fallback) with live progress."""
        direct_url = meta.get("direct_video_url") or ""
        if not direct_url:
            return False

        self._update_task(
            task_id,
            status="downloading",
            title=meta.get("title") or task["title"],
            duration=meta.get("duration") or "",
            thumbnail=meta.get("thumbnail") or "",
            progress=5.0,
        )

        task_dir = TMP_DOWNLOAD_DIR / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        safe_title = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (meta.get("title") or "video")).strip()[:80] or "video"
        mp4_path = task_dir / f"{safe_title}.mp4"

        req = urllib.request.Request(
            direct_url,
            headers={
                "User-Agent": MOBILE_UA if meta.get("platform") == "抖音" else DESKTOP_UA,
                "Referer": "https://www.douyin.com/" if meta.get("platform") == "抖音" else "https://x.com/",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                total = int(resp.headers.get("Content-Length", "0") or "0")
                downloaded = 0
                start_ts = time.time()
                last_emit = 0.0
                with open(mp4_path, "wb") as f:
                    while True:
                        with self.lock:
                            if task_id in self.cancelled:
                                self._remove_task_file(task_id)
                                self._update_task(task_id, status="cancelled", error="已取消", speed="", eta="")
                                return True
                        chunk = resp.read(64 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        downloaded += len(chunk)
                        now = time.time()
                        if now - last_emit >= 0.35:
                            last_emit = now
                            elapsed = max(now - start_ts, 0.1)
                            speed_bps = downloaded / elapsed
                            pct = min(98.0, (downloaded / total) * 100.0) if total > 0 else 50.0
                            self._update_task(
                                task_id,
                                status="downloading",
                                progress=pct,
                                speed=f"{format_bytes(speed_bps)}/s",
                                filesize=format_bytes(total or downloaded),
                            )
        except Exception:
            self._remove_task_file(task_id)
            return False

        final_path = mp4_path
        if task["mode"] == "audio" and ffmpeg_bin:
            self._update_task(task_id, status="merging", progress=99.0, speed="", eta="")
            mp3_path = task_dir / f"{safe_title}.mp3"
            proc = subprocess.run(
                [ffmpeg_bin, "-y", "-i", str(mp4_path), "-vn", "-ab", "192k", str(mp3_path)],
                capture_output=True,
                timeout=120,
            )
            if proc.returncode == 0 and mp3_path.is_file():
                try:
                    mp4_path.unlink()
                except Exception:
                    pass
                final_path = mp3_path

        if not final_path.is_file() or final_path.stat().st_size == 0:
            self._remove_task_file(task_id)
            return False

        exp_ts = time.time() + FILE_TTL_MINUTES * 60
        self._update_task(
            task_id,
            status="done",
            progress=100.0,
            speed="",
            eta="",
            filepath=str(final_path),
            filename=final_path.name,
            filesize=format_bytes(final_path.stat().st_size),
            expires_ts=exp_ts,
            expires_at=f"{FILE_TTL_MINUTES} 分钟内有效",
        )
        return True

    def _run_task(self, task_id: str) -> None:
        with self.lock:
            if task_id in self.cancelled:
                return
            task = dict(self.tasks.get(task_id) or {})
        if not task:
            return

        ffmpeg_bin = find_binary("ffmpeg")
        self._update_task(task_id, status="preparing", progress=0.0, error="")

        # Native cookie-free Douyin path (bypasses yt-dlp's "Fresh cookies needed" error)
        if is_douyin_url(task["url"]) and task["mode"] != "subtitle":
            try:
                dy_meta = resolve_douyin_video(task["url"])
                if dy_meta and self._download_direct_media(task_id, task, dy_meta, ffmpeg_bin):
                    return
            except Exception:
                pass

        ytdlp_bin = find_binary("yt-dlp")
        if not ytdlp_bin:
            self._update_task(task_id, status="error", error="服务器暂未安装 yt-dlp 下载引擎")
            return

        cmd = self._build_ytdlp_command(task, ytdlp_bin, ffmpeg_bin)
        last_error_lines: List[str] = []
        final_filepath = ""

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception as exc:
            self._update_task(task_id, status="error", error=f"启动下载失败: {exc}")
            return

        with self.lock:
            self.processes[task_id] = proc

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue

                if line.startswith("CLIPDOCK_META|"):
                    parts = line.split("|", 3)
                    title = parts[1].strip() if len(parts) > 1 and parts[1].strip() != "NA" else task["title"]
                    duration = parts[2].strip() if len(parts) > 2 and parts[2].strip() != "NA" else ""
                    thumb = parts[3].strip() if len(parts) > 3 and parts[3].strip() != "NA" else ""
                    self._update_task(
                        task_id,
                        status="downloading",
                        title=title,
                        duration=duration,
                        thumbnail=thumb,
                    )
                elif line.startswith("CLIPDOCK_PROG|"):
                    parts = line.split("|")
                    pct_raw = parts[1].strip() if len(parts) > 1 else "0%"
                    speed_raw = parts[2].strip() if len(parts) > 2 else ""
                    eta_raw = parts[3].strip() if len(parts) > 3 else ""
                    est_size = parts[4].strip() if len(parts) > 4 else ""
                    total_size = parts[5].strip() if len(parts) > 5 else ""

                    m = re.search(r"(\d+(?:\.\d+)?)", pct_raw)
                    pct = float(m.group(1)) if m else 0.0
                    size_str = ""
                    for candidate in (total_size, est_size):
                        if candidate and candidate != "NA" and "Unknown" not in candidate:
                            size_str = candidate
                            break

                    self._update_task(
                        task_id,
                        status="downloading",
                        progress=min(pct, 99.9),
                        speed="" if speed_raw in ("NA", "Unknown B/s") else speed_raw,
                        eta="" if eta_raw in ("NA", "Unknown") else eta_raw,
                        filesize=size_str,
                    )
                elif line.startswith("CLIPDOCK_FILE|"):
                    fp = line.split("|", 1)[1].strip()
                    if fp and fp != "NA":
                        final_filepath = fp
                elif "Writing video subtitles to:" in line:
                    sub_path = line.split("Writing video subtitles to:", 1)[1].strip()
                    if sub_path:
                        final_filepath = sub_path
                elif "[Merger]" in line or "[ExtractAudio]" in line:
                    self._update_task(task_id, status="merging", progress=99.0, speed="", eta="")
                elif line.startswith("ERROR:"):
                    last_error_lines.append(line.replace("ERROR:", "").strip())

            retcode = proc.wait()
        finally:
            with self.lock:
                self.processes.pop(task_id, None)

        with self.lock:
            was_cancelled = task_id in self.cancelled

        if was_cancelled:
            self._remove_task_file(task_id)
            self._update_task(task_id, status="cancelled", error="已取消", speed="", eta="")
            return

        # Fallback: locate generated file in task_dir if print hook didn't capture it (e.g., subtitles)
        if retcode == 0 and (not final_filepath or not os.path.isfile(final_filepath)):
            task_dir = TMP_DOWNLOAD_DIR / task_id
            if task_dir.is_dir():
                files = [p for p in task_dir.iterdir() if p.is_file()]
                if files:
                    files.sort(key=lambda p: p.stat().st_size, reverse=True)
                    final_filepath = str(files[0])

        if retcode == 0 and final_filepath and os.path.isfile(final_filepath):
            filename = os.path.basename(final_filepath)
            filesize_str = format_bytes(os.path.getsize(final_filepath))
            exp_ts = time.time() + FILE_TTL_MINUTES * 60
            exp_str = f"{FILE_TTL_MINUTES} 分钟内有效"
            self._update_task(
                task_id,
                status="done",
                progress=100.0,
                speed="",
                eta="",
                filepath=final_filepath,
                filename=filename,
                filesize=filesize_str,
                expires_ts=exp_ts,
                expires_at=exp_str,
            )
        else:
            self._remove_task_file(task_id)
            # X / Twitter fallback via FxTwitter when yt-dlp fails
            if is_twitter_url(task["url"]) and task["mode"] != "subtitle":
                try:
                    tw_meta = resolve_twitter_fallback(task["url"])
                    if tw_meta and self._download_direct_media(task_id, task, tw_meta, ffmpeg_bin):
                        return
                except Exception:
                    pass

            if retcode == 0 and task["mode"] == "subtitle":
                err_msg = "该视频未提供可提取的字幕轨道"
            else:
                raw_err = last_error_lines[-1] if last_error_lines else f"解析或下载失败（退出码 {retcode}）"
                err_msg = humanize_error(raw_err)
            self._update_task(task_id, status="error", error=err_msg, speed="", eta="")


MANAGER = DownloadManager(max_workers=MAX_WORKERS)
LIMITER = RateLimiter(max_per_minute=RATE_LIMIT_PER_MIN)


def inspect_url(url: str) -> Dict[str, Any]:
    if is_douyin_url(url):
        try:
            dy_meta = resolve_douyin_video(url)
            if dy_meta:
                return {k: v for k, v in dy_meta.items() if k != "direct_video_url"}
        except Exception:
            pass

    ytdlp_bin = find_binary("yt-dlp")
    if not ytdlp_bin:
        raise RuntimeError("服务器暂未安装 yt-dlp 引擎")

    cmd = [
        ytdlp_bin,
        "--dump-single-json",
        "--no-playlist",
        "--no-warnings",
        "--geo-bypass",
        "--user-agent",
        DESKTOP_UA,
    ]
    lower_url = url.lower()
    if "youtube.com" in lower_url or "youtu.be" in lower_url:
        cmd.extend(["--extractor-args", "youtube:player_client=ios,android,web"])
    elif "bilibili.com" in lower_url or "b23.tv" in lower_url:
        cmd.extend(["--add-header", "Referer:https://www.bilibili.com/"])
    elif "xiaohongshu.com" in lower_url or "xhslink.com" in lower_url:
        cmd.extend(["--add-header", "Referer:https://www.xiaohongshu.com/"])

    if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
        cmd.extend(["--cookies", COOKIES_FILE])
    if PROXY_URL:
        cmd.extend(["--proxy", PROXY_URL])
    cmd.append(url)

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=35,
    )
    if proc.returncode != 0:
        if is_twitter_url(url):
            try:
                tw_meta = resolve_twitter_fallback(url)
                if tw_meta:
                    return {k: v for k, v in tw_meta.items() if k != "direct_video_url"}
            except Exception:
                pass
        err = (proc.stderr or proc.stdout or "解析失败").strip().splitlines()
        msg = err[-1] if err else "解析失败"
        raise RuntimeError(humanize_error(msg.replace("ERROR:", "").strip()))

    info = json.loads(proc.stdout)
    heights = sorted(
        {
            int(f["height"])
            for f in (info.get("formats") or [])
            if f.get("height") and f.get("vcodec") not in (None, "none")
        },
        reverse=True,
    )
    presets = []
    for h in (2160, 1080, 720, 480):
        if any(avail >= h for avail in heights):
            presets.append(f"{h}p")

    duration_sec = info.get("duration")
    duration_str = info.get("duration_string") or ""
    if not duration_str and isinstance(duration_sec, (int, float)):
        mins, secs = divmod(int(duration_sec), 60)
        hrs, mins = divmod(mins, 60)
        duration_str = f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"

    return {
        "url": url,
        "title": info.get("title") or url,
        "uploader": info.get("uploader") or info.get("channel") or "",
        "platform": detect_platform(url),
        "duration": duration_str,
        "thumbnail": info.get("thumbnail") or "",
        "available_qualities": presets,
        "max_height": heights[0] if heights else None,
    }


class ClipDockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _client_ip(self) -> str:
        if TRUST_PROXY:
            xff = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            if xff:
                return xff
            xri = self.headers.get("X-Real-IP", "").strip()
            if xri:
                return xri
        return self.client_address[0]

    def _client_id(self, query_params: Optional[Dict[str, List[str]]] = None) -> str:
        cid = (self.headers.get("X-Client-ID") or "").strip()
        if not cid and query_params and "cid" in query_params:
            cid = query_params["cid"][0].strip()
        if not re.match(r"^[a-zA-Z0-9_-]{8,64}$", cid):
            return f"ip_{self._client_ip()}"
        return cid

    def _add_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._add_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 64 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        target = (STATIC_DIR / clean).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
            return
        ctype, _ = mimetypes.guess_type(str(target))
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self._add_security_headers()
        self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=300" if clean != "index.html" else "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _stream_file(self, filepath: str, filename: str) -> None:
        file_size = os.path.getsize(filepath)
        ctype, _ = mimetypes.guess_type(filename)
        encoded_name = urllib.parse.quote(filename)
        self.send_response(HTTPStatus.OK)
        self._add_security_headers()
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(file_size))
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encoded_name}")
        self.send_header("Cache-Control", "private, max-age=600")
        self.end_headers()
        with open(filepath, "rb") as f:
            while True:
                chunk = f.read(64 * 1024)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            self._send_json({"ok": True, "service": "clipdock"})
            return

        if path == "/api/status":
            ytdlp_bin = find_binary("yt-dlp")
            ffmpeg_bin = find_binary("ffmpeg")
            self._send_json(
                {
                    "ok": True,
                    "mode": "public",
                    "ytdlp_ready": bool(ytdlp_bin),
                    "ffmpeg_ready": bool(ffmpeg_bin),
                    "limits": {
                        "max_filesize": MAX_FILESIZE,
                        "max_batch_urls": MAX_BATCH_URLS,
                        "file_ttl_minutes": FILE_TTL_MINUTES,
                    },
                }
            )
            return

        if path == "/api/tasks":
            cid = self._client_id(qs)
            self._send_json({"tasks": MANAGER.list_tasks(cid)})
            return

        if path.startswith("/api/files/"):
            task_id = path.split("/")[3]
            cid = self._client_id(qs) if ("cid" in qs or self.headers.get("X-Client-ID")) else None
            found = MANAGER.get_task_file(task_id, client_id=cid)
            if not found:
                self._send_json({"error": "文件不存在或已过期自动清理"}, status=404)
                return
            self._stream_file(found[0], found[1])
            return

        if path == "/api/cover":
            cover_url = (qs.get("url") or [""])[0].strip()
            title = (qs.get("title") or ["cover"])[0].strip()
            ok, reason = validate_public_url(cover_url)
            if not ok:
                self._send_json({"error": reason}, status=400)
                return
            try:
                req = urllib.request.Request(cover_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = resp.read(15 * 1024 * 1024)
                    ctype = resp.headers.get("Content-Type", "image/jpeg")
                ext = ".png" if "png" in ctype else (".webp" if "webp" in ctype else ".jpg")
                safe_name = re.sub(r'[\\/:*?"<>|]+', "_", title)[:80].strip() or "video_cover"
                encoded = urllib.parse.quote(f"{safe_name}_cover{ext}")
                self.send_response(HTTPStatus.OK)
                self._add_security_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encoded}")
                self.end_headers()
                self.wfile.write(data)
            except Exception as exc:
                self._send_json({"error": f"获取封面失败: {exc}"}, status=400)
            return

        if path == "/api/events":
            cid = self._client_id(qs)
            self.send_response(HTTPStatus.OK)
            self._add_security_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            sub = MANAGER.subscribe(cid)
            try:
                self.wfile.write(b"event: ping\ndata: {\"ok\": true}\n\n")
                self.wfile.flush()
                while True:
                    try:
                        msg = sub.get(timeout=20)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                MANAGER.unsubscribe(cid, sub)
            return

        if path == "/favicon.ico":
            self._serve_static("favicon.svg")
            return

        if path == "/" or path.startswith("/static/") or path in ("/styles.css", "/app.js", "/index.html", "/favicon.svg"):
            rel = path.replace("/static/", "", 1)
            self._serve_static(rel)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        ip = self._client_ip()
        cid = self._client_id()

        if not LIMITER.allow(ip):
            self._send_json({"error": "请求过于频繁，请稍后再试"}, status=429)
            return

        try:
            body = self._read_json()
        except Exception:
            self._send_json({"error": "无效的 JSON 请求"}, status=400)
            return

        if path == "/api/inspect":
            raw_url = str(body.get("url") or "").strip()
            urls = extract_urls_from_text(raw_url)
            if not urls:
                self._send_json({"error": "未识别到有效的视频链接"}, status=400)
                return
            ok, reason = validate_public_url(urls[0])
            if not ok:
                self._send_json({"error": reason}, status=400)
                return
            try:
                meta = inspect_url(urls[0])
                self._send_json(meta)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)
            return

        if path == "/api/downloads":
            urls_raw = body.get("urls")
            if isinstance(urls_raw, list):
                urls = extract_urls_from_text("\n".join(str(x) for x in urls_raw))
            elif isinstance(urls_raw, str):
                urls = extract_urls_from_text(urls_raw)
            else:
                urls = extract_urls_from_text(str(body.get("url") or ""))

            if not urls:
                self._send_json({"error": "未识别到有效的 http/https 视频链接"}, status=400)
                return

            if len(urls) > MAX_BATCH_URLS:
                self._send_json({"error": f"单次最多支持批量提交 {MAX_BATCH_URLS} 条链接"}, status=400)
                return

            for u in urls:
                ok, reason = validate_public_url(u)
                if not ok:
                    self._send_json({"error": f"{reason}：{u}"}, status=400)
                    return

            active = MANAGER.active_count_for_client(cid)
            if active + len(urls) > MAX_ACTIVE_PER_CLIENT + MAX_BATCH_URLS:
                self._send_json({"error": "当前进行中的任务过多，请等待部分完成后再提交"}, status=429)
                return

            mode = str(body.get("mode") or "video")
            quality = str(body.get("quality") or "best")
            title = body.get("title") if len(urls) == 1 else None
            thumbnail = body.get("thumbnail") if len(urls) == 1 else None
            duration = body.get("duration") if len(urls) == 1 else None

            created = []
            for u in urls:
                created.append(
                    MANAGER.enqueue(
                        client_id=cid,
                        url=u,
                        mode=mode,
                        quality=quality,
                        title=title,
                        thumbnail=thumbnail,
                        duration=duration,
                    )
                )
            self._send_json({"tasks": created}, status=201)
            return

        if path.startswith("/api/tasks/") and path.endswith("/cancel"):
            tid = path.split("/")[3]
            ok = MANAGER.cancel_task(cid, tid)
            self._send_json({"ok": ok}, status=200 if ok else 404)
            return

        if path.startswith("/api/tasks/") and path.endswith("/retry"):
            tid = path.split("/")[3]
            new_task = MANAGER.retry_task(cid, tid)
            if new_task:
                self._send_json({"task": new_task}, status=201)
            else:
                self._send_json({"error": "任务不存在"}, status=404)
            return

        if path == "/api/tasks/clear":
            MANAGER.clear_finished_tasks(cid)
            self._send_json({"ok": True})
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), ClipDockHandler)
    print(f"ClipDock Public Web Server running at http://{HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down ClipDock...", flush=True)
        server.server_close()


if __name__ == "__main__":
    main()
