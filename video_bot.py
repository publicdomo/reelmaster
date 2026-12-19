#!/usr/bin/env python3
"""
Video Bot: YT/FB link -> subtitles -> Shorts parts ya Long video -> YouTube + Buffer
Bina Gemini/Groq API ke. Subtitle ke liye local faster-whisper use hota hai.

Use:
  python video_bot.py --url "LINK" --mode short
  python video_bot.py --url "LINK" --mode long --upload
"""
import os
import argparse
import subprocess
from pathlib import Path

import re
import requests
import yt_dlp
from faster_whisper import WhisperModel

WORK = Path("work")
OUT = Path("out")
WORK.mkdir(exist_ok=True)
OUT.mkdir(exist_ok=True)

PART_SEC = int(os.getenv("PART_SEC", "55"))      # Shorts ka ek part kitne second ka
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "small")
LANG = os.getenv("VIDEO_LANG") or None            # "hi" / "en" / khali = auto
FONT = "Noto Sans Devanagari"


def run(cmd):
    subprocess.run(cmd, check=True)


# ---------- 1. Download ----------
import re

def download(url):
    url = url.strip().strip('"').strip("'")
    if not re.match(r"^https?://", url):
        raise SystemExit(f"Galat link: {url!r}. Poora link daalo, https:// ke saath.")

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
        raise SystemExit(f"Download fail: {e}\nLink check karo (video public hai? link poora hai?)")
    return WORK / "source.mp4", info.get("title", "Video")


def duration(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(path)])
    return float(out.strip())


# ---------- 2. Subtitles (local Whisper) ----------
def transcribe(video):
    model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    segs, _ = model.transcribe(str(video), language=LANG, vad_filter=True)
    return [(s.start, s.end, s.text.strip()) for s in segs]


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
        vf = "crop=ih*9/16:ih,scale=1080:1920"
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


def make_videos(src, segments, mode):
    total = duration(src)
    results = []
    if mode == "short":
        count, start = 1, 0.0
        while start < total:
            end = min(start + PART_SEC, total)
            if end - start < 5:                    # bahut chhota tukda chhod do
                break
            srt = WORK / f"part{count}.srt"
            write_srt(segments, start, end, srt)
            out = OUT / f"short_{count:02}.mp4"
            render(src, srt, out, start, end - start, "short")
            results.append((out, count))
            start, count = end, count + 1
    else:
        srt = WORK / "full.srt"
        write_srt(segments, 0, total, srt)
        out = OUT / "long_video.mp4"
        render(src, srt, out, 0, total, "long")
        results.append((out, 0))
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
        "status": {"privacyStatus": os.getenv("PRIVACY", "private"),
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
        r = requests.post(
            "https://api.bufferapp.com/1/updates/create.json",
            data={"access_token": token, "profile_ids[]": pid, "text": text},
            timeout=60)
        print("Buffer:", r.status_code, r.text[:200])


# ---------- Main ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--mode", choices=["short", "long"], required=True)
    ap.add_argument("--upload", action="store_true")
    a = ap.parse_args()

    print("1/4 Download...")
    src, title = download(a.url)
    print("2/4 Subtitles (Whisper)...")
    segments = transcribe(src)
    print("3/4 Video ban raha hai...")
    videos = make_videos(src, segments, a.mode)

    if not a.upload:
        print("Upload skip. Files 'out/' folder me hain.")
        return

    print("4/4 Upload...")
    for path, n in videos:
        if a.mode == "short":
            t = f"{title} Part {n} #Shorts"
            d = f"{title} - Part {n}\n\n#Shorts"
        else:
            t, d = title, title
        link = youtube_upload(path, t, d)
        print("YouTube:", link)
        buffer_post(f"{t}\n{link}")


if __name__ == "__main__":
    main()
