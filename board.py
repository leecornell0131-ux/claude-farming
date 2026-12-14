#!/usr/bin/env python3
"""레퍼런스 보드

유튜브 "레퍼런스" 재생목록과 인스타 좋아요·공유 링크를 썸네일 카드로 보여주고,
"배워" 칸으로 옮긴 것만 내려받아 rea-video로 분해한 뒤 Claude가 릴스 제안을 써 둔다.

- 기본은 이 PC(127.0.0.1)에서만 열린다. config.json의 listen_host를 "0.0.0.0"으로 바꾸면 폰에서도 열리고, 그때는 토큰이 있어야 한다.
- 폰 공유 단축어는 /api/add 에 토큰을 붙여 링크를 보낸다.
"""
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
THUMBS = DATA / "thumbs"
VIDEOS = DATA / "videos"
OUT = ROOT / "분해결과"
CONFIG = ROOT / "config.json"
STATE = DATA / "state.json"
LOG = DATA / "board.log"
RULES = ROOT / "제안_규칙.md"
PAGE = ROOT / "board.html"

DEFAULT_CFG = {
    "port": 4330,
    "youtube_playlist_url": "",
    "youtube_auto_learn": True,
    "youtube_sync_minutes": 30,
    "max_learn_per_day": 5,
    "ig_thumb_per_day": 150,
    "ig_thumb_gap_seconds": 5,
    "ocr_lang": "ko",
    "claude_proposal": True,
    "triage_model": "haiku",
    "proposal_model": "sonnet",
    "share_token": "",
    "api_key": "",
    "listen_host": "127.0.0.1",   # 폰에서 열려면 "0.0.0.0" (같은 와이파이·Tailscale). 그때는 토큰이 있어야 열려요          # Console API 키 (있으면 월 API 크레딧부터 씀, 화면에는 안 보냄)
}

NO_WINDOW = 0x08000000 if os.name == "nt" else 0
LOCK = threading.RLock()
WAKE = threading.Event()


def log(*a):
    line = f"[{datetime.now():%m-%d %H:%M:%S}] " + " ".join(str(x) for x in a)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if sys.stdout:
        try:
            print(line, flush=True)
        except Exception:
            pass


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def save_json(p, obj):
    p = Path(p)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    got = load_json(CONFIG, None)
    if got is None and CONFIG.exists():  # 고장난 설정 파일을 기본값으로 덮어쓰지 않는다
        log("config.json을 못 읽었어요. 파일을 확인해 주세요.")
        cfg["share_token"] = secrets.token_urlsafe(16)  # 아무도 모르는 값으로 잠가 둠
        return cfg
    cfg.update(got or {})
    if not cfg.get("share_token"):
        cfg["share_token"] = secrets.token_urlsafe(12)
        save_json(CONFIG, cfg)
    return cfg


# ---------------------------------------------------------------- state
STATE_OBJ = None


def state():
    global STATE_OBJ
    if STATE_OBJ is None:
        STATE_OBJ = load_json(STATE, {"items": {}, "learn_log": {}, "thumb_log": {}})
        STATE_OBJ.setdefault("items", {})
        STATE_OBJ.setdefault("learn_log", {})
        STATE_OBJ.setdefault("thumb_log", {})
        STATE_OBJ.setdefault("cost_log", {})
        STATE_OBJ.setdefault("credit_log", {})
    return STATE_OBJ


def persist():
    with LOCK:
        save_json(STATE, state())


def today():
    return datetime.now().strftime("%Y-%m-%d")


def now():
    return int(time.time())


YT_RE = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})")
IG_RE = re.compile(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(p|reel|reels|tv)/([A-Za-z0-9_-]+)")


def classify(url):
    url = (url or "").strip()
    m = YT_RE.search(url)
    if m:
        vid = m.group(1)
        return {"id": f"yt:{vid}", "src": "youtube", "url": f"https://www.youtube.com/watch?v={vid}",
                "thumb": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"}
    m = IG_RE.search(url)
    if m:
        kind, code = m.group(1), m.group(2)
        kind = "reel" if kind in ("reel", "reels") else kind
        return {"id": f"ig:{code}", "src": "instagram", "url": f"https://www.instagram.com/{kind}/{code}/"}
    return None


def add_item(info, status="inbox", **extra):
    """새 항목이면 추가하고 True. 이미 있으면 빈 칸만 채우고 False."""
    with LOCK:
        items = state()["items"]
        it = items.get(info["id"])
        if it:
            for k, v in {**info, **extra}.items():
                if v and not it.get(k):
                    it[k] = v
            return False
        it = {"title": "", "author": "", "thumb": "", "added": now(), "liked_at": 0,
              "status": status, "moved": now(), "job": "", "error": "", "out": "", "video": ""}
        it.update(info)
        it.update({k: v for k, v in extra.items() if v})
        items[info["id"]] = it
        return True


# ---------------------------------------------------------------- tools
def run(cmd, cwd=None, timeout=1800, stdin_text=None):
    log("실행:", " ".join(str(c) for c in cmd)[:300])
    p = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True, text=True, input=stdin_text,
                       stdin=None if stdin_text is not None else subprocess.DEVNULL,
                       encoding="utf-8", errors="replace", timeout=timeout, creationflags=NO_WINDOW)
    return p.returncode, p.stdout, p.stderr


def ytdlp(*args, timeout=900):
    return run([sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-progress", *args], timeout=timeout)


def ensure_path():
    """winget으로 깐 ffmpeg가 PATH에 늦게 잡히는 경우를 대비해 사용자 PATH를 다시 읽는다."""
    if shutil.which("ffprobe"):
        return
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                user_path = winreg.QueryValueEx(k, "Path")[0]
            os.environ["PATH"] = os.path.expandvars(user_path) + os.pathsep + os.environ.get("PATH", "")
        except OSError:
            pass
        if not shutil.which("ffprobe"):
            base = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Packages"
            for exe in base.glob("Gyan.FFmpeg*/*/bin/ffprobe.exe"):
                os.environ["PATH"] = str(exe.parent) + os.pathsep + os.environ["PATH"]
                break


def safe_name(item_id):
    return re.sub(r"[^A-Za-z0-9_-]", "_", item_id)


# ---------------------------------------------------------------- youtube
def sync_youtube():
    cfg = load_cfg()
    url = (cfg.get("youtube_playlist_url") or "").strip()
    if not url:
        return "유튜브 재생목록 주소가 아직 없어요"
    code, out, err = ytdlp("--flat-playlist", "-J", url, timeout=300)
    if code != 0:
        log("재생목록 읽기 실패", err[-500:])
        return "재생목록을 못 읽었어요. 공개 범위가 '일부 공개'인지 확인해 주세요"
    data = json.loads(out)
    new = 0
    status = "learn" if cfg.get("youtube_auto_learn") else "inbox"
    for e in data.get("entries") or []:
        vid = e.get("id")
        if not vid:
            continue
        info = classify(f"https://youtu.be/{vid}")
        if add_item(info, status=status, title=e.get("title") or "",
                    author=e.get("channel") or e.get("uploader") or "",
                    duration=e.get("duration") or 0, liked_at=now()):
            new += 1
    with LOCK:
        state()["yt_synced"] = now()
    persist()
    if new:
        WAKE.set()
    return f"유튜브 새 영상 {new}개"


# ---------------------------------------------------------------- instagram export
def walk_export(obj, ctx=None, found=None):
    """인스타 '내 정보 다운로드' JSON 어디에 있든 인스타 링크와 가까운 시간·계정명을 줍는다."""
    if found is None:
        found = []
    ctx = dict(ctx or {})
    if isinstance(obj, dict):
        for k in ("title", "author", "username"):
            if isinstance(obj.get(k), str) and obj.get(k):
                ctx["author"] = obj[k]
        if isinstance(obj.get("timestamp"), (int, float)):
            ctx["ts"] = int(obj["timestamp"])
        for v in obj.values():
            if isinstance(v, str):
                if IG_RE.search(v):
                    found.append((v, ctx.get("ts", 0), ctx.get("author", "")))
            else:
                walk_export(v, ctx, found)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, str):
                if IG_RE.search(v):
                    found.append((v, ctx.get("ts", 0), ctx.get("author", "")))
            else:
                walk_export(v, ctx, found)
    return found


def walk_collections(obj):
    """saved_collections.json: 컬렉션 머리줄(Name에 링크 없음) 다음에 그 컬렉션 게시물이 이어진다."""
    found = []
    current = ""

    def rows(o):
        if isinstance(o, list):
            yield from (x for x in o if isinstance(x, dict))
        elif isinstance(o, dict):
            for v in o.values():
                if isinstance(v, list):
                    yield from (x for x in v if isinstance(x, dict))

    for row in rows(obj):
        links = walk_export(row)
        if not links:
            smd = row.get("string_map_data") or {}
            name = (smd.get("Name") or smd.get("이름") or {}).get("value") if isinstance(smd, dict) else None
            if name:
                current = name
            continue
        for href, ts, author in links:
            found.append((href, ts, row.get("title") if row.get("title") != "Collection" else author, current))
    return found


def is_ref_collection(name):
    n = (name or "").lower().replace(" ", "")
    return "레퍼런스" in n or "reference" in n or n == "ref"


def import_export(name, raw):
    files = []
    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            for n in z.namelist():
                low = n.lower()
                if (low.endswith(".json") or low.endswith(".html")) and ("liked" in low or "saved" in low or "like" in low):
                    files.append((n, z.read(n)))
    else:
        files.append((name, raw))
    # 컬렉션 파일을 먼저 읽어야 '레퍼런스' 컬렉션 표시가 이긴다
    files.sort(key=lambda f: "collection" not in f[0].lower())
    links = []
    for n, b in files:
        text = b.decode("utf-8", errors="replace")
        kind = "saved" if "saved" in n.lower() else "liked"
        if "collection" in n.lower():
            try:
                for href, ts, author, coll in walk_collections(json.loads(text)):
                    links.append((href, ts, author, "collection:" + coll if coll else "saved"))
                continue
            except ValueError:
                pass
        if n.lower().endswith(".json") or text.lstrip()[:1] in "[{":
            try:
                for href, ts, author in walk_export(json.loads(text)):
                    links.append((href, ts, author, kind))
                continue
            except ValueError:
                pass
        for href in re.findall(r"https?://(?:www\.)?instagram\.com/[^\s\"'<>]+", text):
            links.append((href, 0, "", kind))
    new = 0
    to_learn = 0
    for href, ts, author, kind in links:
        info = classify(href)
        if not info:
            continue
        ref = kind.startswith("collection:") and is_ref_collection(kind[11:])
        if add_item(info, status="learn" if ref else "inbox", author=author, liked_at=ts or now(), origin=kind):
            new += 1
            to_learn += ref
    persist()
    if to_learn:
        WAKE.set()
    return {"found": len(links), "new": new, "learn": to_learn, "files": [n for n, _ in files]}


# ---------------------------------------------------------------- thumbnails (instagram)
def ig_meta(it):
    code, out, err = ytdlp("--dump-single-json", "--skip-download", it["url"], timeout=120)
    if code != 0:
        raise RuntimeError(err.strip().splitlines()[-1] if err.strip() else "메타데이터 없음")
    d = json.loads(out)
    thumb_url = d.get("thumbnail") or ""
    local = ""
    if thumb_url:
        dest = THUMBS / (safe_name(it["id"]) + ".jpg")
        req = urllib.request.Request(thumb_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            dest.write_bytes(r.read())
        local = "thumb/" + dest.name
    title = (d.get("description") or d.get("title") or "").strip().splitlines()
    return {"thumb": local, "title": (title[0] if title else "")[:120],
            "author": d.get("uploader") or d.get("channel") or "", "duration": d.get("duration") or 0}


def thumb_loop():
    while True:
        time.sleep(3)
        try:
            cfg = load_cfg()
            with LOCK:
                tl = state()["thumb_log"]
                done_today = tl.get(today(), 0)
                if done_today >= cfg["ig_thumb_per_day"]:
                    continue
                todo = [it for it in state()["items"].values()
                        if it["src"] == "instagram" and not it.get("thumb") and not it.get("thumb_failed")
                        and it["status"] != "pass" and it.get("url")]
                todo.sort(key=lambda x: (x["status"] != "learn", -(x.get("liked_at") or 0)))
                it = todo[0] if todo else None
            if not it:
                time.sleep(20)
                continue
            try:
                meta = ig_meta(it)
                with LOCK:
                    for k, v in meta.items():
                        if v:
                            it[k] = v
                    if not it.get("thumb"):
                        it["thumb_failed"] = "썸네일 없음"
            except Exception as e:
                with LOCK:
                    it["thumb_failed"] = str(e)[:200]
            with LOCK:
                tl[today()] = done_today + 1
            persist()
            time.sleep(cfg["ig_thumb_gap_seconds"])
        except Exception:
            log("썸네일 오류", traceback.format_exc()[-800:])
            time.sleep(30)


# ---------------------------------------------------------------- learn worker
def set_job(it, job, **kw):
    with LOCK:
        if job == "error":
            prev = it.get("job")
            it["failed_step"] = ("queued_style" if prev in RUNNING_STYLE + ("queued_style",)
                                 else "queued_install" if prev in ("installing", "queued_install") else "")
        if it.get("job") != job:
            it["job_at"] = now()
        if job == "ask" and not it.get("ready_at"):
            it["ready_at"] = now()
        it["job"] = job
        it.update(kw)
    persist()


def find_video(stem):
    for p in sorted(VIDEOS.glob(stem + ".*")):
        if p.suffix.lower() in (".mp4", ".mov", ".webm", ".mkv", ".m4v"):
            return p
    return None


TEXT_LIMIT = 20000
LONG_SECONDS = 180


def claude_cmd():
    return shutil.which("claude") or str(Path.home() / ".local/bin/claude.exe")


def add_cost(it, usd):
    """claude -p 가 알려주는 비용(API 요금 기준 환산)을 카드와 날짜별로 쌓는다."""
    if not usd:
        return
    with LOCK:
        if it is not None:
            it["cost"] = round(float(it.get("cost") or 0) + usd, 4)
        cl = state()["cost_log"]
        cl[today()] = round(float(cl.get(today()) or 0) + usd, 4)
    persist()


# ---- Claude API (Console 키가 있으면 월 API 크레딧에서 먼저 씀) ----
API_MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
# $/1M 토큰 (입력, 출력, 캐시 읽기, 캐시 쓰기)
API_PRICE = {"claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125), "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
             "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0)}
WEB_SEARCH_PER_CALL = 0.01
API_PAUSE_SECONDS = 6 * 3600   # 크레딧이 바닥나면 6시간 동안은 구독 사용량으로


def api_usable(cfg):
    if not cfg.get("api_key") or state().get("api_key_bad"):
        return False
    return now() >= int(state().get("api_paused_until") or 0)


def api_cost(model, usage):
    pin, pout, pread, pwrite = API_PRICE.get(model, API_PRICE["claude-sonnet-5-5"])
    u = usage
    cost = ((getattr(u, "input_tokens", 0) or 0) * pin + (getattr(u, "output_tokens", 0) or 0) * pout
            + (getattr(u, "cache_read_input_tokens", 0) or 0) * pread
            + (getattr(u, "cache_creation_input_tokens", 0) or 0) * pwrite) / 1_000_000
    stu = getattr(u, "server_tool_use", None)
    if stu is not None:
        cost += (getattr(stu, "web_search_requests", 0) or 0) * WEB_SEARCH_PER_CALL
    return cost


def add_credit(it, usd):
    if not usd:
        return
    with LOCK:
        if it is not None:
            it["cost_api"] = round(float(it.get("cost_api") or 0) + usd, 4)
        cl = state()["credit_log"]
        m = today()[:7]
        cl[m] = round(float(cl.get(m) or 0) + usd, 4)
    persist()


def api_attachments(folder):
    """rea-video 결과 폴더에서 글 파일과 스토리보드 그림을 모은다 (API 모드는 파일을 직접 못 열어서)."""
    import base64
    folder = Path(folder)
    parts, text = [], []
    for name in ("VIDEO.md", "video/timeline.md", "video/rhythm.md", "video/content.md", "video/packaging.md"):
        f = folder / name
        if f.exists():
            text.append(f"===== {name} =====\n" + f.read_text(encoding="utf-8", errors="replace"))
    sb = next(iter(sorted(folder.rglob("storyboard.jpg"))), None)
    if sb and sb.stat().st_size < 4_500_000:
        parts.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                  "data": base64.standard_b64encode(sb.read_bytes()).decode()}})
    if text:
        parts.append({"type": "text", "text": "\n\n".join(text)})
    return parts


def ask_api(prompt, model_key, web=False, files_dir=None, it=None):
    import anthropic
    cfg = load_cfg()
    model = API_MODELS.get(model_key, model_key)
    client = anthropic.Anthropic(api_key=cfg["api_key"], timeout=600)
    content = (api_attachments(files_dir) if files_dir else []) + [{"type": "text", "text": prompt}]
    messages = [{"role": "user", "content": content}]
    kw = {"model": model, "max_tokens": 16000, "messages": messages,
          "output_config": {"effort": "low" if model_key == "haiku" else "medium"}}
    if web:
        kw["tools"] = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 6},
                       {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 6}]
    total = 0.0
    container = None
    for _ in range(6):
        if container:
            kw["container"] = container
        resp = client.messages.create(**kw)
        total += api_cost(model, resp.usage)
        if getattr(resp, "container", None):
            container = resp.container.id
        if resp.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": resp.content})
    add_credit(it, total)
    if resp.stop_reason == "refusal":
        raise RuntimeError("API가 이 요청을 거절했어요")
    text = "\n".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    if not text:
        raise RuntimeError("API 답이 비어 있어요")
    with LOCK:
        if it is not None:
            it["engine"] = "API 크레딧"
    return text


def ask_claude(prompt, cwd, model, tools="Read,Glob,Grep", timeout=900, it=None, files_dir=None):
    cfg = load_cfg()
    if api_usable(cfg):
        try:
            import anthropic
            try:
                return ask_api(prompt, model, web="WebSearch" in (tools or ""), files_dir=files_dir, it=it)
            except anthropic.BadRequestError as e:
                msg = str(getattr(e, "message", e))
                if "credit balance" in msg.lower():
                    with LOCK:
                        state()["api_paused_until"] = now() + API_PAUSE_SECONDS
                    persist()
                    log("API 크레딧 바닥 → 구독 사용량으로 전환")
                else:
                    log("API 요청 오류 → 구독 사용량으로", msg[:200])
            except anthropic.AuthenticationError:
                with LOCK:
                    state()["api_key_bad"] = True
                persist()
                log("API 키가 틀려요 → 구독 사용량으로")
            except Exception as e:  # 네트워크·거절 등은 이번 한 번만 Max로
                log("API 실패 → 구독 사용량으로", str(e)[:200])
        except ImportError:
            log("anthropic 패키지가 없어요 → 구독 사용량으로")
    with LOCK:
        if it is not None:
            it["engine"] = "구독 사용량"
    return ask_claude_cli(prompt, cwd, model, tools, timeout, it)


def ask_claude_cli(prompt, cwd, model, tools="Read,Glob,Grep", timeout=900, it=None):
    cmd = [claude_cmd(), "-p", "--model", model, "--output-format", "json"]
    if tools:
        cmd += ["--allowedTools", tools]
    code, out, err = run(cmd, cwd=str(cwd), timeout=timeout, stdin_text=prompt)
    res = None
    for line in reversed(out.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                res = json.loads(line)
                break
            except ValueError:
                pass
    if res is None:
        try:
            res = json.loads(out)
        except ValueError:
            res = {"result": out}
    add_cost(it, res.get("total_cost_usd") or res.get("cost_usd") or 0)
    text = (res.get("result") or "").strip()
    if code != 0 or res.get("is_error") or not text:
        raise RuntimeError("Claude 실행 실패: " + ((text or err or out).strip().splitlines() or ["?"])[-1][:200])
    return text


def vtt_to_text(raw):
    lines, last = [], ""
    for l in raw.splitlines():
        l = re.sub(r"<[^>]+>", "", l).strip()
        if not l or "-->" in l or l.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) or l.isdigit():
            continue
        if l != last:
            lines.append(l)
            last = l
    return "\n".join(lines)


def fetch_text(it, stem, outdir):
    """영상은 받지 않고 제목·설명·자막만 가져온다 (분류용, 사용량 적음)."""
    tdir = outdir / "자막"
    tdir.mkdir(parents=True, exist_ok=True)
    ytdlp("--skip-download", "--write-info-json", "--write-auto-subs", "--write-subs",
          "--sub-langs", "ko,ko-orig,en,en-orig", "--sub-format", "vtt",
          "-o", str(tdir / "src.%(ext)s"), it["url"], timeout=180)
    info = load_json(tdir / "src.info.json", {})
    if not info:
        code, out, err = ytdlp("--skip-download", "--dump-single-json", it["url"], timeout=120)
        try:
            info = json.loads(out) if code == 0 else {}
        except ValueError:
            info = {}
    subs = ""
    for f in sorted(tdir.glob("src*.vtt"), key=lambda p: (".ko" not in p.name, p.name)):
        subs = vtt_to_text(f.read_text(encoding="utf-8", errors="replace"))
        if subs:
            break
    with LOCK:
        for k, v in (("title", info.get("title")), ("author", info.get("uploader") or info.get("channel")),
                     ("duration", info.get("duration"))):
            if v and not it.get(k):
                it[k] = v
    return {"title": info.get("title") or it.get("title", ""), "desc": (info.get("description") or "")[:3000],
            "duration": info.get("duration") or it.get("duration") or 0, "subs": subs[:TEXT_LIMIT]}


GOALS_FILE = ROOT / "내_목표.md"
DEFAULT_GOALS = """# 내 목표 (Claude가 영상을 판단할 때 읽어요. 자유롭게 고치세요)
사용자는 Claude Code로 이것저것 만드는 사람이고, 아래 프로젝트가 모두 똑같이 중요해. 어느 하나를 낮게 보지 마.
1) 게임: 웹에서 바로 열리는 가벼운 캐주얼 게임을 Claude로 빠르게 만들기. 타격감·연출·레벨·UI·게임 아트 레퍼런스.
2) 릴스: 인스타 릴스·쇼츠 제작 (코드로 만드는 모션그래픽, ffmpeg, 나레이션, AI 영상).
3) 앱: 내가 만드는 앱의 기능·화면·애니메이션 아이디어.
4) 웹: 내 웹페이지·포트폴리오 디자인 (레이아웃, 인터랙션, 스크롤 연출, 타이포).
"""


def goals():
    if not GOALS_FILE.exists():
        GOALS_FILE.write_text(DEFAULT_GOALS, encoding="utf-8")
    return "\n".join(l for l in GOALS_FILE.read_text(encoding="utf-8-sig").splitlines() if not l.startswith("# "))


PURPOSES = ("게임", "릴스", "앱", "웹", "도구")
PURPOSE_HINT = {"게임": "사용자가 이 영상을 **게임** 용으로 저장했어. 게임에 어떻게 쓸지를 중심으로 판단해.",
                "릴스": "사용자가 이 영상을 **릴스 제작** 용으로 저장했어. 릴스에 어떻게 쓸지를 중심으로 판단해.",
                "앱": "사용자가 이 영상을 **앱 개발** 용으로 저장했어. 앱에 어떻게 쓸지를 중심으로 판단해.",
                "웹": "사용자가 이 영상을 **웹페이지 디자인** 용으로 저장했어. 웹페이지에 어떻게 쓸지를 중심으로 판단해.",
                "도구": "사용자가 이 영상을 **Claude 스킬·플러그인·MCP·깃허브 도구 수집** 용으로 저장했어. 종류는 도구로 보고, "
                        "영상에 나온 도구·저장소를 모두 찾아 각각 네 프로젝트 중 어디에 쓸지 판단해."}


def purpose_line(it):
    return PURPOSE_HINT.get(it.get("purpose") or "", "목적은 안 정해져 있어. 네 프로젝트 중 가장 잘 맞는 곳을 골라 판단해.")


TRIAGE = """너는 사용자의 레퍼런스 담당이야.
{GOALS}
아래는 사용자가 고른 영상의 제목·설명·자막이야. 영상 화면은 아직 안 봤어. 사용자는 이걸 보고
"편집·모션 배우기"(영상을 받아 화면을 분해해서 편집 스타일 평가) / "스킬 자세히"(영상 속 도구를 웹에서 확인) / "이걸로 충분" 중에 고를 거야.
고르기 쉽게 짧고 솔직하게 써. 설치는 남의 코드를 PC에 까는 일이라 깐깐하게.

첫 줄은 반드시 다음 중 하나로만 써:
종류: 도구   (Claude 스킬·플러그인·MCP·앱·AI 툴 같은 걸 소개하는 영상)
종류: 기법   (편집·모션그래픽·게임 연출·타격감·웹 디자인처럼 보고 배울 기법이 있는 영상)
종류: 둘다
종류: 기타   (네 프로젝트 어디에도 쓸 게 없을 때만)

그다음 한국어 마크다운으로, 해당 없는 칸은 빼고:
## 한눈에
- 한 줄: 무슨 영상인지
- 한 줄: 어느 프로젝트(게임/릴스/앱/웹)에 쓸 만한지
- 한 줄: 추천하는 다음 단계 (편집·모션 배우기 / 스킬 자세히 / 이걸로 충분) 와 이유

## 영상 속 도구·스킬   (종류가 도구·둘다일 때만)
- 이름: (설명에 링크가 있으면 그대로)
- 기능: 2~3줄
- 우리 프로젝트에서: 어디에 쓸 만한지 한 줄 (예: "게임 배경 아트", "포트폴리오 첫 화면 스크롤 연출"). 쓸 데가 애매하면 애매하다고.
- 설치판단: 추천 / 보류 / 불필요   ("추천"은 위 작업에 바로, 구체적으로 쓸 데가 있을 때만)

## 영상 편집·연출   (기타가 아니면 항상)
- 자막·설명으로 짐작한 편집·연출·디자인 느낌 한 줄 (화면은 안 봤다고 밝혀)
- 편집가치: 높음 / 보통 / 낮음

기타면 "## 한눈에"에 이유 한 줄만.
"""


def section(md, title):
    m = re.search(r"^##\s*" + re.escape(title) + r"[^\n]*\n(.*?)(?=^##\s|\Z)", md, re.S | re.M)
    return m.group(1).strip() if m else ""


def triage(it, meta, outdir, cfg):
    prompt = (TRIAGE.replace("{GOALS}", goals()) + "\n" + purpose_line(it) + f"\n\n주소: {it['url']}\n제목: {meta['title']}\n길이: {meta['duration']}초\n\n"
              f"[설명]\n{meta['desc']}\n\n[자막]\n{meta['subs'] or '(자막 없음)'}")
    out = ask_claude(prompt, outdir, cfg.get("triage_model") or "haiku", tools="", timeout=300, it=it)
    (outdir / "판정.md").write_text(out + "\n", encoding="utf-8")
    first = out.splitlines()[0] if out else ""
    kind = next((k for k in ("둘다", "도구", "기법", "기타") if k in first), "기법")
    m = re.search(r"(?:설치판단|판정)\**\s*[:：]\s*\**\s*(추천|보류|불필요)", out)
    if it.get("purpose") == "도구" and kind not in ("도구", "둘다"):
        kind = "도구"  # 도구 수집용이면 항상 스킬 조사 버튼이 뜨게
    elif it.get("purpose") and kind == "기타":
        kind = "기법"  # 사용자가 목적을 정해 저장했으면 버리지 않는다
    ev = re.search(r"편집가치\**\s*[:：]\s*\**\s*(높음|보통|낮음)", out)
    clean = lambda t: re.sub(r"\*\*|^\s*[-*]\s*", "", t, flags=re.M).strip()
    brief = clean(section(out, "한눈에"))[:400]
    note = re.search(r"우리 프로젝트에서\**\s*[:：]\s*(.+)", out)
    tname = re.search(r"이름\**\s*[:：]\s*(.+)", out)
    with LOCK:
        it["brief"] = brief
        it["tool_note"] = clean(note.group(1))[:200] if note and kind in ("도구", "둘다") else ""
        it["tool_name"] = clean(tname.group(1))[:120] if tname and kind in ("도구", "둘다") else ""
        it["edit_value"] = ev.group(1) if ev else ""
    return kind, (m.group(1) if m else "")


RULE_FILES = {"게임": ROOT / "게임_제안_규칙.md", "웹": ROOT / "웹_제안_규칙.md", "앱": ROOT / "앱_제안_규칙.md"}
STYLE_ASK = {
    "게임": "맨 앞에 \"## 스타일 평\" 칸을 만들어 2~3줄로 써: 연출·타격감·그래픽이 어떤 느낌인지, 뭐가 좋은지, 내 게임 목표(내_목표.md)에 어울리는지 솔직하게. ",
    "앱": "맨 앞에 \"## 스타일 평\" 칸을 만들어 2~3줄로 써: 화면 구성·인터랙션·애니메이션이 어떤 느낌인지, 뭐가 좋은지, 내 앱에 어울리는지 솔직하게. ",
    "웹": "맨 앞에 \"## 스타일 평\" 칸을 만들어 2~3줄로 써: 레이아웃·타이포·인터랙션이 어떤 느낌인지, 뭐가 좋은지, 사용자 포트폴리오에 어울리는지 솔직하게. ",
}


def proposal_prompt(it, transcript=""):
    pur = it.get("purpose") or ""
    rf = RULE_FILES.get(pur, RULES)
    rules = rf.read_text(encoding="utf-8") if rf.exists() else ""
    if transcript:
        head = ("이 영상은 길어서 프레임 분해 없이 자막만 줄게. 자막으로 알 수 있는 기법만 써.\n\n[자막]\n" + transcript + "\n\n")
    else:
        head = ("레퍼런스 영상 하나를 rea-video로 분해한 결과를 보고 써. 위에 VIDEO.md 같은 글과 스토리보드 그림이 붙어 있으면 그걸 근거로 쓰고, "
                "붙은 게 없으면 이 폴더에서 직접 읽어: 먼저 VIDEO.md를 읽고, "
                "필요하면 video/timeline.md, video/rhythm.md, video/content.md, video/packaging.md와 storyboard.jpg를 봐. "
                "프레임 이미지는 꼭 필요한 것만 최대 6장까지만 열어.\n\n")
    return (head + f"영상 주소: {it['url']}\n제목: {it.get('title','')}\n올린 사람: {it.get('author','')}\n\n"
            + (goals() + "\n" + purpose_line(it) + "\n\n" if pur in RULE_FILES else "")
            + STYLE_ASK.get(pur, "맨 앞에 \"## 편집 스타일 평\" 칸을 만들어 2~3줄로 써: 그래픽·자막·전환·리듬이 어떤 느낌인지, "
                            "뭐가 좋은지, 내 릴스에 어울리는지 솔직하게 (\"이런 느낌 괜찮네요\" 또는 \"우리랑은 안 맞아요\"). ")
            + "그다음 아래 규칙에 맞춰 한국어 마크다운으로만 답해. 파일은 만들지 말고 답만 출력해.\n\n" + rules)


INSTALL_PREP = """아래는 레퍼런스 영상에 대한 1차 메모야 (자막만 보고 쓴 거라 틀릴 수 있어).
영상이 도구·스킬을 직접 소개하면 그걸 확인하고, 아니면 이 영상의 기법(편집·모션·게임연출·웹 등)을 우리가 따라 만들 때 실제로 도움 될 Claude 스킬·MCP·깃허브 저장소를 찾아줘. 최대 3개, 정말 쓸 만한 것만.
WebSearch·WebFetch로 공식 저장소나 공식 페이지를 직접 찾아서 확인해. 절대 설치하거나 명령을 실행하지 마. 조사만 해.
비슷한 이름의 가짜·복제 저장소에 주의하고, 영상 설명이나 고정 댓글 링크와 실제 저장소가 같은지 확인해.
사용자 상황: Windows PC, Claude Code 사용. 사용자 목표:
{GOALS}

한국어 마크다운으로만, 짧게. 도구가 여러 개면 도구마다 "## 1. 이름", "## 2. 이름" 제목을 달고 아래 소제목은 ###로 (도구가 하나여도 "## 1. 이름"으로 시작):
## 확인된 출처
- 주소, 만든 사람, 별 수, 마지막 업데이트, 라이선스 (못 찾으면 못 찾았다고)
## 이게 하는 일
- 실제 README 기준 3~5줄
## 우리 프로젝트에 쓸 곳
- 구체적으로 1~3개, 없으면 없다고
## 설치 방법 (Windows · Claude Code)
- 공식 문서에 나온 명령 그대로
## 주의할 점
- 권한, 외부로 보내는 데이터, 유료 여부, 신뢰도
## 결론
- 설치판단: **추천** / **보류** / **불필요** 중 하나를 굵게 + 한 줄 이유
"""


def install_prep(it):
    cfg = load_cfg()
    outdir = OUT / safe_name(it["id"])
    outdir.mkdir(parents=True, exist_ok=True)
    set_job(it, "installing", error="")
    memo = (outdir / "판정.md").read_text(encoding="utf-8") if (outdir / "판정.md").exists() else ""
    desc = ""
    info = load_json(outdir / "자막" / "src.info.json", {})
    if info:
        desc = (info.get("description") or "")[:3000]
    prompt = (INSTALL_PREP.replace("{GOALS}", goals()) + "\n" + purpose_line(it) + f"\n\n영상 주소: {it.get('url','')}\n제목: {it.get('title','')}\n올린 사람: {it.get('author','')}\n\n"
              f"[1차 메모]\n{memo}\n\n[영상 설명]\n{desc or '(없음)'}")
    out = ask_claude(prompt, outdir, cfg.get("proposal_model") or "sonnet", tools="WebSearch,WebFetch",
                     timeout=900, it=it)
    (outdir / "설치준비.md").write_text(out + "\n", encoding="utf-8")
    m = re.search(r"설치판단\**\s*[:：]\s*\**\s*(추천|보류|불필요)", out)
    with LOCK:
        it["out"] = str(outdir)
        if m:
            it["install"] = m.group(1)
        it["did_install_prep"] = True
    set_job(it, "done", error="", done_at=now())
    log("스킬 조사 완료", it["id"])
    TOOL_WAKE.set()


def learn_one(it):
    cfg = load_cfg()
    stem = safe_name(it["id"])
    outdir = OUT / stem
    outdir.mkdir(parents=True, exist_ok=True)
    pmodel = cfg.get("proposal_model") or "sonnet"
    # 0) 자막만 보고 분류 (도구 소개 vs 영상 기법)
    meta = {"duration": it.get("duration") or 0, "subs": ""}
    want_style = it.get("job") == "queued_style"
    kind = it.get("kind") or ""
    if not kind:
        if it.get("url"):
            set_job(it, "reading", error="")
            meta = fetch_text(it, stem, outdir)
            if not meta["subs"].strip() and len(meta["desc"].strip()) < 40:
                # 읽을 글이 없으면 Claude를 부르지 않는다 (비용 0). 화면을 봐야 알 수 있음.
                kind, install = ("도구" if it.get("purpose") == "도구" else "기법"), ""
                with LOCK:
                    it["brief"] = "자막·설명이 거의 없어서 글로는 판단이 안 돼요. 화면을 봐야 알 수 있어요."
                    it["edit_value"] = ""
                (outdir / "판정.md").write_text("종류: 기법\n\n## 한눈에\n- " + it["brief"] + "\n", encoding="utf-8")
            else:
                kind, install = triage(it, meta, outdir, cfg)
        else:
            kind, install = "기법", ""
        with LOCK:
            it["kind"] = kind
            it["install"] = install
        persist()
    if not want_style:  # 직접 고른 카드라 기타여도 닫지 않고 물어본다
        set_job(it, "ask", error="")
        log("선택 대기", it["id"], kind)
        return
    # 긴 영상은 자막만으로 기법 제안
    long_video = it["src"] == "youtube" and (meta.get("duration") or it.get("duration") or 0) > LONG_SECONDS \
        and not it.get("video")
    if long_video:
        set_job(it, "proposing")
        if not meta.get("subs"):
            meta = fetch_text(it, stem, outdir)
        out = ask_claude(proposal_prompt(it, meta["subs"] or "(자막 없음)"), outdir, pmodel, tools="", it=it)
        (outdir / "제안.md").write_text(out + "\n", encoding="utf-8")
        with LOCK:
            it["out"] = str(outdir)
            it["did_style"] = True
        set_job(it, "done", error="", done_at=now())
        return
    # 1) 다운로드
    video = Path(it["video"]) if it.get("video") and Path(it["video"]).exists() else find_video(stem)
    if not video:
        if not it.get("url"):
            set_job(it, "error", error="영상 파일이 없어요. 카드에 영상 파일을 끌어다 놓아 주세요.")
            return
        set_job(it, "downloading", error="")
        code, out, err = ytdlp("-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
                               "--merge-output-format", "mp4", "-o", str(VIDEOS / (stem + ".%(ext)s")), it["url"])
        video = find_video(stem)
        if code != 0 or not video:
            msg = (err.strip().splitlines() or ["다운로드 실패"])[-1]
            if it["src"] == "instagram":
                msg = "인스타가 다운로드를 막았어요. 화면녹화 파일을 이 카드에 끌어다 놓아 주세요. (" + msg[:120] + ")"
            set_job(it, "error", error=msg)
            return
        with LOCK:
            it["video"] = str(video)
    # 2) 분해
    set_job(it, "analyzing", error="")
    ensure_path()
    ddir = outdir / "분해"
    if ddir.exists() and not (ddir / "VIDEO.md").exists():
        shutil.rmtree(ddir, ignore_errors=True)
    if not (ddir / "VIDEO.md").exists():
        rea = shutil.which("rea-video") or "rea-video"
        code, out, err = run([rea, "decompose", str(video), "-o", str(ddir), "--lang", "en", "--no-vlm",
                              "--ocr-lang", cfg.get("ocr_lang") or "ko"], timeout=3600)
        if code != 0 or not (ddir / "VIDEO.md").exists():
            set_job(it, "error", error="rea-video 분해 실패: " + ((err or out).strip().splitlines() or ["?"])[-1][:200])
            (outdir / "분해_오류.txt").write_text(out + "\n\n" + err, encoding="utf-8")
            return
    with LOCK:
        it["out"] = str(outdir)
    # 3) 제안
    if cfg.get("claude_proposal"):
        set_job(it, "proposing")
        out = ask_claude(proposal_prompt(it), ddir, pmodel, it=it, files_dir=ddir)
        (outdir / "제안.md").write_text(out + "\n", encoding="utf-8")
    with LOCK:
        it["did_style"] = True
    set_job(it, "done", error="", done_at=now())
    log("완료", it["id"])


RUNNING_STYLE = ("downloading", "analyzing", "proposing")


# ---------------------------------------------------------------- 설치 후보 (스킬·깃허브)
TOOLS_DIR = ROOT / "설치한 도구"
TOOL_WAKE = threading.Event()
KNOWN_INSTALLED = {"yt-dlp": "보드가 영상 받을 때 이미 쓰는 중 (pip)", "ffmpeg": "이미 설치됨 (winget Gyan.FFmpeg)",
                   "rea-video": "이미 쓰는 중"}
TOOL_ALLOWED = [r"(py -3 -m |python -m )?pip install ", r"pipx install ", r"uv tool install ", r"npm (install|i) -g ",
                r"npx (-y |--yes )?skills add ", r"winget install ", r"git clone https://github\.com/",
                r"claude mcp add ", r"claude plugin (marketplace add|install) "]
TOOL_BAD = re.compile(r"[|;<>`]|&&|\$\(|\b(iex|irm|curl|wget|invoke-\w+|remove-item|rm|del|rmdir|sudo|runas|"
                      r"set-executionpolicy|start-process)\b|\.ps1\b|\.sh\b|\.bat\b|\.cmd\b", re.I)
TOOL_PLAN = """너는 설치 담당 조수야. 아래 도구를 사용자 Windows PC(일반 사용자 권한, PowerShell)에 설치하는 방법을 공식 저장소에서 직접 확인해.
WebFetch로 저장소 README와 README가 가리키는 공식 설치 문서를 읽어. 절대 아무것도 실행하지 마. 조사만 해.
비슷한 이름의 가짜·복제·포크 저장소에 주의해. 만든 사람·조직이 공식인지 판단해.
규칙:
- 명령은 공식 문서에 나온 것만. steps에는 이 종류만 넣어: pip install / python -m pip install / pipx install / uv tool install / npm install -g / npx skills add / winget install / git clone https://github.com/... / claude mcp add / claude plugin marketplace add / claude plugin install.
- Claude Code 안의 슬래시 명령(/plugin marketplace add X, /plugin install Y)은 같은 뜻의 CLI(claude plugin marketplace add X, claude plugin install Y)로 바꿔.
- 스킬은 가능하면 사용자 전역(~/.claude/skills, npx skills add ... -g -a claude-code) 으로.
- 파이프(|), 스크립트 내려받아 실행(curl, irm, iex, install.sh, .ps1), 관리자 권한, 삭제, 설정 파일 직접 수정은 steps에 넣지 마. 그런 게 필요하면 manual에 사람이 할 일로 적어. "Claude에게 이 문서 보고 설치해 달라고 하기" 식이면 그 문서를 직접 읽고 실제 명령으로 풀어.
- 이미 깔린 것: Python 3.12(pip), Node.js(npm, npx), git, winget, ffmpeg, yt-dlp, Claude Code CLI. 다시 깔지 마.
- 명령 하나당 한 줄. why는 한국어로 짧게.
JSON만 출력해 (코드블록·설명 없이):
{"repo":"공식 저장소 주소","repo_ok":true,"repo_note":"공식이라고 본 근거 한 줄","steps":[{"cmd":"...","why":"..."}],"manual":["사람이 직접 할 일"],"after":"설치 후 쓰는 법 한 줄","warn":"주의할 점 한 줄 (유료 키, 외부 전송, 라이선스 등)"}
"""


def tool_key(name, repo):
    m = re.search(r"github\.com/([\w.-]+/[\w.-]+)", repo or "")
    if m:
        k = m.group(1).lower()
        return k[:-4] if k.endswith(".git") else k
    return re.sub(r"[^\w가-힣]+", "-", (name or "").lower()).strip("-")


def parse_install_md(text, it):
    text = text.split("\n---\n**요약")[0]
    secs = re.split(r"(?m)^##\s+\d+\.\s+(.+)$", text)
    pairs = list(zip(secs[1::2], secs[2::2])) if len(secs) >= 3 else [(it.get("tool_name") or "", text)]
    out = []
    for name, body in pairs:
        body = body.split("\n---")[0]
        rm = re.search(r"https?://github\.com/[\w.-]+/[\w.-]+", body)
        repo = rm.group(0).rstrip(".") if rm else ""
        name = re.sub(r"[*`#]", "", name).strip() or (repo.rsplit("/", 1)[-1] if repo else "")
        if not name:
            continue
        concl = body.split("결론")[-1] if "결론" in body else body
        m = re.search(r"\*\*\s*(추천|보류|불필요)\s*\*\*", concl)
        verdict = m.group(1) if m else ""
        if not verdict and len(pairs) == 1 and it.get("install") in ("추천", "보류", "불필요"):
            verdict = it["install"]
        if not verdict:
            m = re.search(r"(추천|보류|불필요)", concl)
            verdict = m.group(1) if m else "검토"

        def sub(title):
            mm = re.search(r"(?ms)^#+\s*" + title + r"[^\n]*\n(.*?)(?=^#|\Z)", body)
            if not mm:
                return ""
            lines = [re.sub(r"^[-*\d.)\s]+", "", ln).strip() for ln in mm.group(1).splitlines()
                     if ln.strip() and not ln.strip().startswith("```")]
            return re.sub(r"\*\*", "", " ".join(lines))[:280]

        out.append(dict(name=name, repo=repo, what=sub("이게 하는 일"), use=sub("우리 프로젝트에 쓸 곳"),
                        verdict=verdict, reason=sub("결론")[:200]))
    return out


def sync_tools():
    """스킬 자세히 보기 결과(설치준비.md)에서 도구를 모아 설치 후보 목록을 만든다. 상태는 건드리지 않음."""
    with LOCK:
        tools = state().setdefault("tools", {})
        items = list(state()["items"].values())
    for it in items:
        f = OUT / safe_name(it["id"]) / "설치준비.md"
        if not f.exists():
            continue
        try:
            found = parse_install_md(f.read_text(encoding="utf-8"), it)
        except Exception:
            log("설치 후보 읽기 오류", it["id"], traceback.format_exc()[-400:])
            continue
        with LOCK:
            for d in found:
                k = tool_key(d["name"], d["repo"])
                if k not in tools and d.get("verdict") != "추천":
                    continue
                t = tools.get(k) or {"key": k, "status": "후보", "added": now(), "sources": []}
                for fld in ("name", "repo", "what", "use", "verdict", "reason"):
                    if d.get(fld):
                        t[fld] = d[fld]
                if not any(s.get("id") == it["id"] for s in t["sources"]):
                    t["sources"].append({"id": it["id"], "title": (it.get("title") or "")[:60]})
                nm = (t.get("name") or "").lower()
                for kn, note in KNOWN_INSTALLED.items():
                    if (nm == kn or k.endswith("/" + kn)) and t["status"] == "후보":
                        t.update(status="설치됨", note=note)
                tools[k] = t
    persist()


def github_check(repo):
    m = re.search(r"github\.com/([\w.-]+)/([\w.-]+)", repo or "")
    if not m:
        return {}
    name = m.group(2)[:-4] if m.group(2).endswith(".git") else m.group(2)
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{m.group(1)}/{name}",
                                     headers={"User-Agent": "ref-board", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            j = json.loads(r.read().decode("utf-8"))
        return {"full_name": j.get("full_name"), "stars": j.get("stargazers_count"), "archived": j.get("archived"),
                "fork": j.get("fork"), "license": (j.get("license") or {}).get("spdx_id"),
                "pushed": (j.get("pushed_at") or "")[:10], "url": j.get("html_url")}
    except Exception as e:
        return {"error": str(e)[:120]}


def normalize_cmd(cmd):
    c = cmd.strip()
    if c.startswith("/plugin "):
        c = "claude " + c[1:]
    if c.lower().startswith("winget install") and "--accept-package-agreements" not in c:
        c += " --accept-source-agreements --accept-package-agreements --disable-interactivity"
    return c


def cmd_ok(c):
    return (not TOOL_BAD.search(c)) and any(re.match(p, c, re.I) for p in TOOL_ALLOWED)


def tool_plan(t):
    cfg = load_cfg()
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    gh = github_check(t.get("repo"))
    prompt = (TOOL_PLAN + f"\n\n도구 이름: {t.get('name')}\n알려진 저장소: {t.get('repo') or '(모름, 직접 찾아)'}\n"
              f"하는 일: {t.get('what','')}\n우리가 쓸 곳: {t.get('use','')}\n깃허브 API 확인: {json.dumps(gh, ensure_ascii=False)}")
    out = ask_claude(prompt, TOOLS_DIR, cfg.get("proposal_model") or "sonnet", tools="WebSearch,WebFetch", timeout=600, it=t)
    try:
        plan = json.loads(out[out.index("{"): out.rindex("}") + 1])
    except Exception:
        raise RuntimeError("설치 방법을 정리하지 못했어요: " + out[:160])
    steps, manual = [], [str(x) for x in (plan.get("manual") or []) if x]
    for s in plan.get("steps") or []:
        c = normalize_cmd(str(s.get("cmd") or ""))
        if not c:
            continue
        if cmd_ok(c):
            steps.append({"cmd": c, "why": str(s.get("why") or "")[:160]})
        else:
            manual.append(f"(보드가 안전 규칙상 직접 실행 안 함) {c}")
    if plan.get("repo") and plan.get("repo") != t.get("repo"):
        gh2 = github_check(plan["repo"])
        if gh2.get("full_name"):
            gh = gh2
    with LOCK:
        t["plan"] = {"id": secrets.token_hex(4), "repo": plan.get("repo") or t.get("repo"), "repo_ok": bool(plan.get("repo_ok")),
                     "repo_note": str(plan.get("repo_note") or "")[:200], "steps": steps, "manual": manual[:8],
                     "after": str(plan.get("after") or "")[:200], "warn": str(plan.get("warn") or "")[:240], "gh": gh,
                     "at": now()}
        t["status"] = "확인됨"
        t["error"] = ""
    persist()
    log("설치 방법 확인", t["key"], len(steps), "단계")


def tool_install(t):
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    logdir = TOOLS_DIR / "_기록"
    logdir.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + env.get("PATH", "")
    env["npm_config_yes"] = "true"
    lines = []
    plan = t.get("plan") or {}
    for i, s in enumerate(plan.get("steps") or [], 1):
        c = s["cmd"]
        if not cmd_ok(c):
            raise RuntimeError("안전 규칙에 안 맞는 명령이라 멈췄어요: " + c[:120])
        with LOCK:
            t["step"] = f"{i}/{len(plan['steps'])} {c[:80]}"
        persist()
        log("설치 실행:", c[:200])
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", c], cwd=str(TOOLS_DIR),
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, env=env)
        outp = (p.stdout or "") + (p.stderr or "")
        lines.append(f"$ {c}\n(종료 코드 {p.returncode})\n{outp[-4000:]}\n")
        (logdir / (safe_name(t["key"]) + ".log")).write_text("\n".join(lines), encoding="utf-8")
        already = re.search(r"already exists|already installed|이미 설치|Found an existing package|No newer package", outp, re.I)
        if p.returncode != 0 and not already:
            raise RuntimeError(f"{i}단계에서 멈췄어요 ({c[:60]}): " + (outp.strip().splitlines() or ["?"])[-1][:200])
    with LOCK:
        t.update(status="설치됨", installed_at=now(), step="", error="",
                 log_tail="\n".join(lines)[-1500:], note=plan.get("after") or "")
    persist()
    log("설치 완료", t["key"])


def tool_loop():
    with LOCK:
        for t in state().setdefault("tools", {}).values():
            if t.get("status") == "확인중":
                t["queued"] = "plan"
            if t.get("status") == "설치중":
                t.update(status="실패", error="PC 보드가 다시 켜져서 설치가 중간에 멈췄어요. 다시 눌러 주세요.", queued="")
    persist()
    try:
        sync_tools()
    except Exception:
        log("설치 후보 정리 오류", traceback.format_exc()[-600:])
    while True:
        TOOL_WAKE.wait(20)
        TOOL_WAKE.clear()
        try:
            sync_tools()
            write_tool_list()
            auto_archive()
            with LOCK:
                todo = [t for t in state()["tools"].values() if t.get("queued")]
                todo.sort(key=lambda x: x.get("asked_at", 0))
                t = todo[0] if todo else None
            if not t:
                continue
            what = t["queued"]
            try:
                if what == "plan":
                    tool_plan(t)
                else:
                    tool_install(t)
            except Exception as e:
                log("설치 후보 오류", t.get("key"), traceback.format_exc()[-800:])
                with LOCK:
                    t.update(status="실패" if what == "install" else "후보", error=str(e)[:300], step="")
            with LOCK:
                t["queued"] = ""
            persist()
            TOOL_WAKE.set()
        except Exception:
            log("설치 루프 오류", traceback.format_exc()[-800:])


# ---------------------------------------------------------------- 다 본 카드 정리 · 설치후보.md
ARCHIVE_SEEN_DAYS = 2      # 결과를 열어 본 뒤 이틀 지나면 보관함으로
ARCHIVE_ENOUGH_DAYS = 1    # "이걸로 충분"을 누르고 하루 지나면
ARCHIVE_PASS_DAYS = 7      # 패스 칸에 일주일 있으면


ARCHIVE_IDLE_SEC = 300


def auto_archive():
    t = now()
    changed = False
    with LOCK:
        tools = state().get("tools", {})
        for it in state()["items"].values():
            if it.get("status") == "archive" or it.get("job") not in ("done", "ask", "", None):
                continue
            if it.get("keep"):
                continue
            reason = ""
            seen = it.get("seen_at") or 0
            mine = [tt for tt in tools.values() if any(s.get("id") == it["id"] for s in tt.get("sources", []))]
            farm = it.get("farm_at")
            if not it.get("did_style") and it.get("job") in ("ask", "done") and farm and t - farm > ARCHIVE_IDLE_SEC:
                reason = "파밍 후 5분 동안 영상 배우기를 안 눌러서 정리"
            elif it.get("did_style") and seen and t - seen > 600:
                reason = "배울 거 다 배움"
            elif it.get("status") == "pass" and t - (it.get("moved") or it.get("added") or t) > ARCHIVE_PASS_DAYS * 86400:
                reason = "패스한 지 일주일"
            elif it.get("job") == "done" and it.get("enough") and t - (it.get("done_at") or t) > ARCHIVE_ENOUGH_DAYS * 86400:
                reason = "이걸로 충분"
            elif seen and mine and all(tt.get("status") in ("설치됨", "패스") for tt in mine):
                reason = "도구를 다 정리함"
            elif seen and t - seen > ARCHIVE_SEEN_DAYS * 86400:
                reason = "결과를 본 지 이틀"
            if reason:
                it.update(prev_status=it.get("status"), status="archive", archived_at=t, archived_reason=reason)
                changed = True
    if changed:
        persist()


def write_tool_list():
    with LOCK:
        tools = list(state().get("tools", {}).values())
    order = {"추천": 0, "검토": 1, "보류": 2, "불필요": 3}
    lines = ["# 설치 후보 (레퍼런스 보드가 자동으로 씀)", "",
             "작업 지시를 받으면 이 목록에서 이번 작업에 맞는 \"후보\"를 찾아 \"이 스킬 필요해요, 깔까요?\"라고 먼저 묻는다. 묻지 않고 설치하지 않는다.", ""]
    for st in ("후보", "확인됨", "실패", "설치됨", "패스"):
        group = sorted([x for x in tools if (x.get("status") or "후보") == st and (st != "후보" or x.get("verdict") == "추천")], key=lambda x: (order.get(x.get("verdict"), 1), x.get("name", "")))
        if not group:
            continue
        lines.append(f"## {st} ({len(group)})")
        for x in group:
            lines.append(f"- **{x.get('name')}** [{x.get('verdict','')}] {x.get('repo','')} · key `{x.get('key')}`")
            if x.get("what"):
                lines.append(f"  - 하는 일: {x['what'][:160]}")
            if x.get("use"):
                lines.append(f"  - 우리한테: {x['use'][:160]}")
        lines.append("")
    body = "\n".join(lines)
    f = ROOT / "설치후보.md"
    if not f.exists() or f.read_text(encoding="utf-8") != body:
        f.write_text(body, encoding="utf-8")


def learn_loop():
    with LOCK:  # 껐다 켜면 하던 일을 처음부터 다시
        for it in state()["items"].values():
            if it.get("job") == "reading":
                it["job"] = ""
            elif it.get("job") in RUNNING_STYLE:
                it["job"] = "queued_style"
            elif it.get("job") == "installing":
                it["job"] = "queued_install"
            elif it.get("job") == "done" and it.get("brief") and not (it.get("did_style") or it.get("did_install_prep") or it.get("enough")):
                it["job"] = "ask"
    persist()
    while True:
        WAKE.wait(15)
        WAKE.clear()
        try:
            cfg = load_cfg()
            with LOCK:
                items = list(state()["items"].values())
                # 1) 사용자가 버튼으로 고른 일 먼저 (하루 한도 없음, 누른 것만)
                acts = [x for x in items if x.get("job") in ("queued_style", "queued_install")]
                acts.sort(key=lambda x: x.get("asked_at", 0))
                it = acts[0] if acts else None
                # 2) 새로 들어온 카드는 1차 판정만 (하루 한도 안에서)
                if not it:
                    ll = state()["learn_log"]
                    if ll.get(today(), 0) < cfg["max_learn_per_day"]:
                        todo = [x for x in items if x["status"] == "learn" and not x.get("job")]
                        todo.sort(key=lambda x: x.get("moved", 0))
                        it = todo[0] if todo else None
                        if it:
                            ll[today()] = ll.get(today(), 0) + 1
            if it:
                try:
                    if it.get("job") == "queued_install":
                        install_prep(it)
                    else:
                        learn_one(it)
                except Exception as e:
                    log("배우기 오류", traceback.format_exc()[-1500:])
                    set_job(it, "error", error=str(e)[:200])
                WAKE.set()
        except Exception:
            log("작업 루프 오류", traceback.format_exc()[-800:])


def youtube_loop():
    while True:
        try:
            msg = sync_youtube()
            log(msg)
        except Exception:
            log("유튜브 동기화 오류", traceback.format_exc()[-800:])
        time.sleep(max(5, load_cfg()["youtube_sync_minutes"]) * 60)


# ---------------------------------------------------------------- 협업 후보 (인플루언서)
# 인스타 프로필 링크(또는 목적 '협업'으로 보낸 게시물 링크)는 영상 판정을 돌리지 않고 여기로 온다.
# 로그인 없이 공개 프로필만 천천히 읽는다 (기본 90초에 1명). 좋아요·팔로우·DM은 절대 하지 않는다.
COLLAB_STAGES = ("후보", "연락함", "답장", "수락", "게시", "패스")
IG_PROFILE_RE = re.compile(r"instagram\.com/(?:_u/)?([A-Za-z0-9_.]{1,30})/?(?:[?#]|$)")
IG_RESERVED = {"p", "reel", "reels", "tv", "explore", "stories", "accounts", "direct", "about", "developer", "legal", "web"}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
WATCH_RE = re.compile(r"애플\s*워치|apple\s*watch|applewatch|애플워치", re.I)
COLLAB_FILE = ROOT / "협업_후보.md"
COLLAB_IMPORT = ROOT / "협업_가져오기.json"   # Claude가 찾은 후보(유튜브 등)를 여기 넣으면 보드가 카드로 만든다
COLLAB_WAKE = threading.Event()


def collabs():
    return state().setdefault("collabs", {})


def collab_target(url, purpose=""):
    """협업 카드로 보낼 링크면 (key, info) 를, 아니면 None."""
    url = (url or "").strip()
    m = IG_PROFILE_RE.search(url)
    if m and m.group(1).lower() not in IG_RESERVED:
        h = m.group(1).lower()
        return h, {"handle": h, "url": f"https://www.instagram.com/{h}/"}
    if purpose == "협업":
        info = classify(url)
        if info and info["src"] == "instagram":
            return "post:" + info["id"][3:], {"handle": "", "url": info["url"], "post_url": info["url"]}
    return None


def add_collab(key, info, origin="share"):
    with LOCK:
        cs = collabs()
        if key in cs:
            return False
        c = {"key": key, "handle": "", "url": "", "stage": "후보", "added": now(), "origin": origin,
             "fetched": 0, "error": "", "note": "", "name": "", "bio": "", "followers": 0, "posts": 0,
             "emails": [], "avg_likes": 0, "avg_views": 0, "er": 0, "posts_30d": 0, "watch": False,
             "private": False, "thumb": "", "score": 0, "stage_at": now()}
        c.update(info)
        cs[key] = c
    persist()
    COLLAB_WAKE.set()
    return True


def ig_profile(handle):
    req = urllib.request.Request(
        f"https://www.instagram.com/api/v1/users/web_profile_info/?username={handle}",
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                 "X-IG-App-ID": "936619743392459", "Accept": "*/*", "Referer": f"https://www.instagram.com/{handle}/"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.loads(r.read().decode("utf-8"))
    u = (d.get("data") or {}).get("user")
    if not u:
        raise RuntimeError("프로필을 찾지 못했어요")
    edges = [e.get("node", {}) for e in (u.get("edge_owner_to_timeline_media") or {}).get("edges", [])]
    likes = [(n.get("edge_liked_by") or n.get("edge_media_preview_like") or {}).get("count", 0) for n in edges]
    views = [n.get("video_view_count") or 0 for n in edges if n.get("is_video")]
    caps = " ".join(((n.get("edge_media_to_caption") or {}).get("edges") or [{}])[0].get("node", {}).get("text", "") for n in edges)
    recent = sum(1 for n in edges if now() - (n.get("taken_at_timestamp") or 0) < 30 * 86400)
    bio = u.get("biography") or ""
    emails = sorted({e.lower() for e in EMAIL_RE.findall(bio + " " + (u.get("business_email") or ""))})
    followers = (u.get("edge_followed_by") or {}).get("count", 0)
    avg_likes = round(sum(likes) / len(likes)) if likes else 0
    pic = u.get("profile_pic_url_hd") or u.get("profile_pic_url") or ""
    thumb = ""
    if pic:
        try:
            dest = THUMBS / ("collab_" + re.sub(r"[^a-z0-9_.]", "_", handle) + ".jpg")
            with urllib.request.urlopen(urllib.request.Request(pic, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as r:
                dest.write_bytes(r.read())
            thumb = "thumb/" + dest.name
        except Exception:
            pass
    return {"name": u.get("full_name") or "", "bio": bio, "followers": followers,
            "posts": (u.get("edge_owner_to_timeline_media") or {}).get("count", 0),
            "emails": emails, "avg_likes": avg_likes, "avg_views": round(sum(views) / len(views)) if views else 0,
            "er": round(avg_likes / followers * 100, 1) if followers else 0, "posts_30d": recent,
            "watch": bool(WATCH_RE.search(bio + " " + caps)), "private": bool(u.get("is_private")),
            "category": u.get("category_name") or "", "ext_url": u.get("external_url") or "", "thumb": thumb}


def collab_score(c):
    """10점 만점 대략 점수. 사람이 최종 판단한다."""
    if c.get("private"):
        return 0
    f, s = c.get("followers", 0), 0
    if c.get("platform") == "youtube":
        s += 3 if 1000 <= f <= 50000 else 1 if f < 1000 else 2
        ratio = (c.get("avg_views", 0) / f) if f else 0
        s += 2 if ratio >= 0.3 else 1 if ratio >= 0.1 else 0
        s += 2 if c.get("posts_30d", 0) >= 4 else 1 if c.get("posts_30d", 0) >= 1 else 0
        s += 2 if c.get("watch") else 0
        s += 1 if c.get("emails") else 0
        return s
    s += 3 if 1000 <= f <= 10000 else 2 if 10000 < f <= 30000 else 1 if 500 <= f < 1000 else 0
    er = c.get("er", 0)
    s += 2 if er >= 3 else 1 if er >= 1 else 0
    s += 2 if c.get("posts_30d", 0) >= 8 else 1 if c.get("posts_30d", 0) >= 3 else 0
    s += 2 if c.get("watch") else 0
    s += 1 if c.get("emails") else 0
    return s


def write_collab_list():
    with LOCK:
        cs = sorted(collabs().values(), key=lambda c: (COLLAB_STAGES.index(c.get("stage", "후보")) if c.get("stage") in COLLAB_STAGES else 0, -c.get("score", 0)))
    lines = ["# 협업 후보 (레퍼런스 보드가 자동으로 씀)", "", "| 단계 | 계정 | 팔로워 | 평균 좋아요 | 참여율% | 30일 게시 | 워치 | 이메일 | 점수 | 메모 |", "|---|---|---|---|---|---|---|---|---|---|"]
    for c in cs:
        lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            c.get("stage", ""), ("▶ " if c.get("platform") == "youtube" else "") + ("" if (c.get("handle") or "").startswith("@") else "@") + (c.get("handle") or c["key"]), c.get("followers", 0), c.get("avg_likes", 0), c.get("er", 0),
            c.get("posts_30d", 0), "O" if c.get("watch") else "", ", ".join(c.get("emails", [])), c.get("score", 0),
            (c.get("note") or "").replace("|", "/").replace("\n", " ")))
    body = "\n".join(lines) + "\n"
    if not COLLAB_FILE.exists() or COLLAB_FILE.read_text(encoding="utf-8") != body:
        COLLAB_FILE.write_text(body, encoding="utf-8")


def import_collabs():
    if not COLLAB_IMPORT.exists():
        return
    try:
        rows = json.loads(COLLAB_IMPORT.read_text(encoding="utf-8-sig"))
    except Exception as e:
        log("협업 가져오기 파일을 못 읽음", e)
        return
    n = 0
    for r in rows if isinstance(rows, list) else []:
        key = str(r.get("key") or "").strip()
        if not key:
            continue
        r = {k: v for k, v in r.items() if k in ("key", "platform", "handle", "url", "name", "bio", "followers", "avg_views", "avg_likes",
                                                  "posts_30d", "emails", "watch", "note", "category", "ext_url", "er")}
        r.setdefault("fetched", now())
        if add_collab(key, r, origin="claude"):
            with LOCK:
                c = collabs()[key]
                c["score"] = collab_score(c)
            n += 1
    COLLAB_IMPORT.replace(COLLAB_IMPORT.with_name(f"협업_가져오기_{datetime.now():%Y%m%d_%H%M%S}.done.json"))
    persist()
    write_collab_list()
    log(f"협업 후보 {n}개 가져옴")


def collab_loop():
    blocked_until = 0
    while True:
        COLLAB_WAKE.wait(30)
        COLLAB_WAKE.clear()
        try:
            import_collabs()
            cfg = load_cfg()
            if now() < blocked_until:
                continue
            with LOCK:
                log_ = state().setdefault("collab_log", {})
                if log_.get(today(), 0) >= int(cfg.get("collab_per_day", 60)):
                    continue
                todo = [c for c in collabs().values() if not c.get("fetched") and not c.get("error")]
                todo.sort(key=lambda c: c.get("added", 0))
                c = todo[0] if todo else None
            if not c:
                write_collab_list()
                continue
            try:
                if not c.get("handle") and c.get("post_url"):
                    code, out, err = ytdlp("--dump-single-json", "--skip-download", c["post_url"], timeout=120)
                    if code != 0:
                        raise RuntimeError("게시물에서 계정을 못 찾았어요")
                    d = json.loads(out)
                    h = (d.get("channel") or d.get("uploader_id") or "").lower()
                    if not h or h.isdigit():
                        raise RuntimeError("게시물에서 계정을 못 찾았어요")
                    with LOCK:
                        old = collabs().pop(c["key"], None)
                        if h in collabs():
                            c = None
                        else:
                            c.update(key=h, handle=h, url=f"https://www.instagram.com/{h}/")
                            collabs()[h] = c
                if c:
                    info = ig_profile(c["handle"])
                    with LOCK:
                        c.update(info, fetched=now(), error="")
                        c["score"] = collab_score(c)
                        log_[today()] = log_.get(today(), 0) + 1
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 429):
                    blocked_until = now() + 1800
                    log("인스타가 잠시 막음, 30분 쉼", e.code)
                else:
                    with LOCK:
                        c["error"] = f"프로필을 못 읽었어요 ({e.code})"
            except Exception as e:
                with LOCK:
                    if c:
                        c["error"] = str(e)[:160]
            persist()
            write_collab_list()
            time.sleep(max(30, int(cfg.get("collab_gap_seconds", 90))))
            COLLAB_WAKE.set()
        except Exception:
            log("협업 루프 오류", traceback.format_exc()[-800:])
            time.sleep(60)


# ---------------------------------------------------------------- http
def pc_ips():
    """폰이 닿을 수 있는 이 PC 주소들 (Tailscale 100.x 먼저, 그다음 집 와이파이)."""
    import socket
    ips = set()
    try:
        for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(a[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    ips = [i for i in ips if not i.startswith("127.")]
    return sorted(ips, key=lambda i: (not i.startswith("100."), i))


def public_items():
    with LOCK:
        cfg = load_cfg()
        return {
            "items": list(state()["items"].values()),
            "tools": list(state().get("tools", {}).values()),
            "cfg": {k: cfg[k] for k in ("youtube_playlist_url", "youtube_auto_learn", "max_learn_per_day", "claude_proposal")},
            "learned_today": state()["learn_log"].get(today(), 0),
            "cost_today": state()["cost_log"].get(today(), 0),
            "credit_month": state()["credit_log"].get(today()[:7], 0),
            "api_key_set": bool(cfg.get("api_key")) and not state().get("api_key_bad"),
            "api_key_bad": bool(state().get("api_key_bad")),
            "api_paused": bool(cfg.get("api_key")) and now() < int(state().get("api_paused_until") or 0),
            "cost_month": round(sum(v for k, v in state()["cost_log"].items() if k[:7] == today()[:7]), 4),
            "yt_synced": state().get("yt_synced", 0),
            "share_token": cfg["share_token"],
            "pc_ips": pc_ips(),
            "port": cfg["port"],
            "listen_host": cfg.get("listen_host") or "127.0.0.1",
            "collabs": list(collabs().values()),
        }


class H(BaseHTTPRequestHandler):
    server_version = "RefBoard"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if getattr(self, "_ck", None):
            self.send_header("Set-Cookie", f"rb={self._ck}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax")
            self._ck = None
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self, limit=300 * 1024 * 1024):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("파일이 너무 커요")
        return self.rfile.read(n) if n else b""

    def same_origin(self):
        site = self.headers.get("Sec-Fetch-Site")
        return not site or site in ("same-origin", "none")

    def route(self):
        u = urlparse(self.path)
        p = u.path
        if p.startswith("/ref/"):
            p = p[4:]
        q = parse_qs(u.query)
        return p, q

    def authed(self, q):
        """이 PC에서 열었거나, 토큰(주소 ?token= 또는 쿠키)이 맞으면 통과."""
        if self.client_address[0] in ("127.0.0.1", "::1"):
            return True
        tok = load_cfg()["share_token"]
        qt = q.get("token", [""])[0]
        if qt and hmac.compare_digest(qt, tok):
            self._ck = tok
            return True
        ck = re.search(r"(?:^|;\s*)rb=([^;]+)", self.headers.get("Cookie", "") or "")
        return bool(ck and hmac.compare_digest(ck.group(1), tok))

    def do_GET(self):
        p, q = self.route()
        if p != "/api/add" and not self.authed(q):
            return self.send(403, "<meta charset=utf-8><h2>토큰이 필요해요</h2><p>PC 보드 화면의 '폰 연결' 칸에 있는 주소로 열어 주세요.</p>", "text/html; charset=utf-8")
        if p in ("/", "/index.html"):
            return self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if p == "/api/items":
            return self.send(200, public_items())
        if p == "/api/add":
            return self.add(q.get("url", [""])[0], q.get("token", [""])[0], q.get("purpose", [""])[0])
        if p.startswith("/thumb/"):
            f = THUMBS / Path(p[7:]).name
            if f.exists():
                return self.send(200, f.read_bytes(), "image/jpeg")
            return self.send(404, {"error": "없음"})
        if p == "/api/proposal":
            it = state()["items"].get(q.get("id", [""])[0])
            if it and (it.get("did_style") or it.get("did_install_prep")):
                with LOCK:
                    it["seen_at"] = now()
                persist()
            d = OUT / safe_name(it["id"]) if it else None
            parts = [f.read_text(encoding="utf-8") for f in ((d / "판정.md"), (d / "설치준비.md"), (d / "제안.md")) if d and f.exists()] if d else []
            if parts:
                return self.send(200, "\n\n---\n\n".join(parts), "text/plain; charset=utf-8")
            return self.send(404, "아직 결과가 없어요", "text/plain; charset=utf-8")
        return self.send(404, {"error": "없음"})

    def do_POST(self):
        p, q = self.route()
        if p != "/api/add" and not self.authed(q):
            return self.send(403, {"error": "토큰이 필요해요"})
        if p == "/api/add":
            raw = self.body(10000).decode("utf-8", errors="replace")
            token = q.get("token", [""])[0] or self.headers.get("X-Token", "")
            url = q.get("url", [""])[0] or raw
            return self.add(url, token, q.get("purpose", [""])[0])
        if not self.same_origin():
            return self.send(403, {"error": "같은 페이지에서만"})
        if p == "/api/move":
            d = json.loads(self.body(10000) or b"{}")
            st = d.get("status")
            if st not in ("inbox", "learn", "pass", "archive"):
                return self.send(400, {"error": "status"})
            with LOCK:
                it = state()["items"].get(d.get("id"))
                if not it:
                    return self.send(404, {"error": "없음"})
                if it.get("status") == "archive" and st != "archive":
                    it["keep"] = True  # 꺼낸 카드는 다시 자동 정리하지 않음
                it["status"] = st
                it["moved"] = now()
                if st == "learn" and it.get("job") == "error":
                    step = it.get("failed_step") or ""
                    it["job"] = step if step in ("queued_style", "queued_install") else ""
                    it["error"] = ""
            persist()
            WAKE.set()
            return self.send(200, {"ok": True})
        if p == "/api/action":
            d = json.loads(self.body(10000) or b"{}")
            act = d.get("action")
            job = {"learn_style": "queued_style", "install_prep": "queued_install", "enough": "done"}.get(act)
            if not job:
                return self.send(400, {"error": "action"})
            with LOCK:
                it = state()["items"].get(d.get("id"))
                if not it:
                    return self.send(404, {"error": "없음"})
                if it.get("job") in ("reading", "installing") + RUNNING_STYLE:
                    return self.send(409, {"error": "지금 하는 일이 끝나면 눌러 주세요"})
                if act == "learn_style":
                    shutil.rmtree(OUT / safe_name(it["id"]) / "분해", ignore_errors=True) if it.get("job") == "error" else None
                it.update(job=job, error="", asked_at=now(), job_at=now(), status="learn")
                if act == "install_prep":
                    it["farm_at"] = now()
                if act == "enough":
                    it["done_at"] = now()
                    it["enough"] = True
            persist()
            WAKE.set()
            return self.send(200, {"ok": True})
        if p == "/api/tool":
            d = json.loads(self.body(10000) or b"{}")
            act = d.get("action")
            with LOCK:
                t = state().get("tools", {}).get(d.get("key"))
                if not t:
                    return self.send(404, {"error": "없음"})
                if t.get("queued") or t.get("status") in ("확인중", "설치중"):
                    return self.send(409, {"error": "지금 하는 일이 끝나면 눌러 주세요"})
                if act == "plan":
                    t.update(status="확인중", queued="plan", asked_at=now(), job_at=now(), error="")
                elif act == "install":
                    plan = t.get("plan") or {}
                    if t.get("status") not in ("확인됨", "실패") or not plan.get("steps"):
                        return self.send(400, {"error": "먼저 설치 방법 확인을 눌러 주세요"})
                    if d.get("confirm") != plan.get("id"):
                        return self.send(400, {"error": "보여드린 명령과 달라요. 다시 확인해 주세요"})
                    t.update(status="설치중", queued="install", asked_at=now(), job_at=now(), error="")
                elif act == "pass":
                    t.update(status="패스")
                elif act == "reset":
                    t.update(status="후보", error="")
                elif act == "mark_installed":
                    t.update(status="설치됨", installed_at=now(), note=t.get("note") or "직접 설치했다고 표시함")
                else:
                    return self.send(400, {"error": "action"})
            persist()
            TOOL_WAKE.set()
            return self.send(200, {"ok": True})
        if p == "/api/collab":
            d = json.loads(self.body(20000) or b"{}")
            act = d.get("action")
            with LOCK:
                c = collabs().get(d.get("key"))
                if not c:
                    return self.send(404, {"error": "없음"})
                if act == "stage" and d.get("value") in COLLAB_STAGES:
                    c["stage"], c["stage_at"] = d["value"], now()
                elif act == "note":
                    c["note"] = str(d.get("value") or "")[:1000]
                elif act == "refresh" and c.get("platform") != "youtube":
                    c.update(fetched=0, error="")
                elif act == "delete":
                    collabs().pop(c["key"], None)
                else:
                    return self.send(400, {"error": "action"})
            persist()
            write_collab_list()
            COLLAB_WAKE.set()
            return self.send(200, {"ok": True})
        if p == "/api/purpose":
            d = json.loads(self.body(10000) or b"{}")
            pur = d.get("purpose") or ""
            if pur and pur not in PURPOSES:
                return self.send(400, {"error": "purpose"})
            with LOCK:
                it = state()["items"].get(d.get("id"))
                if not it:
                    return self.send(404, {"error": "없음"})
                if it.get("job") in ("reading", "installing") + RUNNING_STYLE:
                    return self.send(409, {"error": "지금 하는 일이 끝나면 바꿔 주세요"})
                it["purpose"] = pur
                # 목적이 바뀌면 판정을 다시 (훑어보기 1번 비용). 끝난 결과 파일은 그대로 둔다.
                it.update(kind="", install="", job="", error="", brief="", tool_note="", tool_name="",
                          edit_value="", did_style=False, enough=False,
                          did_install_prep=(OUT / safe_name(it["id"]) / "설치준비.md").exists(),
                          status="learn", moved=now())
            persist()
            WAKE.set()
            return self.send(200, {"ok": True})
        if p == "/api/retry":
            d = json.loads(self.body(10000) or b"{}")
            with LOCK:
                it = state()["items"].get(d.get("id"))
                if it:
                    step = it.get("failed_step") or ""
                    it["job"] = step if step in ("queued_style", "queued_install") else ""
                    it["error"] = ""
                    if not it["job"]:
                        it["kind"] = ""
                    it["status"] = "learn"
                    it["moved"] = now()
                    it["asked_at"] = now()
            persist()
            WAKE.set()
            return self.send(200, {"ok": True})
        if p == "/api/config":
            d = json.loads(self.body(10000) or b"{}")
            cfg = load_cfg()
            if "youtube_playlist_url" in d:
                v = str(d["youtube_playlist_url"]).strip()
                if v and "list=" not in v:
                    return self.send(400, {"error": "재생목록 주소(list=...)를 넣어 주세요"})
                cfg["youtube_playlist_url"] = v
            for k in ("youtube_auto_learn", "claude_proposal"):
                if k in d:
                    cfg[k] = bool(d[k])
            if "api_key" in d:
                v = str(d["api_key"]).strip()
                if v and not v.startswith("sk-ant-"):
                    return self.send(400, {"error": "API 키는 sk-ant- 로 시작해요"})
                cfg["api_key"] = v
                with LOCK:
                    state().pop("api_key_bad", None)
                    state().pop("api_paused_until", None)
                persist()
            if "max_learn_per_day" in d:
                cfg["max_learn_per_day"] = max(0, min(30, int(d["max_learn_per_day"])))
            save_json(CONFIG, cfg)
            return self.send(200, {"ok": True})
        if p == "/api/sync":
            return self.send(200, {"msg": sync_youtube()})
        if p == "/api/import":
            name = self.headers.get("X-Filename", "export")
            try:
                return self.send(200, import_export(name, self.body()))
            except Exception as e:
                return self.send(400, {"error": f"파일을 못 읽었어요: {e}"})
        if p == "/api/upload":
            item_id = q.get("id", [""])[0]
            name = Path(self.headers.get("X-Filename", "video.mp4")).name
            ext = Path(name).suffix.lower() if Path(name).suffix.lower() in (".mp4", ".mov", ".webm", ".mkv", ".m4v") else ".mp4"
            raw = self.body()
            with LOCK:
                it = state()["items"].get(item_id)
                if not it:
                    h = hashlib.sha1(raw[:2_000_000]).hexdigest()[:12]
                    src = q.get("src", ["instagram"])[0]
                    info = {"id": f"file:{h}", "src": src if src in ("youtube", "instagram") else "instagram",
                            "url": "", "title": name}
                    add_item(info, status="learn")
                    it = state()["items"][info["id"]]
                stem = safe_name(it["id"])
                for old in VIDEOS.glob(stem + ".*"):
                    old.unlink(missing_ok=True)
                dest = VIDEOS / (stem + ext)
                dest.write_bytes(raw)
                it.update(video=str(dest), job="queued_style", error="", status="learn", moved=now(), asked_at=now(),
                          kind=it.get("kind") or "기법")
                shutil.rmtree(OUT / stem / "분해", ignore_errors=True)
            persist()
            WAKE.set()
            return self.send(200, {"ok": True, "id": it["id"]})
        if p == "/api/open":
            d = json.loads(self.body(10000) or b"{}")
            it = state()["items"].get(d.get("id"))
            if it and (OUT / safe_name(it["id"])).exists() and os.name == "nt" and self.client_address[0] == "127.0.0.1" \
                    and not self.headers.get("X-Ref-Remote"):
                os.startfile(str(OUT / safe_name(it["id"])))  # noqa
                return self.send(200, {"ok": True})
            return self.send(400, {"error": "이 PC에서만 폴더를 열 수 있어요"})
        return self.send(404, {"error": "없음"})

    def add(self, url, token, purpose=""):
        cfg = load_cfg()
        if not hmac.compare_digest(str(token or ""), cfg["share_token"]) and not self.local_page():
            return self.send(403, {"error": "토큰이 달라요"})
        found = re.search(r"https?://\S+", url or "")
        ct = collab_target(found.group(0) if found else url, purpose)
        if ct:
            is_new = add_collab(*ct)
            return self.send(200, {"ok": True, "new": is_new, "msg": "협업 후보에 넣었어요"})
        info = classify(found.group(0) if found else url)
        if not info:
            return self.send(400, {"error": "유튜브나 인스타 링크가 아니에요"})
        is_new = add_item(info, status="learn", liked_at=now(), origin="share")
        with LOCK:
            it = state()["items"][info["id"]]
            if purpose in PURPOSES and it.get("purpose") != purpose and it.get("job") in ("", "ask", "done", "error", None):
                it.update(purpose=purpose, kind="", job="", brief="", did_style=False, did_install_prep=False, enough=False)
            if not is_new and it["status"] != "learn":
                it["status"] = "learn"
                it["moved"] = now()
        persist()
        WAKE.set()
        return self.send(200, {"ok": True, "new": is_new, "msg": "레퍼런스 보드에 넣었어요"})

    def local_page(self):
        return self.headers.get("Sec-Fetch-Site") == "same-origin" and self.authed({})


def main():
    for d in (DATA, THUMBS, VIDEOS, OUT):
        d.mkdir(parents=True, exist_ok=True)
    cfg = load_cfg()
    ensure_path()
    try:
        srv = ThreadingHTTPServer((cfg.get("listen_host") or "127.0.0.1", int(cfg["port"])), H)
    except OSError:
        log("이미 켜져 있어요")
        return
    for fn in (learn_loop, thumb_loop, youtube_loop, tool_loop, collab_loop):
        threading.Thread(target=fn, daemon=True).start()
    log(f"레퍼런스 보드: http://127.0.0.1:{cfg['port']}/")
    srv.serve_forever()


if __name__ == "__main__":
    main()
