import os
import re
import json
import time
import asyncio
import subprocess
import requests
import gdown
import edge_tts
from google import genai

# Runtime Inputs & Secrets (supports both manual workflow_dispatch and automatic schedule)
VIDEO_URL = (
    os.environ.get("VIDEO_URL", "").strip()
    or os.environ.get("DEFAULT_VIDEO_URL", "").strip()
)
CAMPAIGN_NOTES = (
    os.environ.get("CAMPAIGN_NOTES", "").strip()
    or os.environ.get("DEFAULT_CAMPAIGN_NOTES", "").strip()
)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

# Built-in GitHub Actions environment variables
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "").strip()

# Buffer & Telegram Credentials
BUFFER_API_KEY = os.environ.get("BUFFER_API_KEY", "").strip()
BUFFER_CHANNEL_IDS = os.environ.get("BUFFER_CHANNEL_IDS", "").strip()
BUFFER_WEBHOOK_URL = os.environ.get("BUFFER_WEBHOOK_URL", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

CLIPS_PER_RUN = max(1, int(os.environ.get("CLIPS_PER_RUN", "4").strip() or "4"))
USED_VIDEOS_FILE = "used_videos.txt"
VOICE_NAME = "en-US-BrianNeural"
DRIVE_DIR = "drive_footage"
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".m4v")


def load_usage_history() -> dict[str, list[tuple[int, int]]]:
    """
    Parses used_videos.txt into a mapping of:
      video_key -> list of (start_sec, end_sec) intervals already extracted.
    Legacy entries without '|start-end' are treated as [(0, 999999)].
    """
    history: dict[str, list[tuple[int, int]]] = {}
    if not os.path.exists(USED_VIDEOS_FILE):
        return history

    with open(USED_VIDEOS_FILE, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            if "|" in line:
                key, span = line.rsplit("|", 1)
                match = re.match(r"^(\d+)-(\d+)$", span.strip())
                if match:
                    history.setdefault(key, []).append((int(match.group(1)), int(match.group(2))))
                    continue
            history.setdefault(line, []).append((0, 999999))
    return history


def get_used_intervals(
    history: dict[str, list[tuple[int, int]]], tracking_key: str, fname: str
) -> list[tuple[int, int]]:
    return history.get(tracking_key, []) + history.get(fname, [])


def save_used_segment(item_key: str, start_sec: int, end_sec: int, total_duration: int) -> None:
    """
    Logs the exact clipped interval so videos > 2 min (120s) can be reused
    for non-overlapping segments, while short videos (<= 120s) are retired after 1 clip.
    """
    with open(USED_VIDEOS_FILE, "a", encoding="utf-8") as f:
        if total_duration > 120:
            f.write(f"{item_key}|{start_sec}-{end_sec}\n")
        else:
            f.write(f"{item_key}\n")


def extract_drive_id(url: str) -> str:
    match = re.search(r"(?:/d/|id=|/folders/)([a-zA-Z0-9_-]{15,})", url)
    return match.group(1) if match else ""


def send_telegram_alert(message: str) -> None:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
    except Exception as e:
        print(f"Telegram alert warning: {e}")


def get_video_duration(video_path: str) -> int:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return max(10, int(float(res.stdout.strip())))


def is_video_exhausted(intervals: list[tuple[int, int]], duration_sec: int) -> bool:
    if not intervals:
        return False
    if any(end >= 999999 for _, end in intervals):
        return True
    if duration_sec <= 120:
        return len(intervals) >= 1
    max_clips = min(15, max(2, duration_sec // 45))
    return len(intervals) >= max_clips


def download_from_google_drive(
    drive_url: str, history: dict[str, list[tuple[int, int]]]
) -> tuple[str, str, int, list[tuple[int, int]]]:
    if not drive_url:
        raise ValueError(
            "VIDEO_URL and DEFAULT_VIDEO_URL are both empty. Add DEFAULT_VIDEO_URL in GitHub Secrets."
        )

    os.makedirs(DRIVE_DIR, exist_ok=True)
    drive_id = extract_drive_id(drive_url)

    if "/folders/" in drive_url:
        folder_entries = []
        try:
            folder_entries = (
                gdown.download_folder(
                    url=drive_url,
                    output=DRIVE_DIR,
                    quiet=True,
                    use_cookies=False,
                    skip_download=True,
                )
                or []
            )
        except Exception as e:
            print(f"Note: Folder metadata scan warning ({e})")

        if folder_entries:
            print(f"Discovered {len(folder_entries)} total items in Drive folder tree.")
            candidates = []
            for item in folder_entries:
                file_id = getattr(item, "id", None)
                rel_path = getattr(item, "path", "") or ""
                fname = os.path.basename(rel_path)
                if not file_id or not fname.lower().endswith(VIDEO_EXTS):
                    continue

                tracking_key = f"{drive_id}:{fname}" if drive_id else fname
                intervals = get_used_intervals(history, tracking_key, fname)
                if any(end >= 999999 for _, end in intervals):
                    continue

                candidates.append((len(intervals), file_id, rel_path, fname, tracking_key, intervals))

            candidates.sort(key=lambda x: x[0])

            for clip_count, file_id, rel_path, fname, tracking_key, intervals in candidates:
                out_path = os.path.join(DRIVE_DIR, fname)

                # Reuse file already downloaded earlier in the same batch run
                if os.path.exists(out_path) and os.path.getsize(out_path) > 10_000:
                    dur = get_video_duration(out_path)
                    if not is_video_exhausted(intervals, dur):
                        print(f"Reusing cached Drive video ({clip_count} prior clips): {rel_path}")
                        return out_path, tracking_key, dur, intervals
                    continue

                file_url = f"https://drive.google.com/uc?id={file_id}"
                print(f"Downloading Drive video ({clip_count} prior clips): {rel_path}")
                try:
                    gdown.download(url=file_url, output=out_path, quiet=False)
                    if os.path.exists(out_path) and os.path.getsize(out_path) > 10_000:
                        dur = get_video_duration(out_path)
                        if is_video_exhausted(intervals, dur):
                            print(f"Skipping {fname}: reached max clips for {dur}s duration.")
                            os.remove(out_path)
                            continue
                        return out_path, tracking_key, dur, intervals
                except Exception as e:
                    print(f"Skipping {fname} (Google Drive rate limit or access block: {e})")
                if os.path.exists(out_path):
                    os.remove(out_path)

            raise RuntimeError(
                "All videos in your Google Drive queue folder have reached their clip limit or are rate-limited. "
                "Copy new videos into your Drive queue folder."
            )

        try:
            gdown.download_folder(
                url=drive_url,
                output=DRIVE_DIR,
                quiet=False,
                use_cookies=False,
            )
        except Exception as e:
            print(f"Note: Folder download stopped partway ({e}), checking already-downloaded files...")
    else:
        unique_name = f"drive_{drive_id}.mp4" if drive_id else f"drive_{int(time.time())}.mp4"
        out_path = os.path.join(DRIVE_DIR, unique_name)
        if not (os.path.exists(out_path) and os.path.getsize(out_path) > 10_000):
            direct_url = f"https://drive.google.com/uc?id={drive_id}" if drive_id else drive_url
            gdown.download(url=direct_url, output=out_path, quiet=False)

    files = []
    for root, _, filenames in os.walk(DRIVE_DIR):
        for fn in filenames:
            if fn.lower().endswith(VIDEO_EXTS):
                files.append(os.path.join(root, fn))
    files = sorted(set(files))

    if not files:
        raise RuntimeError("No downloadable video files were retrieved from that Google Drive URL.")

    for path in files:
        fname = os.path.basename(path)
        tracking_key = f"{drive_id}:{fname}" if ("/folders/" in drive_url and drive_id) else fname
        intervals = get_used_intervals(history, tracking_key, fname)
        dur = get_video_duration(path)
        if not is_video_exhausted(intervals, dur):
            return path, tracking_key, dur, intervals

    first_dur = get_video_duration(files[0])
    return files[0], os.path.basename(files[0]), first_dur, []


def call_gemini_with_retry(client: genai.Client, contents: list, prompt: str):
    candidate_models = [
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.5-flash",
    ]
    backoff_seconds = [4, 8, 12, 15]
    response = None
    last_err = None

    for attempt, wait_sec in enumerate(backoff_seconds, start=1):
        model_name = candidate_models[(attempt - 1) % len(candidate_models)]
        try:
            print(f"Calling {model_name} (attempt {attempt}/{len(backoff_seconds)})...")
            response = client.models.generate_content(
                model=model_name,
                contents=[*contents, prompt],
                config={"response_mime_type": "application/json"},
            )
            break
        except Exception as e:
            last_err = e
            print(f"Model {model_name} busy/unavailable ({e}). Waiting {wait_sec}s before retry...")
            time.sleep(wait_sec)

    if response is None:
        raise RuntimeError(f"All Gemini attempts failed after retries: {last_err}")

    return json.loads(response.text)


def find_non_overlapping_start(
    proposed_start: int,
    clip_len: int,
    max_start: int,
    used_intervals: list[tuple[int, int]],
) -> int:
    def overlaps(s: int) -> bool:
        e = s + clip_len
        for u_start, u_end in used_intervals:
            if s < (u_end + 10) and e > max(0, u_start - 10):
                return True
        return False

    if not overlaps(proposed_start):
        return proposed_start

    for candidate in range(0, max_start + 1, 5):
        if not overlaps(candidate):
            return candidate
    return proposed_start


def analyze_video_with_gemini(
    video_path: str,
    duration_sec: int,
    sponsor_notes: str,
    used_intervals: list[tuple[int, int]],
) -> dict:
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY secret is missing in GitHub Repository Secrets.")

    client = genai.Client(api_key=GEMINI_API_KEY, http_options={"timeout": 90_000})

    analyze_window = min(duration_sec, 1500)
    sample_audio = "drive_audio.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-t",
            str(analyze_window),
            "-i",
            video_path,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "24k",
            sample_audio,
        ],
        check=True,
    )

    uploaded = client.files.upload(file=sample_audio)
    upload_deadline = time.time() + 90
    while uploaded.state.name == "PROCESSING":
        if time.time() > upload_deadline:
            raise TimeoutError("Timed out waiting for Gemini File API processing.")
        time.sleep(2)
        uploaded = client.files.get(name=uploaded.name)

    min_sec = min(24, analyze_window)
    clip_len = min(30, max(min_sec, 28), analyze_window)
    max_start = max(0, analyze_window - clip_len)

    if used_intervals:
        blocked_str = ", ".join(f"{s}s to {e}s" for s, e in used_intervals if e < 999999)
        exclusion_rule = (
            f"CRITICAL EXCLUSION RULE: These timestamp ranges were ALREADY extracted in earlier posts: [{blocked_str}]. "
            "You MUST choose a completely DIFFERENT, non-overlapping segment from another part of the video!"
        )
    else:
        exclusion_rule = "This is the first clip extracted from this video—pick the strongest viral hook anywhere in the audio."

    if sponsor_notes:
        monetization_instructions = (
            f"SPONSORED CAMPAIGN MODE: Follow these exact sponsor rules/codes: {sponsor_notes}. "
            "Include '#ad' in overlay_tag, title, and caption."
        )
    else:
        monetization_instructions = (
            "ORGANIC MONETIZATION MODE (No active sponsor): Do NOT mention any promo codes or '#ad'. "
            "Focus 100% on high-retention viral storytelling, curiosity hooks, and actionable financial wisdom. "
            "Set overlay_tag to '@capitaldecoded13'."
        )

    prompt = f"""
You are an elite viral short-form editor for @capitaldecoded13 covering ALL finance niches:
- Trading (Forex, Gold/XAUUSD, Futures, Options, Prop Firms, Technical Analysis)
- Investing & Wealth (Stocks, Dividends, Real Estate, Macro Economics, Psychology of Money)
- Business & Cashflow (Entrepreneurship, AI Automation, Side Hustles, High-Income Skills)

Listen to this audio track (total duration {analyze_window}s):
1. Automatically detect the exact finance sub-niche discussed in the audio.
2. {exclusion_rule}
3. Pick ONE fresh, highest-retention spoken segment between {min_sec} and {clip_len} seconds (start_sec between 0 and {max_start}) that starts immediately on a strong hook, bold claim, or emotional turning point. Avoid static policy/terms screens.
4. Determine if the selected segment has clear spoken narration/dialogue (`has_speech`: true or false).
5. Apply these monetization rules:
{monetization_instructions}

Return ONLY valid JSON with these exact keys:
{{
  "detected_niche": "<2-4 word finance sub-niche, e.g. Gold & Forex Trading, Dividend Investing, Wealth Mindset>",
  "start_sec": <integer start timestamp in seconds between 0 and {max_start}>,
  "duration_sec": <integer between {min_sec} and {clip_len}>,
  "has_speech": <boolean true if human voice speaks clearly in this segment, false if silent/music only>,
  "top_hook": "<short, bold 4-6 word uppercase screen hook under 32 chars, e.g. WHY 90% OF TRADERS FAIL>",
  "overlay_tag": "<short disclosure badge under 28 chars, e.g. @capitaldecoded13 or #ad | Code XYZ>",
  "title": "<punchy YouTube Shorts title under 75 chars with #Shorts>",
  "fallback_voiceover": "<punchy 65-75 word US English narration used ONLY if has_speech is false>",
  "caption": "<viral caption for Shorts/TikTok/Reels with a thought-provoking CTA question and 5-7 targeted niche hashtags>"
}}
"""
    raw_data = call_gemini_with_retry(client, [uploaded], prompt)
    if isinstance(raw_data, list):
        data = raw_data[0] if (raw_data and isinstance(raw_data[0], dict)) else {}
    elif isinstance(raw_data, dict):
        data = raw_data
    else:
        data = {}

    chosen_dur = max(min_sec, min(analyze_window, int(data.get("duration_sec", clip_len))))
    raw_start = max(0, min(max_start, int(data.get("start_sec", 0))))
    safe_start = find_non_overlapping_start(raw_start, chosen_dur, max_start, used_intervals)

    data["start_sec"] = safe_start
    data["duration_sec"] = chosen_dur
    return data


async def generate_voiceover(text: str, out_mp3: str) -> None:
    communicate = edge_tts.Communicate(text, VOICE_NAME, rate="+5%")
    await communicate.save(out_mp3)


def prepare_clip_audio(
    source_path: str,
    start_sec: int,
    duration_sec: int,
    has_speech: bool,
    fallback_script: str,
    out_audio_wav: str,
) -> float:
    if has_speech:
        raw_clip_wav = "raw_clip_audio.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                str(start_sec),
                "-t",
                str(duration_sec),
                "-i",
                source_path,
                "-vn",
                "-af",
                "silenceremove=start_periods=1:start_duration=0.1:start_threshold=-42dB:detection=peak,loudnorm=I=-14:TP=-1.5:LRA=11",
                "-ar",
                "44100",
                "-ac",
                "2",
                raw_clip_wav,
            ],
            check=True,
        )
        extracted_dur = get_video_duration(raw_clip_wav)
        if extracted_dur >= 21:
            os.replace(raw_clip_wav, out_audio_wav)
            return float(extracted_dur)

    vo_mp3 = "fallback_vo.mp3"
    asyncio.run(generate_voiceover(fallback_script, vo_mp3))
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            vo_mp3,
            "-af",
            "loudnorm=I=-14:TP=-1.5:LRA=11",
            "-ar",
            "44100",
            "-ac",
            "2",
            out_audio_wav,
        ],
        check=True,
    )
    return float(max(21, min(duration_sec, get_video_duration(out_audio_wav))))


def format_ass_time(seconds: float) -> str:
    sec = max(0.0, float(seconds))
    hrs = int(sec // 3600)
    mins = int((sec % 3600) // 60)
    secs = sec % 60
    return f"{hrs}:{mins:02d}:{secs:05.2f}"


def generate_word_by_word_ass(audio_wav: str, clip_duration: float, ass_path: str) -> None:
    client = genai.Client(api_key=GEMINI_API_KEY, http_options={"timeout": 90_000})

    transcribe_mp3 = "clip_transcribe.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-i", audio_wav, "-ac", "1", "-ar", "16000", "-b:a", "32k", transcribe_mp3],
        check=True,
    )

    uploaded = client.files.upload(file=transcribe_mp3)
    deadline = time.time() + 60
    while uploaded.state.name == "PROCESSING":
        if time.time() > deadline:
            raise TimeoutError("Timed out uploading clip audio for caption alignment.")
        time.sleep(1.5)
        uploaded = client.files.get(name=uploaded.name)

    caption_prompt = f"""
Transcribe this {clip_duration:.1f}-second audio clip into rapid, high-retention short-form subtitle cues.
Rules:
- Break every sentence into short, punchy 2 to 3 word chunks (maximum 22 characters per chunk).
- Provide accurate `start` and `end` timestamps in seconds (between 0.0 and {clip_duration:.1f}) matching when the words are spoken.
- Ensure cues do not overlap (`next.start >= prev.end`).
- Uppercase all text for maximum visual punch.

Return ONLY valid JSON:
{{
  "cues": [
    {{"start": 0.0, "end": 0.8, "text": "WHY 90 PERCENT"}},
    {{"start": 0.8, "end": 1.6, "text": "OF TRADERS FAIL"}}
  ]
}}
"""
    res = call_gemini_with_retry(client, [uploaded], caption_prompt)
    if isinstance(res, list):
        cues = res
    elif isinstance(res, dict):
        cues = res.get("cues") or []
    else:
        cues = []

    ass_header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: PopCaption,DejaVu Sans,76,&H0000FFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,6,3,2,60,60,470,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [ass_header]
    last_end = 0.0

    for idx, cue in enumerate(cues):
        if not isinstance(cue, dict):
            continue
        raw_txt = str(cue.get("text", "")).strip().upper()
        clean_txt = re.sub(r"[{}\\]", "", raw_txt)
        if not clean_txt:
            continue

        start_t = max(last_end, float(cue.get("start", last_end)))
        end_t = max(start_t + 0.25, min(clip_duration, float(cue.get("end", start_t + 0.6))))
        if start_t >= clip_duration:
            break
        last_end = end_t

        color_tag = r"{\c&H0000FFFF&}" if idx % 2 == 0 else r"{\c&H00FFFFFF&}"
        lines.append(
            f"Dialogue: 0,{format_ass_time(start_t)},{format_ass_time(end_t)},PopCaption,,0,0,0,,{color_tag}{clean_txt}\n"
        )

    with open(ass_path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def render_vertical_clip(
    source_path: str,
    start_sec: int,
    duration_sec: int,
    top_hook: str,
    overlay_tag: str,
    audio_wav: str,
    ass_path: str,
    final_mp4: str,
) -> None:
    safe_hook = re.sub(r"[:'\"\\]", "", top_hook).strip().upper() or "FINANCE & TRADING SECRETS"
    safe_tag = re.sub(r"[:'\"\\]", "", overlay_tag).strip() or "@capitaldecoded13"

    filter_complex = (
        "[0:v]scale=270:480:force_original_aspect_ratio=increase,"
        "crop=270:480,boxblur=8:2,scale=1080:1920,eq=brightness=-0.24[bg];"
        "[0:v]crop=trunc(iw*0.80/2)*2:ih,scale=1080:1350:force_original_aspect_ratio=increase,"
        "crop=1080:1350[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,"
        f"drawtext=text='{safe_hook}':fontcolor=white:fontsize=52:"
        "box=1:boxcolor=black@0.85:boxborderw=20:x=(w-text_w)/2:y=230,"
        f"drawtext=text='{safe_tag}':fontcolor=white:fontsize=30:"
        "box=1:boxcolor=black@0.65:boxborderw=10:x=(w-text_w)/2:y=1545,"
        f"ass={ass_path}[v]"
    )

    ff_cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        str(start_sec),
        "-t",
        str(duration_sec),
        "-i",
        source_path,
        "-i",
        audio_wav,
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-map",
        "1:a",
        "-t",
        str(duration_sec),
        "-r",
        "30",
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-level",
        "4.1",
        "-pix_fmt",
        "yuv420p",
        "-preset",
        "ultrafast",
        "-crf",
        "22",
        "-c:a",
        "aac",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        final_mp4,
    ]
    subprocess.run(ff_cmd, check=True)


def host_temp_public_video(video_path: str) -> str:
    if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
        raise RuntimeError("GITHUB_TOKEN or GITHUB_REPOSITORY missing from GitHub Actions environment.")

    api_base = f"https://api.github.com/repos/{GITHUB_REPOSITORY}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    tag_name = "buffer-staging"

    rel_resp = requests.get(f"{api_base}/releases/tags/{tag_name}", headers=headers, timeout=30)
    if rel_resp.status_code == 200:
        release = rel_resp.json()
    else:
        create_resp = requests.post(
            f"{api_base}/releases",
            headers=headers,
            json={
                "tag_name": tag_name,
                "name": "Buffer Video Staging (Auto-Cleaned)",
                "body": "Ephemeral direct MP4 staging asset for Buffer ingestion.",
                "draft": False,
                "prerelease": True,
            },
            timeout=30,
        )
        create_resp.raise_for_status()
        release = create_resp.json()

    existing_assets = sorted(
        release.get("assets", []),
        key=lambda a: a.get("created_at", ""),
        reverse=True,
    )
    for asset in existing_assets[20:]:
        asset_id = asset.get("id")
        if asset_id:
            requests.delete(f"{api_base}/releases/assets/{asset_id}", headers=headers, timeout=20)

    asset_name = f"clip_{int(time.time())}.mp4"
    upload_url = f"https://uploads.github.com/repos/{GITHUB_REPOSITORY}/releases/{release['id']}/assets?name={asset_name}"
    with open(video_path, "rb") as f:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "Content-Type": "video/mp4",
            },
            data=f.read(),
            timeout=120,
        )
    up_resp.raise_for_status()
    download_url = up_resp.json().get("browser_download_url", "")
    if not download_url:
        raise RuntimeError(f"GitHub Release upload did not return browser_download_url: {up_resp.text}")

    time.sleep(2)
    print(f"Hosted direct MP4 via GitHub Release CDN: {download_url}")
    return download_url


def get_buffer_channel_services(headers: dict) -> dict:
    query = """
    query GetChannelServices {
      account {
        organizations {
          channels {
            id
            service
          }
        }
      }
    }
    """
    try:
        resp = requests.post(
            "https://api.buffer.com",
            headers=headers,
            json={"query": query},
            timeout=20,
        )
        orgs = ((resp.json().get("data") or {}).get("account") or {}).get("organizations") or []
        mapping = {}
        for org in orgs:
            for ch in org.get("channels") or []:
                mapping[ch["id"]] = str(ch.get("service", "")).lower()
        return mapping
    except Exception:
        return {}


def publish_to_buffer(public_video_url: str, title: str, caption: str, niche: str) -> str:
    if BUFFER_WEBHOOK_URL:
        resp = requests.post(
            BUFFER_WEBHOOK_URL,
            json={
                "video_url": public_video_url,
                "title": title,
                "caption": caption,
                "niche": niche,
            },
            timeout=30,
        )
        if resp.ok:
            return f"Sent to Buffer via Webhook (HTTP {resp.status_code})"
        raise RuntimeError(f"Buffer Webhook failed ({resp.status_code}): {resp.text}")

    if BUFFER_API_KEY and BUFFER_CHANNEL_IDS:
        channel_ids = [c.strip() for c in BUFFER_CHANNEL_IDS.split(",") if c.strip()]
        headers = {
            "Authorization": f"Bearer {BUFFER_API_KEY}",
            "Content-Type": "application/json",
        }
        channel_services = get_buffer_channel_services(headers)

        mutation = """
        mutation CreateVideoPost($input: CreatePostInput!) {
          createPost(input: $input) {
            ... on PostActionSuccess {
              post {
                id
              }
            }
            ... on MutationError {
              message
            }
          }
        }
        """
        results = []
        clean_title = (title or caption.split("\n")[0])[:95].strip() or "Finance & Trading Insights #Shorts"

        for ch_id in channel_ids:
            service = channel_services.get(ch_id, "")
            post_input = {
                "text": caption,
                "channelId": ch_id,
                "schedulingType": "automatic",
                "mode": "addToQueue",
                "assets": [
                    {
                        "video": {
                            "url": public_video_url,
                            "metadata": {"thumbnailOffset": 2000},
                        }
                    }
                ],
            }

            if service == "youtube":
                post_input["metadata"] = {
                    "youtube": {
                        "title": clean_title,
                        "categoryId": "27",
                    }
                }

            resp = requests.post(
                "https://api.buffer.com",
                headers=headers,
                json={"query": mutation, "variables": {"input": post_input}},
                timeout=30,
            )
            data = resp.json()
            create_res = (data.get("data") or {}).get("createPost") or {}

            if (
                "post" not in create_res
                and "YouTube posts require a title" in str(create_res)
                and "metadata" not in post_input
            ):
                post_input["metadata"] = {
                    "youtube": {
                        "title": clean_title,
                        "categoryId": "27",
                    }
                }
                resp = requests.post(
                    "https://api.buffer.com",
                    headers=headers,
                    json={"query": mutation, "variables": {"input": post_input}},
                    timeout=30,
                )
                data = resp.json()
                create_res = (data.get("data") or {}).get("createPost") or {}

            if "post" in create_res:
                results.append(f"{ch_id} ({service or 'channel'}): Queued (Post ID {create_res['post']['id']})")
            else:
                raise RuntimeError(f"Buffer GraphQL error on {ch_id}: {data}")
        return " | ".join(results)

    raise ValueError(
        "Missing Buffer credentials! Add either BUFFER_WEBHOOK_URL or (BUFFER_API_KEY + BUFFER_CHANNEL_IDS) in GitHub Secrets."
    )


def main() -> None:
    queued_summaries = []

    for clip_num in range(1, CLIPS_PER_RUN + 1):
        print(f"\n--- Generating Daily Batch Clip {clip_num}/{CLIPS_PER_RUN} ---")
        history = load_usage_history()
        source_path, tracking_key, total_duration, used_intervals = download_from_google_drive(
            VIDEO_URL, history
        )
        print(
            f"Selected from Google Drive: {tracking_key} ({total_duration}s) | "
            f"Prior clips extracted: {len(used_intervals)}"
        )

        plan = analyze_video_with_gemini(source_path, total_duration, CAMPAIGN_NOTES, used_intervals)
        niche = plan.get("detected_niche", "Finance & Wealth")
        title = plan.get("title", "Finance & Trading Breakdown #Shorts")
        has_speech = bool(plan.get("has_speech", True))
        start_sec = plan["start_sec"]
        clip_dur = plan["duration_sec"]
        print(
            f"Detected Niche: {niche} | Fresh Segment: {start_sec}s-{start_sec + clip_dur}s ({clip_dur}s) | "
            f"Native Speech: {has_speech}"
        )

        clip_audio_wav = "final_audio.wav"
        ass_subtitles = "captions.ass"
        final_file = "final_short.mp4"

        actual_dur = prepare_clip_audio(
            source_path,
            start_sec,
            clip_dur,
            has_speech,
            plan.get("fallback_voiceover", "Here is the trading rule 90 percent of traders miss."),
            clip_audio_wav,
        )
        generate_word_by_word_ass(clip_audio_wav, actual_dur, ass_subtitles)

        final_dur_int = int(max(21, round(actual_dur)))
        render_vertical_clip(
            source_path,
            start_sec,
            final_dur_int,
            plan.get("top_hook", "FINANCE & TRADING SECRETS"),
            plan.get("overlay_tag", "@capitaldecoded13"),
            clip_audio_wav,
            ass_subtitles,
            final_file,
        )

        public_clip_url = host_temp_public_video(final_file)
        buffer_status = publish_to_buffer(public_clip_url, title, plan["caption"], niche)

        save_used_segment(tracking_key, start_sec, start_sec + final_dur_int, total_duration)
        queued_summaries.append(
            f"{clip_num}. {title} ({tracking_key} @ {start_sec}s–{start_sec + final_dur_int}s)"
        )
        print(f"Batch Clip {clip_num}/{CLIPS_PER_RUN} Queued: {buffer_status}")

        if clip_num < CLIPS_PER_RUN:
            time.sleep(5)

    summary_block = "\n".join(queued_summaries)
    send_telegram_alert(
        f"🌅 Morning Batch Complete: {len(queued_summaries)} Clips Queued in Buffer!\n\n"
        f"{summary_block}\n\n"
        f"⏰ Scheduled for your 3:15 PM, 6:15 PM, 9:15 PM & 11:15 PM slots.\n"
        f"📲 Live post links will arrive here automatically as each slot publishes."
    )
    print(f"\n=== MORNING BATCH COMPLETE ({len(queued_summaries)} CLIPS) ===")


if __name__ == "__main__":
    main()
