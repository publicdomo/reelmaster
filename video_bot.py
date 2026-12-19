#!/usr/bin/env python3
"""
Video Bot: YT/FB link -> subtitles -> 30 sec ke Shorts parts (ya Long video) -> YouTube + Buffer

Subtitle ke liye local faster-whisper use hota hai (koi paid API nahi).

Use:
  python video_bot.py --url "LINK" --mode short
  python video_bot.py --url "LINK" --mode short --title "Mera Title" --upload
  python video_bot.py --url "LINK" --mode long --upload

Title diya to har part ka title banega:  "Mera Title Part 1 #Shorts", "Mera Title Part 2 #Shorts" ...
Title nahi diya to video ka original title use hoga.
"""
import os
import re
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

PART_SEC = int(os.getenv("PART_SEC") or "30")     # Shorts ka ek part kitne second ka (default 30)
MIN_TAIL = 5                                      # isse chhota bacha hua tukda pichhle part me jod diya jata hai
WHISPER_MODEL = os.getenv("WHISPER_MODEL") or "small"
LANG = os.getenv("VIDEO_LANG") or None            # "hi" / "en" / khali = auto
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
    print(f"    File: {path.name} ({path.stat().st_size / 1e6:.1f} MB)")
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


def make_videos(src, segments, mode):
    total = duration(src)
    results = []
    if mode == "short":
        parts = split_points(total, PART_SEC)
        print(f"Total {total:.0f} sec -> {len(parts)} parts ({PART_SEC} sec ke)")
        for i, (start, end) in enumerate(parts, 1):
            srt = WORK / f"part{i}.srt"
            write_srt(segments, start, end, srt)
            out = OUT / f"short_{i:02}.mp4"
            print(f"   Part {i}/{len(parts)} bana raha hai...")
            render(src, srt, out, start, end - start, "short")
            results.append((out, i, len(parts)))
    else:
        srt = WORK / "full.srt"
        write_srt(segments, 0, total, srt)
        out = OUT / "long_video.mp4"
        render(src, srt, out, 0, total, "long")
        results.append((out, 0, 1))
    return results


# ---------- 4. Upload ----------
def youtube_upload(path, title, desc):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds = Credentials(
        None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
    )
    yt = build("youtube", "v3", credentials=creds)
    body = {
        "snippet": {"title": title[:100], "description": desc, "categoryId": "22"},
        "status": {"privacyStatus": os.getenv("PRIVACY") or "private",
                   "selfDeclaredMadeForKids": False},
    }
    req = yt.videos().insert(
        part="snippet,status", body=body,
        media_body=MediaFileUpload(str(path), chunksize=-1, resumable=True))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return f"https://youtu.be/{resp['id']}"


def buffer_post(text):
    token = os.getenv("BUFFER_TOKEN")
    ids = [p.strip() for p in os.getenv("BUFFER_PROFILE_IDS", "").split(",") if p.strip()]
    if not token or not ids:
        print("Buffer skip: BUFFER_TOKEN / BUFFER_PROFILE_IDS nahi mila")
        return
    for pid in ids:
        try:
            r = requests.post(
                "https://api.bufferapp.com/1/updates/create.json",
                data={"access_token": token, "profile_ids[]": pid, "text": text},
                timeout=60)
            print("Buffer:", r.status_code, r.text[:200])
        except requests.RequestException as e:
            print("Buffer error:", e)


def part_title(base, n):
    """'<Title> Part N #Shorts' - YouTube ki 100 akshar ki limit ke andar."""
    suffix = f" Part {n} #Shorts"
    return base[:100 - len(suffix)].rstrip() + suffix


# ---------- Main ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--mode", choices=["short", "long"], default="short")
    ap.add_argument("--title", default="", help="Apna title (khali = video ka original title)")
    ap.add_argument("--upload", action="store_true")
    a = ap.parse_args()

    print("1/4 Download...")
    src, orig_title = download(a.url)
    base_title = clean_title(a.title) or orig_title
    print(f"    Title: {base_title}")

    print("2/4 Subtitles (Whisper)...")
    segments = transcribe(src)

    print("3/4 Video ban raha hai...")
    videos = make_videos(src, segments, a.mode)

    if not a.upload:
        print("Upload skip. Files 'out/' folder me hain.")
        return

    need = ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"]
    missing = [k for k in need if not os.getenv(k)]
    if missing:
        print("Upload skip: ye secrets nahi mile ->", ", ".join(missing))
        print("Videos 'out/' folder / Artifacts me save hain.")
        return

    print("4/4 Upload...")
    for path, n, total in videos:
        if a.mode == "short":
            t = part_title(base_title, n)
            d = f"{base_title} - Part {n}/{total}\n\n#Shorts"
        else:
            t, d = base_title[:100], base_title
        try:
            link = youtube_upload(path, t, d)
        except Exception as e:                    # ek part fail ho to baaki chalte rahein
            print(f"YouTube upload fail ({path.name}): {e}")
            continue
        print("YouTube:", link)
        buffer_post(f"{t}\n{link}")


if __name__ == "__main__":
    main()
