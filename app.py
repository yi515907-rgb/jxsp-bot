#!/usr/bin/env python3
"""KK's Telegram link-parsing bot daemon (@JXSP_bot).

Long-polls getUpdates via the Bot API (token stays in the Secure Vault;
only the hsurr: surrogate is handled here), extracts links from messages,
downloads the media with yt-dlp / parsehub and sends it back to the chat.
Bot API upload limit is 50 MB; oversized videos fall back to a direct link.
"""
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid


YT_DLP = shutil.which("yt-dlp") or "yt-dlp"
MAX_UPLOAD = 50 * 1024 * 1024
PROXY = os.environ.get("https_proxy") or None
URL_RE = re.compile(r"https?://[^\s<>\"'，。；、）】]+")

HELP_TEXT = (
    "把视频链接发给我，我解析好把视频发回给你 🎬\n"
    "支持：抖音、B站、小红书、YouTube、Twitter/X 等 yt-dlp 能解析的平台。\n"
    "单个视频超过 50MB 时我会发直链给你下载。"
)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


def api_url(method):
    token = os.environ["BOT_TOKEN"]
    return f"https://api.telegram.org/bot{token}/{method}"


def call(method, payload=None, timeout=60):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(
        api_url(method), data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code,
                "body": e.read().decode(errors="replace")[:500]}


def send_text(chat_id, text, reply_to=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    return call("sendMessage", payload)


def send_file(chat_id, path, caption=None, reply_to=None):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp"):
        method, field = "sendPhoto", "photo"
    elif ext in (".mp3", ".m4a", ".ogg"):
        method, field = "sendAudio", "audio"
    else:
        method, field = "sendVideo", "video"
    boundary = uuid.uuid4().hex
    parts = []

    def field_part(name, value):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"\r\n\r\n{value}\r\n'.encode()
        )

    field_part("chat_id", str(chat_id))
    if caption:
        field_part("caption", caption[:1000])
    if reply_to:
        field_part("reply_to_message_id", str(reply_to))
    if method == "sendVideo":
        field_part("supports_streaming", "true")
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    with open(path, "rb") as f:
        blob = f.read()
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; "
        f'name="{field}"; filename="{os.path.basename(path)}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode() + blob + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    req = urllib.request.Request(
        api_url(method), data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=300) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code,
                "body": e.read().decode(errors="replace")[:500]}


def log(*args):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


def ytdlp_download(url, workdir, height):
    """Download with yt-dlp; return (files, title, direct_url)."""
    fmt = (f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
           f"b[height<={height}][ext=mp4]/bv*[height<={height}]+ba/"
           f"b[height<={height}]/b")
    cmd = [YT_DLP, "--no-playlist", "--no-warnings", "--no-check-certificates", "--socket-timeout", "60", "--retries", "5", "-f", fmt,
           "--merge-output-format", "mp4",
           "-o", os.path.join(workdir, "%(title).60s.%(ext)s"),
           "--print", "title",
           "--print", "after_move:%(filepath)s", url]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip().splitlines()[-1][:300]
                           if proc.stderr.strip() else "yt-dlp failed")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    files = [ln for ln in lines if os.path.isfile(ln)]
    title = lines[0] if lines and not os.path.isfile(lines[0]) else ""
    return files, title


def ytdlp_direct_url(url):
    proc = subprocess.run(
        [YT_DLP, "--no-playlist", "--no-warnings", "--no-check-certificates", "-g",
         "-f", "b[ext=mp4]/b", url],
        capture_output=True, text=True, timeout=120)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip().splitlines()[0]
    return None


def parsehub_download(url, workdir):
    """Try the parsehub library (抖音/小红书/快手/微博等); return (files, title)."""
    from parsehub import ParseHub

    hub = ParseHub()
    parsed = hub.parse_sync(url, proxy=PROXY)
    title = getattr(parsed, "title", "") or ""
    result = hub.download_sync(url, workdir, proxy=PROXY, parse_proxy=PROXY)
    files = []
    for root, _dirs, names in os.walk(workdir):
        for name in sorted(names):
            if name == "metadata.json":
                continue
            files.append(os.path.join(root, name))
    if not files:
        raise RuntimeError("parsehub returned no media")
    return files[:10], title


def handle_url(chat_id, url, reply_to):
    send_text(chat_id, "收到链接，解析中… ⏳", reply_to)
    workdir = tempfile.mkdtemp(prefix="jxsp_")
    errors = []
    try:
        files, title = [], ""
        # parsehub first for platforms yt-dlp struggles with (抖音/小红书)
        if any(d in url for d in ("douyin.com", "iesdouyin.com",
                                  "xiaohongshu.com", "xhslink.com",
                                  "kuaishou.com", "weibo.com", "weibo.cn",
                                  "twitter.com", "x.com", "instagram.com",
                                  "tiktok.com")):
            try:
                files, title = parsehub_download(url, workdir)
            except Exception as e:  # noqa: BLE001
                errors.append(f"parsehub: {e}")
                log("parsehub failed:", e)
        if not files:
            for height in (720, 480, 360):
                try:
                    files, title = ytdlp_download(url, workdir, height)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"yt-dlp: {e}")
                    log("yt-dlp failed:", e)
                    break
                if files and os.path.getsize(files[0]) <= MAX_UPLOAD:
                    break
                log(f"file too big at {height}p, retrying lower")
                for f in files:
                    os.remove(f)
                files = []
        if not files:
            direct = None
            try:
                direct = ytdlp_direct_url(url)
            except Exception:  # noqa: BLE001
                pass
            if direct:
                send_text(chat_id,
                          "视频超过 50MB 发不了文件，给你直链下载 👇\n" + direct,
                          reply_to)
            else:
                send_text(chat_id,
                          "这个链接没解析出来 😢 可能是平台要登录/验证，"
                          "或者链接过期了。换一个试试？", reply_to)
            return
        sent = 0
        for f in files:
            if os.path.getsize(f) > MAX_UPLOAD:
                direct = ytdlp_direct_url(url)
                msg = "视频超过 50MB 发不了文件"
                msg += ("，直链下载 👇\n" + direct) if direct else "，暂时没拿到直链。"
                send_text(chat_id, msg, reply_to)
                continue
            resp = send_file(chat_id, f, caption=title or None, reply_to=reply_to)
            if resp.get("ok"):
                sent += 1
            else:
                log("send_file failed:", resp)
                send_text(chat_id, "文件下载好了但发送失败，再发一次链接试试？",
                          reply_to)
        log(f"handled {url} -> sent {sent} file(s)")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)



def handle_update(update):
    msg = update.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = msg.get("text") or msg.get("caption") or ""
    if not chat_id:
        return
    if text.strip().startswith(("/start", "/help")):
        send_text(chat_id, HELP_TEXT, msg.get("message_id")); return
    urls = URL_RE.findall(text)
    if not urls:
        send_text(chat_id, HELP_TEXT, msg.get("message_id")); return
    for url in urls[:3]:
        try:
            handle_url(chat_id, url.rstrip(".,)"), msg.get("message_id"))
        except Exception as e:
            log("handle_url error:", repr(e))
            send_text(chat_id, "解析出错了 😢 再试一次？", msg.get("message_id"))

def main():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    port = int(os.environ.get("PORT", "10000"))
    external = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    if external:
        log("setWebhook:", call("setWebhook", {"url": external + "/webhook", "allowed_updates": ["message"]}))
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
            try:
                update = json.loads(body.decode())
                threading.Thread(target=handle_update, args=(update,), daemon=True).start()
            except Exception as e:
                log("webhook error", repr(e))
        def log_message(self, *a):
            pass
    log("listening", port)
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()

if __name__ == "__main__":
    main()
