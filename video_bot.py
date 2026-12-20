#!/usr/bin/env python3
"""
Video Bot: YT/FB/direct link -> subtitles -> 30 sec ke Shorts parts -> Buffer queue (Instagram + Facebook)

- Subtitle: local faster-whisper (koi paid API nahi)
- Buffer: naya GraphQL API (api.buffer.com) + naya media-upload API
- Ek run me sirf max_parts (default 10) parts bante hain, kyunki Buffer queue me 10 post hi aati hain.
  Agle run me start_part badha do (run ke aakhir me bata diya jata hai kaunsa number daalna hai).

Use:
  python video_bot.py --url "LINK" --title "Mera Title"                         # sirf video banao
  python video_bot.py --url "LINK" --title "Mera Title" --upload                # + Buffer queue me daalo
  START_PART=11 MAX_PARTS=10 python video_bot.py --url "LINK" --title "..." --upload

Title diya to har part ka title: "Mera Title Part 1 #Shorts", "Mera Title Part 2 #Shorts" ...
"""
import os
import re
import sys
import json
import time
import base64
import argparse
import subprocess
from pathlib import Path

import requests
import yt_dlp
from faster_whisper import WhisperModel

WORK = Path("work")
OUT = Path("out")
WORK.mkdir(exist_ok=True)
OUT.mkdir(exist_ok=True)

# ---- Apne aap jaari rakhna: state.json me yaad rehta hai ki kaunsa part agla hai ----
STATE_FILE = Path("state.json")
AUTO = (os.getenv("AUTO") or "").strip().lower() == "true"                  # schedule se apne aap chala
AUTO_CONTINUE = (os.getenv("AUTO_CONTINUE") or "").strip().lower() == "true"  # haath ke run ke baad bhi jaari rakho
SAVE_ENV_KEYS = ["PART_SEC", "LAYOUT", "CROP_FOCUS", "BGM_VOLUME", "KEEP_VOICE", "SUBTITLES",
                 "HASHTAGS", "VIDEO_LANG", "WHISPER_MODEL", "HOOK_SIZE"]


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(url, title, next_part, total, active):
    st = {"active": bool(active), "url": url, "title": title,
          "next_part": next_part, "total_parts": total,
          "env": {k: os.environ[k] for k in SAVE_ENV_KEYS if k in os.environ},
          "updated": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if AUTO:   # schedule par saari settings (layout, BGM, hashtags...) state.json se aati hain
    for _k, _v in (load_state().get("env") or {}).items():
        os.environ[_k] = str(_v)


def env_int(name, default):
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


PART_SEC = env_int("PART_SEC", 30)        # Shorts ka ek part kitne second ka (default 30)
START_PART = max(1, env_int("START_PART", 1))   # kaunse part number se shuru karna hai
MAX_PARTS = max(0, env_int("MAX_PARTS", 10))    # ek run me kitne parts (0 = saare)
MIN_TAIL = 5                              # isse chhota bacha tukda pichhle part me jod diya jata hai
WHISPER_MODEL = os.getenv("WHISPER_MODEL") or "small"
_lang = (os.getenv("VIDEO_LANG") or "").strip().lower()
LANG = None if _lang in ("", "auto") else _lang   # "hi" = Hindi (Devanagari), "en", "ur" ... / auto
FONT = "Noto Sans Devanagari"

# Video ka rup: "reel_square" = kala 9:16 parda, beech me 1:1 video, upar hook line
#               "wide_square" = 16:9 parde me beech me 1:1 video (side me blur), "vertical" = seedha 9:16
LAYOUT = (os.getenv("LAYOUT") or "reel_square").strip()
# 9:16 video se 1:1 kaatte waqt kahan se kaate: center / upar / neeche
CROP_FOCUS = {"center": 0.5, "upar": 0.2, "neeche": 0.8}.get((os.getenv("CROP_FOCUS") or "center").strip(), 0.5)
# Background music: repo ke bgm/ folder me mp3/m4a/wav daalo
BGM_DIR = Path("bgm")
BGM_VOLUME = min(100, max(0, env_int("BGM_VOLUME", 20)))       # 0 = band
KEEP_VOICE = (os.getenv("KEEP_VOICE") or "true").strip().lower() != "false"
SUBTITLES = (os.getenv("SUBTITLES") or "false").strip().lower() == "true"   # band = Whisper chalta hi nahi (tez)
HASHTAGS = re.sub(r"\s+", " ", os.getenv("HASHTAGS") or "").strip()
HOOK_FILE = Path("hooks.txt")                      # upar likhi jane wali lines, har line alag
HOOK_SIZE = env_int("HOOK_SIZE", 74)
HOOK_FONT = os.getenv("HOOK_FONT") or FONT
QUEUE_LIMIT = max(1, env_int("QUEUE_LIMIT", 10))   # Buffer me ek channel ki queue me kitni post aa sakti hain
MIN_FREE = max(1, env_int("MIN_FREE", 5))          # apne aap wale run me itni jagah khali ho tabhi naya batch banao


def run(cmd):
    subprocess.run(cmd, check=True)


def clean_title(t):
    """Title se extra space / nayi line hatao."""
    return re.sub(r"\s+", " ", (t or "")).strip()


# ---------- 1. Download ----------
def download(url):
    url = url.strip().strip('"').strip("'")
    if not re.match(r"^https?://", url):
        raise SystemExit(f"Galat link: {url!r}\nPoora link daalo, https:// ke saath.")

    opts = {
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "outtmpl": str(WORK / "source.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
    }
    if Path("cookies.txt").exists():              # FB private video ke liye
        opts["cookiefile"] = "cookies.txt"
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as e:
        raise SystemExit(
            f"Download fail hua: {e}\n"
            "Check karo: link poora hai? video public hai? (private FB video ke liye cookies.txt chahiye)")

    # Asli file ka path yt-dlp se lo (direct .mp4 link par naam/extension alag ho sakta hai)
    path = None
    for d in info.get("requested_downloads") or []:
        fp = d.get("filepath") or d.get("_filename")
        if fp and Path(fp).exists():
            path = Path(fp)
            break
    if path is None:                              # backup: work/ me sabse badi video file
        cands = [f for f in WORK.glob("source.*")
                 if f.suffix.lower() not in (".srt", ".part", ".ytdl", ".json")]
        cands.sort(key=lambda f: f.stat().st_size, reverse=True)
        if cands:
            path = cands[0]
    if path is None:
        raise SystemExit("Download ho gaya par video file work/ folder me nahi mili.")
    print(f"    File: {path.name} ({path.stat().st_size / 1e6:.1f} MB)", flush=True)
    return path, clean_title(info.get("title")) or "Video"


def duration(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(path)])
    return float(out.strip())


# ---------- 2. Subtitles (local Whisper) ----------
def transcribe(video):
    print(f"    Whisper model: {WHISPER_MODEL} (CPU par, thoda time lagega)", flush=True)
    model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    segs, info = model.transcribe(str(video), language=LANG, vad_filter=True, beam_size=1)
    total = getattr(info, "duration", 0) or 0
    print(f"    Video {total:.0f} sec ki hai, bhasha: {info.language}", flush=True)
    out, last = [], -1
    for s in segs:
        out.append((s.start, s.end, s.text.strip()))
        if total:
            pct = int(s.end * 100 / total)
            if pct // 10 != last // 10:           # har 10% par ek line
                last = pct
                print(f"    Subtitles: {min(pct, 100)}% ho gaya", flush=True)
    print(f"    {len(out)} subtitle lines bani", flush=True)
    return out


def ts(t):
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02}:{int(m):02}:{int(s):02},{int((s % 1) * 1000):03}"


def write_srt(segments, start, end, path):
    """start-end ke beech ke subtitle, time 0 se shuru karke."""
    n = 0
    lines = []
    for a, b, text in segments:
        if b <= start or a >= end:
            continue
        n += 1
        a2, b2 = max(a, start) - start, min(b, end) - start
        lines += [str(n), f"{ts(a2)} --> {ts(b2)}", text, ""]
    Path(path).write_text("\n".join(lines), encoding="utf-8")
    return n > 0


# ---------- 3. Video banana ----------
def style(size, margin):
    return (f"FontName={FONT},FontSize={size},PrimaryColour=&H00FFFFFF,"
            f"OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,"
            f"Alignment=2,MarginV={margin}")


def has_audio(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "a",
        "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)])
    return bool(out.strip())


def pick_bgm(n):
    """bgm/ folder me jitne gaane hain, part number ke hisaab se baari-baari se ek chuno."""
    if BGM_VOLUME <= 0 or not BGM_DIR.is_dir():
        return None
    files = sorted(f for f in BGM_DIR.iterdir()
                   if f.suffix.lower() in (".mp3", ".m4a", ".wav", ".aac", ".ogg"))
    return files[(n - 1) % len(files)] if files else None


EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")


def strip_emoji(t):
    """Video par emoji nahi chhapte (khali dibbe ban jate hain), isliye hata do."""
    return re.sub(r"\s+", " ", EMOJI_RE.sub("", t)).strip()


def load_hooks():
    if not HOOK_FILE.exists():
        return []
    out = []
    for line in HOOK_FILE.read_text(encoding="utf-8").splitlines():
        line = re.sub(r"^\s*\d+[.)]\s*", "", line).strip()   # shuru ka "1." hata do
        if line and not line.startswith("#"):
            out.append(line)
    return out


HOOKS = load_hooks()


def hook_for(n):
    """Part n ke liye upar ki line (baari-baari se)."""
    return HOOKS[(n - 1) % len(HOOKS)] if HOOKS else None


def make_caption(base, n, hook):
    """Buffer post ka text: hook (emoji ke sath) + 'Title Part N' + hashtags."""
    parts = []
    if hook:
        parts.append(hook)
    parts.append(f"{base} Part {n}")
    if HASHTAGS:
        parts.append(HASHTAGS)
    return "\n\n".join(parts)[:2000]


def write_hook_ass(text, path, length):
    """Upar ki bold line: 1080x1920 ke hisaab se, scene ke thik upar, left se shuru, lambi ho to line tut jati hai."""
    text = text.replace("\\", "").replace("{", "(").replace("}", ")")
    Path(path).write_text(f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Hook,{HOOK_FONT},{HOOK_SIZE},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,1,0,0,0,100,100,0,0,1,0,0,1,60,60,1550,1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
Dialogue: 0,0:00:00.00,0:{int(length // 60):02}:{length % 60:05.2f},Hook,,0,0,0,,{text}
""", encoding="utf-8")


def sub_filter(srt, st):
    return f",subtitles={srt}:force_style='{st}'" if srt else ""


def render(src, srt, out, start, length, mode, bgm=None, hook_ass=None):
    if mode == "short" and LAYOUT == "reel_square":
        # kala 9:16 parda: beech me 1:1 scene (y=420..1500), upar hook line, neeche khali
        st = style(9, 36) + ",MarginL=21,MarginR=21"
        vgraph = ("[0:v]scale=1080:1080:force_original_aspect_ratio=increase,"
                  f"crop=1080:1080:(iw-1080)/2:(ih-1080)*{CROP_FOCUS},"
                  "pad=1080:1920:0:420:black"
                  + (f",ass={hook_ass}" if hook_ass else "")
                  + sub_filter(srt, st) + "[v]")
    elif mode == "short" and LAYOUT == "wide_square":
        # 16:9 parda: beech me 1:1 video, dono taraf usi video ka blur
        st = style(14, 40) + ",MarginL=84,MarginR=84"
        vgraph = (
            "[0:v]split[bg][fg];"
            "[bg]scale=480:270:force_original_aspect_ratio=increase,crop=480:270,"
            "boxblur=8:2,scale=1920:1080[bgb];"
            "[fg]scale=1080:1080:force_original_aspect_ratio=increase,"
            f"crop=1080:1080:(iw-1080)/2:(ih-1080)*{CROP_FOCUS}[sq];"
            "[bgb][sq]overlay=(W-w)/2:(H-h)/2" + sub_filter(srt, st) + "[v]")
    elif mode == "short":
        st = style(14, 70)
        vgraph = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
                  "crop=1080:1920" + sub_filter(srt, st) + "[v]")
    else:
        st = style(12, 20)
        vgraph = ("[0:v]scale=1920:1080:force_original_aspect_ratio=decrease,"
                  "pad=1920:1080:(ow-iw)/2:(oh-ih)/2" + sub_filter(srt, st) + "[v]")

    cmd = ["ffmpeg", "-y", "-loglevel", "error",
           "-ss", str(start), "-t", str(length), "-i", str(src)]
    voice = has_audio(src) and KEEP_VOICE
    if bgm:
        cmd += ["-stream_loop", "-1", "-i", str(bgm)]
        vol = BGM_VOLUME / 100 if voice else max(BGM_VOLUME, 70) / 100   # sirf gaana ho to thoda tez
        fade_out = max(0.0, length - 1.0)
        agraph = (f"[1:a]volume={vol},afade=t=in:d=1,"
                  f"afade=t=out:st={fade_out:.2f}:d=1[bgm]")
        if voice:
            agraph += ";[0:a][bgm]amix=inputs=2:duration=first:normalize=0[a]"
        else:
            agraph += ";[bgm]anull[a]"
        cmd += ["-filter_complex", vgraph + ";" + agraph, "-map", "[v]", "-map", "[a]"]
    else:
        cmd += ["-filter_complex", vgraph, "-map", "[v]"]
        cmd += ["-map", "0:a?"] if KEEP_VOICE else ["-an"]
    cmd += ["-t", str(length), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", str(out)]
    run(cmd)


def split_points(total, part_sec):
    """Video ko part_sec ke tukdon me baanto. Bacha hua chhota tukda pichhle part me mil jata hai."""
    parts = []
    start = 0.0
    while start < total:
        end = min(start + part_sec, total)
        parts.append([start, end])
        start = end
    if len(parts) > 1 and (parts[-1][1] - parts[-1][0]) < MIN_TAIL:
        parts[-2][1] = parts[-1][1]
        parts.pop()
    return parts


def part_title(base, n):
    """'<Title> Part N #Shorts' - 100 akshar ki limit ke andar."""
    suffix = f" Part {n} #Shorts"
    return base[:100 - len(suffix)].rstrip() + suffix


# ---------- Telegram sandesh ----------
def run_url():
    srv, repo, rid = (os.getenv("GITHUB_SERVER_URL"), os.getenv("GITHUB_REPOSITORY"),
                      os.getenv("GITHUB_RUN_ID"))
    return f"{srv}/{repo}/actions/runs/{rid}" if srv and repo and rid else ""


def tg(text, failure=False):
    """Telegram par message bhejo. Secrets na hon to chupchap chhod do; kabhi bot ko rokta nahi."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    link = run_url()
    if link:
        text += f"\n\nRun: {link}"
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": text[:3900],
                                "disable_web_page_preview": "true"}, timeout=20)
        if r.status_code != 200:
            print("Telegram bhejne me dikkat:", r.status_code, r.text[:150], flush=True)
        elif failure:
            (WORK / "tg_sent").write_text("1")    # workflow ko pata chale ki fail ka message ja chuka
    except requests.RequestException as e:
        print("Telegram error:", type(e).__name__, flush=True)


# ---------- 4. Buffer (naya GraphQL API) ----------
BUFFER_API = "https://api.buffer.com"
BUFFER_UPLOAD = "https://uploads.buffer.com/uploads"


def b_auth():
    return {"Authorization": f"Bearer {os.environ['BUFFER_API_KEY']}"}


def gql(query):
    r = requests.post(BUFFER_API, headers={**b_auth(), "Content-Type": "application/json"},
                      json={"query": query}, timeout=60)
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError(f"Buffer ka jawab samajh nahi aaya (HTTP {r.status_code}): {r.text[:200]}")
    if data.get("errors"):
        raise RuntimeError(data["errors"][0].get("message", "GraphQL error"))
    return data.get("data") or {}


def buffer_org_id():
    oid = (os.getenv("BUFFER_ORGANIZATION_ID") or "").strip()
    if oid:
        return oid
    orgs = gql("query { account { organizations { id name } } }")["account"]["organizations"]
    if not orgs:
        raise RuntimeError("Buffer account me koi organization nahi mili")
    return orgs[0]["id"]


def buffer_channels(org):
    q = "query { channels(input: { organizationId: %s }) { id name service } }" % json.dumps(org)
    return gql(q)["channels"]


def queue_free(org, channels):
    """Har channel ki queue me kitni jagah khali hai; sabse bhare channel ke hisaab se."""
    free = []
    for ch in channels:
        q = ("query { posts(first: 50, input: { organizationId: %s, "
             "filter: { status: [scheduled], channelIds: [%s] } }) "
             "{ edges { node { id } } } }") % (json.dumps(org), json.dumps(ch["id"]))
        n = len(gql(q)["posts"]["edges"])
        print(f"    Buffer queue - {ch.get('name') or ch['id']}: {n} post baaki, "
              f"{max(0, QUEUE_LIMIT - n)} jagah khali", flush=True)
        free.append(max(0, QUEUE_LIMIT - n))
    return min(free) if free else 0


def b64(s):
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def buffer_upload(path, org):
    """Video seedha Buffer par upload karo, asset id lauta do."""
    size = path.stat().st_size
    meta = f"filename {b64(path.name)},organizationId {b64(org)}"
    headers = {**b_auth(), "Tus-Resumable": "1.0.0",
               "Content-Type": "application/offset+octet-stream",
               "Upload-Length": str(size), "Upload-Metadata": meta}
    with open(path, "rb") as f:
        r = requests.post(BUFFER_UPLOAD, headers=headers, data=f, timeout=900)
    if r.status_code >= 300:
        raise RuntimeError(f"Upload fail (HTTP {r.status_code}): {r.text[:300]}")
    j = r.json()
    asset_id, status = j["id"], (j.get("status") or "").lower()
    for _ in range(60):                           # ready hone tak ruko (max ~5 min)
        if status == "ready":
            return asset_id
        if status in ("failed", "error"):
            raise RuntimeError(f"Buffer ne video process nahi ki (status: {status})")
        time.sleep(5)
        q = ("query { assets(input: { organizationId: %s, ids: [%s] }) "
             "{ edges { node { id status } } } }") % (json.dumps(org), json.dumps(asset_id))
        edges = gql(q)["assets"]["edges"]
        status = (edges[0]["node"]["status"] if edges else "").lower()
    raise RuntimeError("Buffer par video ready hone me bahut der lagi")


def meta_for(service, mode):
    # Instagram: short = reel. Facebook Reel sirf 9:16 leta hai, isliye 16:9 layout (wide_square) par normal video.
    ig = "reel" if mode == "short" else "post"
    fb = "reel" if (mode == "short" and LAYOUT in ("vertical", "reel_square")) else "post"
    if service == "instagram":
        return f"instagram: {{ type: {ig}, shouldShareToFeed: true }}"
    if service == "facebook":
        return f"facebook: {{ type: {fb} }}"
    return ""


def post_mutation(channel_id, text, asset_id, sched, meta):
    meta_part = f"metadata: {{ {meta} }}" if meta else ""
    return f"""mutation {{
  createPost(input: {{
    text: {json.dumps(text, ensure_ascii=False)}
    channelId: {json.dumps(channel_id)}
    schedulingType: {sched}
    mode: addToQueue
    assets: [{{ video: {{ id: {json.dumps(asset_id)} }} }}]
    {meta_part}
  }}) {{
    ... on PostActionSuccess {{ post {{ id }} }}
    ... on MutationError {{ message }}
  }}
}}"""


def buffer_create_post(channel, text, asset_id, mode):
    """Queue me post daalo. (True, 'automatic'/'notification') ya (False, error-message)."""
    meta = meta_for(channel["service"], mode)
    tries = [("automatic", meta)]
    last = ""
    i = 0
    while i < len(tries):
        sched, m = tries[i]
        i += 1
        try:
            res = gql(post_mutation(channel["id"], text, asset_id, sched, m)).get("createPost") or {}
            if res.get("post"):
                return True, sched
            last = res.get("message") or "unknown error"
        except RuntimeError as e:
            last = str(e)
        low = last.lower()
        limit_hit = any(w in low for w in ("limit", "queue is full", "maximum"))
        if i == 1 and meta and not limit_hit and "notification" not in low:
            tries.append(("automatic", ""))       # metadata se dikkat ho to bina metadata ke try
        if "notification" in low and ("notification", meta) not in tries:
            tries.append(("notification", meta))  # personal Instagram profile
    return False, last


def post_part(path, text, channels, org, mode):
    """Ek part ko Buffer par daalo. Kitne channels par safal hua wo lautao."""
    print(f"    Buffer par video upload ho rahi hai: {path.name}", flush=True)
    asset_id = buffer_upload(path, org)
    ok_count = 0
    for ch in channels:
        ok, info = buffer_create_post(ch, text, asset_id, mode)
        label = f"{ch.get('name') or ch['id']} ({ch['service'] or '?'})"
        if ok:
            ok_count += 1
            note = "" if info == "automatic" else "  [sirf reminder: Buffer app se khud post karni hogi]"
            print(f"    Buffer queue me daal diya: {label}{note}", flush=True)
        else:
            print(f"    Buffer FAIL {label}: {info}", flush=True)
        time.sleep(1)
    return ok_count


def write_summary(lines):
    p = os.getenv("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


# ---------- Main ----------
def main():
    global START_PART, MAX_PARTS
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="")
    ap.add_argument("--mode", choices=["short", "long"], default="short")
    ap.add_argument("--title", default="", help="Apna title (khali = video ka original title)")
    ap.add_argument("--upload", action="store_true", help="Buffer queue me bhi daalo")
    a = ap.parse_args()

    if AUTO:
        st = load_state()
        if not st.get("active") or not st.get("url"):
            print("Auto: koi chalu video nahi (state.json nahi hai ya active=false). Kuch nahi karna.")
            return
        a.url, a.title, a.mode, a.upload = st["url"], st.get("title", ""), "short", True
        START_PART = max(1, int(st.get("next_part") or 1))
        print(f"Auto: video jaari - part {START_PART} se aage ({st.get('updated', '')})", flush=True)
    elif not a.url.strip():
        raise SystemExit("--url chahiye (video ka poora link).")

    # Buffer ke secrets pehle hi check karo, taaki video banane ke baad pata na chale
    channels, org = [], None
    if a.upload:
        missing = [k for k in ("BUFFER_API_KEY", "BUFFER_CHANNEL_IDS") if not os.getenv(k)]
        if missing:
            raise SystemExit("Upload ke liye ye GitHub secrets chahiye: " + ", ".join(missing))
        try:
            org = buffer_org_id()
            known = {c["id"]: c for c in buffer_channels(org)}
        except RuntimeError as e:
            raise SystemExit(f"Buffer se jud nahi paye: {e}\nAPI key aur uski permissions (assets:write) check karo.")
        for cid in [x.strip() for x in os.environ["BUFFER_CHANNEL_IDS"].split(",") if x.strip()]:
            if cid in known:
                channels.append(known[cid])
            else:
                print(f"Chetavani: channel ID {cid} Buffer me nahi mili, skip.")
        if not channels:
            raise SystemExit("BUFFER_CHANNEL_IDS me koi sahi channel nahi mila.")
        print("Buffer channels:", ", ".join(f"{c['name']} ({c['service']})" for c in channels), flush=True)

        # Buffer ki queue dekho: jagah ho tabhi video banao (fizool download/render se bacho)
        try:
            free = queue_free(org, channels)
        except RuntimeError as e:
            if AUTO:
                raise SystemExit(f"Buffer queue check fail hua: {e}")
            print(f"Chetavani: queue check nahi ho paya ({e}). Bina limit ke aage badh raha hoon.", flush=True)
            free = None
        if free is not None:
            if AUTO and free < MIN_FREE:
                print(f"Queue me abhi {free} jagah khali hai (kam se kam {MIN_FREE} chahiye). Abhi kuch banana nahi.", flush=True)
                return
            if free <= 0:
                print("Buffer queue bhari hai. Pehle kuch post hone do ya queue khali karo.", flush=True)
                return
            if a.mode == "short":
                MAX_PARTS = free if MAX_PARTS == 0 else min(MAX_PARTS, free)
                print(f"    Is run me max {MAX_PARTS} parts (queue ki jagah ke hisaab se).", flush=True)

    print("1/4 Download...", flush=True)
    src, orig_title = download(a.url)
    base_title = clean_title(a.title) or orig_title
    print(f"    Title: {base_title}", flush=True)

    if SUBTITLES:
        print("2/4 Subtitles (Whisper)...", flush=True)
        segments = transcribe(src)
    else:
        print("2/4 Subtitles band hain -> Whisper skip (tez).", flush=True)
        segments = []
    if LAYOUT == "reel_square":
        print(f"    Upar ki lines (hooks.txt): {len(HOOKS)}", flush=True)

    print("3/4 Video ban raha hai...", flush=True)
    total = duration(src)

    summary = []
    failed = False

    if a.mode == "short":
        parts = split_points(total, PART_SEC)
        n_total = len(parts)
        print(f"    Total {total:.0f} sec -> {n_total} parts ({PART_SEC} sec ke)", flush=True)
        if START_PART > n_total:
            raise SystemExit(f"start_part {START_PART} bahut bada hai, total sirf {n_total} parts hain.")
        last = n_total if MAX_PARTS == 0 else min(n_total, START_PART + MAX_PARTS - 1)
        print(f"    Is run me parts {START_PART} se {last} tak banenge.", flush=True)

        n = START_PART
        stopped_at = None
        while n <= last:
            s, e = parts[n - 1]
            srt = None
            if SUBTITLES:
                srt = WORK / f"part{n}.srt"
                write_srt(segments, s, e, srt)
            hook = hook_for(n)
            hook_ass = None
            if hook and LAYOUT == "reel_square":
                hook_ass = WORK / f"hook{n}.ass"
                write_hook_ass(strip_emoji(hook), hook_ass, e - s)
                print(f"    Upar ki line: {strip_emoji(hook)}", flush=True)
            out = OUT / f"short_{n:02}.mp4"
            print(f"   Part {n}/{n_total} bana raha hai...", flush=True)
            bgm = pick_bgm(n)
            if bgm:
                print(f"    BGM: {bgm.name} ({BGM_VOLUME}%)", flush=True)
            render(src, srt, out, s, e - s, "short", bgm, hook_ass)
            if a.upload:
                try:
                    ok = post_part(out, make_caption(base_title, n, hook), channels, org, "short")
                except Exception as ex:
                    print(f"    Buffer error part {n}: {ex}", flush=True)
                    ok = 0
                if ok == 0:
                    print(f"    Part {n} kisi channel par nahi gaya. Aage ke parts rok diye (queue bhari ho sakti hai).", flush=True)
                    stopped_at, failed = n, True
                    break
            n += 1

        next_start = stopped_at if stopped_at else last + 1
        remaining = max(0, n_total - next_start + 1)
        summary += ["### Video Bot result",
                    f"- Total parts: **{n_total}**",
                    f"- Is run me bane: **{START_PART} se {(stopped_at - 1) if stopped_at else last}**"]
        if remaining:
            summary.append(f"- Agle run me `start_part` = **{next_start}** rakho ({remaining} parts baaki)")
        else:
            summary.append("- Saare parts ho gaye.")
        if failed:
            summary.append(f"- Part {stopped_at} Buffer me nahi gaya. Buffer queue khali karke `start_part` = {stopped_at} se phir chalao.")
        if a.upload and (AUTO or AUTO_CONTINUE):
            save_state(a.url.strip(), a.title, next_start, n_total, remaining > 0)
            summary.append("- Auto-jaari: " + (f"chalu, agla part {next_start}" if remaining > 0
                                               else "video poori ho gayi, band"))

        # ---- Telegram ----
        done_to = (stopped_at - 1) if stopped_at else last
        names = ", ".join(c["service"].capitalize() for c in channels)
        if not a.upload:
            tg(f"🎬 {base_title}: part {START_PART} se {done_to} ban gaye (Artifacts me). Buffer me nahi daale.")
        elif failed:
            got = f"Part {START_PART} se {done_to} chale gaye. " if done_to >= START_PART else ""
            tg(f"⚠️ {base_title}: part {stopped_at} Buffer me nahi gaya (queue bhari ya Buffer error). "
               f"{got}Agla run part {stopped_at} se phir koshish karega.", failure=True)
        else:
            msg = f"✅ {base_title}: part {START_PART} se {done_to} Buffer queue me gaye ({names})."
            if remaining > 0:
                msg += f"\nAgla part {next_start}, baaki {remaining} (kul {n_total})."
            else:
                msg += f"\n🎉 Saare {n_total} parts ho gaye."
                if AUTO or AUTO_CONTINUE:
                    msg += "\nAuto band. Nayi video ka link daalkar Video Bot chalao."
            tg(msg)
    else:
        srt = None
        if SUBTITLES:
            srt = WORK / "full.srt"
            write_srt(segments, 0, total, srt)
        out = OUT / "long_video.mp4"
        render(src, srt, out, 0, total, "long", pick_bgm(1))
        if a.upload:
            try:
                ok = post_part(out, base_title[:100], channels, org, "long")
            except Exception as ex:
                print(f"    Buffer error: {ex}", flush=True)
                ok = 0
            failed = ok == 0
        summary.append("### Video Bot result\n- Long video ban gayi.")
        if not a.upload:
            tg(f"🎬 {base_title}: long video ban gayi (Artifacts me).")
        elif failed:
            tg(f"⚠️ {base_title}: long video Buffer me nahi gayi.", failure=True)
        else:
            tg(f"✅ {base_title}: long video Buffer queue me gayi.")

    if not a.upload:
        print("Buffer skip (upload band hai). Files 'out/' folder / Artifacts me hain.", flush=True)

    print("\n" + "\n".join(summary), flush=True)
    write_summary(summary)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if isinstance(e.code, str):               # hamare saaf error sandesh (galat link, download fail...)
            tg("❌ Video Bot ruka: " + e.code[:600], failure=True)
        raise
