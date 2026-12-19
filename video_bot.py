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
LANG = os.getenv("VIDEO_LANG") or None    # "hi" / "en" / khali = auto
FONT = "Noto Sans Devanagari"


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


def render(src, srt, out, start, length, mode):
    if mode == "short":
        # kisi bhi size ki video ko 9:16 (1080x1920) me bharo, beech se crop
        vf = ("scale=1080:1920:force_original_aspect_ratio=increase,"
              "crop=1080:1920")
        st = style(14, 70)
    else:
        vf = ("scale=1920:1080:force_original_aspect_ratio=decrease,"
              "pad=1920:1080:(ow-iw)/2:(oh-ih)/2")
        st = style(12, 20)
    vf += f",subtitles={srt}:force_style='{st}'"
    run(["ffmpeg", "-y", "-loglevel", "error",
         "-ss", str(start), "-t", str(length), "-i", str(src),
         "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
         "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)])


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
    kind = "reel" if mode == "short" else "post"
    if service == "instagram":
        return f"instagram: {{ type: {kind}, shouldShareToFeed: true }}"
    if service == "facebook":
        return f"facebook: {{ type: {kind} }}"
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
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--mode", choices=["short", "long"], default="short")
    ap.add_argument("--title", default="", help="Apna title (khali = video ka original title)")
    ap.add_argument("--upload", action="store_true", help="Buffer queue me bhi daalo")
    a = ap.parse_args()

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

    print("1/4 Download...", flush=True)
    src, orig_title = download(a.url)
    base_title = clean_title(a.title) or orig_title
    print(f"    Title: {base_title}", flush=True)

    print("2/4 Subtitles (Whisper)...", flush=True)
    segments = transcribe(src)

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
            srt = WORK / f"part{n}.srt"
            write_srt(segments, s, e, srt)
            out = OUT / f"short_{n:02}.mp4"
            print(f"   Part {n}/{n_total} bana raha hai...", flush=True)
            render(src, srt, out, s, e - s, "short")
            if a.upload:
                try:
                    ok = post_part(out, part_title(base_title, n), channels, org, "short")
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
    else:
        srt = WORK / "full.srt"
        write_srt(segments, 0, total, srt)
        out = OUT / "long_video.mp4"
        render(src, srt, out, 0, total, "long")
        if a.upload:
            try:
                ok = post_part(out, base_title[:100], channels, org, "long")
            except Exception as ex:
                print(f"    Buffer error: {ex}", flush=True)
                ok = 0
            failed = ok == 0
        summary.append("### Video Bot result\n- Long video ban gayi.")

    if not a.upload:
        print("Buffer skip (upload band hai). Files 'out/' folder / Artifacts me hain.", flush=True)

    print("\n" + "\n".join(summary), flush=True)
    write_summary(summary)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
