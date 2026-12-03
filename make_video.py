import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import edge_tts
import requests

# ==========================================
# 1. CONFIGURATION & ENVIRONMENT VARIABLES
# ==========================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
SARVAM_API_KEY = os.environ.get("SARVAM_API_KEY", "").strip()

VIDEO_TOPIC = os.environ.get("VIDEO_TOPIC", "How Amul company started").strip()
VIDEO_LANGUAGE = os.environ.get("VIDEO_LANGUAGE", "Hindi").strip()
VIDEO_FORMAT = os.environ.get("VIDEO_FORMAT", "16:9").strip()
TARGET_DURATION = os.environ.get("TARGET_DURATION", "5 min").strip()

IS_SHORT = VIDEO_FORMAT == "9:16"
OUTPUT_DIR = "output"
WORK_DIR = "work"

os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(WORK_DIR, exist_ok=True)


def get_length_settings(duration_label: str, is_short: bool) -> dict:
    presets = {
        "30 sec": {"label": "30 seconds", "words": 70, "scenes": 4},
        "45 sec": {"label": "45 seconds", "words": 105, "scenes": 5},
        "60 sec": {"label": "60 seconds", "words": 140, "scenes": 6},
        "3 min":  {"label": "3 minutes", "words": 400, "scenes": 10},
        "5 min":  {"label": "5 minutes", "words": 680, "scenes": 14},
        "10 min": {"label": "10 minutes", "words": 1350, "scenes": 22},
        "15 min": {"label": "15 minutes", "words": 2000, "scenes": 30},
    }
    if duration_label in presets:
        return presets[duration_label]
    return {"label": "50 seconds", "words": 120, "scenes": 6} if is_short else {"label": "5 minutes", "words": 680, "scenes": 14}


LENGTH_CFG = get_length_settings(TARGET_DURATION, IS_SHORT)

CONFIG = {
    "width": 1080 if IS_SHORT else 1920,
    "height": 1920 if IS_SHORT else 1080,
    "img_width": 576 if IS_SHORT else 1024,
    "img_height": 1024 if IS_SHORT else 576,
    "target_scenes": LENGTH_CFG["scenes"],
    "target_words": LENGTH_CFG["words"],
    "target_duration": LENGTH_CFG["label"],
    "font_size": 54 if IS_SHORT else 42,
    "margin_v": 420 if IS_SHORT else 90,
    "fps": 30,
}


# ==========================================
# 2. SCRIPT GENERATION (GEMINI FLASH-LITE / FLASH)
# ==========================================
def build_full_script_prompt(topic: str, language: str, is_short: bool) -> str:
    framing_note = (
        "vertical 9:16 portrait framing, centered subject, safe top/bottom margins"
        if is_short
        else "wide 16:9 widescreen documentary framing"
    )
    format_rule = (
        f"Start Scene 1 with a 2-second curiosity hook or myth-busting line, keep pacing crisp, and end Scene {CONFIG['target_scenes']} with a strong closing line or comment question."
        if is_short
        else f"Structure across {CONFIG['target_scenes']} scenes covering Hook, Origin, Turning Point, Hidden Details, and Legacy in a calm, authoritative documentary voice."
    )

    return f"""
You are an expert documentary scriptwriter in the calm, deeply researched style of '@TheQuietStoryHQ'.
Write a complete, single-part script on the topic: "{topic}".
Language for narration and on-screen text: {language}.

STRICT LENGTH & STRUCTURE RULES:
1. Target spoken duration: {CONFIG['target_duration']} (approximately {CONFIG['target_words']} spoken words total).
2. Divide the script into EXACTLY {CONFIG['target_scenes']} scenes.
3. {format_rule}
4. For EVERY scene, provide:
   - "scene_number": integer (1 to {CONFIG['target_scenes']})
   - "narration": exact spoken voiceover text in {language}
   - "subtitle_text": short, clear on-screen caption in {language}
   - "image_prompt": detailed English visual prompt for {framing_note} (cinematic documentary lighting, photorealistic, no text or watermarks)

Return ONLY valid JSON matching this exact schema:
{{
  "title": "Engaging YouTube title",
  "description": "Clear video summary + relevant hashtags",
  "scenes": [
    {{
      "scene_number": 1,
      "narration": "...",
      "subtitle_text": "...",
      "image_prompt": "..."
    }}
  ]
}}
""".strip()


def generate_script(topic: str, language: str, is_short: bool) -> dict:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is missing in GitHub Secrets.")

    prompt = build_full_script_prompt(topic, language, is_short)
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.7,
            "responseMimeType": "application/json",
        },
    }

    # Prioritizing free-tier Flash-Lite and Flash models first
    models = [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
    ]
    api_versions = ["v1beta", "v1"]

    last_error = None
    for version in api_versions:
        for model in models:
            url = f"https://generativelanguage.googleapis.com/{version}/models/{model}:generateContent?key={GEMINI_API_KEY}"
            try:
                resp = requests.post(url, json=payload, timeout=120)
                if resp.status_code in (400, 404):
                    print(f"[WARN] {version}/{model} returned {resp.status_code}, trying next...")
                    continue
                if resp.status_code == 429:
                    print(f"[WARN] Rate limited (429) on {version}/{model}, waiting briefly...")
                    time.sleep(5)
                    continue
                resp.raise_for_status()
                raw_text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip())
                print(f"[INFO] Script generated using {version}/{model}")
                return json.loads(cleaned)
            except Exception as e:
                last_error = e
                print(f"[WARN] Failed with {version}/{model}: {e}")

    raise RuntimeError(f"All Gemini Flash-Lite / Flash endpoints failed. Last error: {last_error}")


# ==========================================
# 3. VOICEOVER (SARVAM AI + EDGE-TTS FALLBACK)
# ==========================================
def split_text_chunks(text: str, max_chars: int = 450) -> list[str]:
    sentences = re.split(r"(?<=[।.!?])\s+", text.strip())
    chunks, current = [], ""
    for s in sentences:
        if len(current) + len(s) + 1 <= max_chars:
            current = f"{current} {s}".strip()
        else:
            if current:
                chunks.append(current)
            current = s
    if current:
        chunks.append(current)
    return chunks


def generate_sarvam_voiceover(text: str, output_wav: str, speaker: str = "arvind", pace: float = 0.92):
    url = "https://api.sarvam.ai/text-to-speech"
    headers = {
        "api-subscription-key": SARVAM_API_KEY,
        "Content-Type": "application/json",
    }
    chunks = split_text_chunks(text, max_chars=450)
    temp_files = []

    with tempfile.TemporaryDirectory() as tmpdir:
        for idx, chunk in enumerate(chunks):
            payload = {
                "inputs": [chunk],
                "target_language_code": "hi-IN",
                "speaker": speaker,
                "pace": pace,
                "speech_sample_rate": 22050,
                "enable_preprocessing": True,
                "model": "bulbul:v2",
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=60)
            resp.raise_for_status()
            audio_b64 = resp.json()["audios"][0]
            chunk_path = os.path.join(tmpdir, f"part_{idx:03d}.wav")
            with open(chunk_path, "wb") as f:
                f.write(base64.b64decode(audio_b64))
            temp_files.append(chunk_path)

        if len(temp_files) == 1:
            shutil.copy(temp_files[0], output_wav)
        else:
            concat_list = os.path.join(tmpdir, "concat.txt")
            with open(concat_list, "w", encoding="utf-8") as f:
                for path in temp_files:
                    f.write(f"file '{path}'\n")
            subprocess.run(
                ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_list, "-c", "copy", output_wav],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


async def _edge_tts_save(text: str, voice: str, output_mp3: str):
    communicate = edge_tts.Communicate(text, voice, rate="-6%")
    await communicate.save(output_mp3)


def generate_voiceover(text: str, output_wav: str, language: str):
    if language.lower() == "hindi" and SARVAM_API_KEY:
        try:
            generate_sarvam_voiceover(text, output_wav)
            return
        except Exception as e:
            print(f"[WARN] Sarvam AI failed ({e}), falling back to Edge-TTS...")

    voice = "hi-IN-MadhurNeural" if language.lower() == "hindi" else "en-US-AndrewNeural"
    tmp_mp3 = output_wav.replace(".wav", ".mp3")
    asyncio.run(_edge_tts_save(text, voice, tmp_mp3))
    subprocess.run(
        ["ffmpeg", "-y", "-i", tmp_mp3, "-ar", "22050", "-ac", "1", output_wav],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def get_audio_duration(audio_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", audio_path,
    ]
    out = subprocess.check_output(cmd).decode().strip()
    return max(float(out), 2.0)

# ==========================================
# 4. IMAGE GENERATION (CLOUDFLARE WORKERS AI)
# ==========================================
def generate_cloudflare_image(prompt: str, save_path: str) -> bool:
    if not CF_ACCOUNT_ID or not CF_API_TOKEN:
        return False

    model = "@cf/black-forest-labs/flux-1-schnell"
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{model}"
    headers = {
        "Authorization": f"Bearer {CF_API_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "prompt": prompt,
        "width": CONFIG["img_width"],
        "height": CONFIG["img_height"],
    }

    for attempt in range(3):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=90)
            if resp.status_code == 200:
                content_type = resp.headers.get("Content-Type", "")
                if "image" in content_type:
                    with open(save_path, "wb") as f:
                        f.write(resp.content)
                    return True
                data = resp.json()
                b64_img = data.get("result", {}).get("image")
                if b64_img:
                    with open(save_path, "wb") as f:
                        f.write(base64.b64decode(b64_img))
                    return True
            print(f"[WARN] Cloudflare AI attempt {attempt + 1} status {resp.status_code}: {resp.text[:140]}")
            time.sleep(5)
        except Exception as e:
            print(f"[WARN] Cloudflare AI error: {e}")
            time.sleep(5)
    return False


def prepare_canvas_image(raw_img: str, framed_img: str):
    w, h = CONFIG["width"], CONFIG["height"]
    vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    cmd = ["ffmpeg", "-y", "-i", raw_img, "-vf", vf, "-frames:v", "1", framed_img]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def create_fallback_image(framed_img: str):
    w, h = CONFIG["width"], CONFIG["height"]
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c=#121212:s={w}x{h}", "-frames:v", "1", framed_img],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# ==========================================
# 5. SUBTITLE (.ASS) & SCENE RENDERING
# ==========================================
def write_scene_ass_subtitle(text: str, duration: float, ass_path: str):
    w, h = CONFIG["width"], CONFIG["height"]
    fs = CONFIG["font_size"]
    mv = CONFIG["margin_v"]
    end_h = int(duration // 3600)
    end_m = int((duration % 3600) // 60)
    end_s = duration % 60
    end_ts = f"{end_h}:{end_m:02d}:{end_s:05.2f}"
    safe_text = text.replace("\n", " ").replace("{", "").replace("}", "")

    ass_content = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Noto Sans Devanagari,{fs},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,3,3,0,2,60,60,{mv},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,{end_ts},Default,,0,0,0,,{safe_text}
"""
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(ass_content)


def render_scene_clip(framed_img: str, audio_path: str, subtitle_text: str, output_mp4: str):
    duration = get_audio_duration(audio_path) + 0.35
    fps = CONFIG["fps"]
    frames = int(duration * fps)
    w, h = CONFIG["width"], CONFIG["height"]

    ass_path = output_mp4.replace(".mp4", ".ass")
    write_scene_ass_subtitle(subtitle_text, duration, ass_path)

    vf = (
        f"zoompan=z='min(zoom+0.0005,1.12)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps},"
        f"vignette=PI/6,"
        f"ass='{ass_path}'"
    )

    cmd = [
        "ffmpeg", "-y",
        "-loop", "1", "-i", framed_img,
        "-i", audio_path,
        "-vf", vf,
        "-af", "apad=pad_dur=0.35",
        "-t", f"{duration:.2f}",
        "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        output_mp4,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ==========================================
# 6. MAIN PIPELINE
# ==========================================
def main():
    print(f"Generating {VIDEO_FORMAT} ({TARGET_DURATION}) {VIDEO_LANGUAGE} script for: {VIDEO_TOPIC}")
    script_data = generate_script(VIDEO_TOPIC, VIDEO_LANGUAGE, IS_SHORT)

    meta_path = os.path.join(OUTPUT_DIR, "metadata.txt")
    with open(meta_path, "w", encoding="utf-8") as f:
        f.write(f"TITLE:\n{script_data.get('title', VIDEO_TOPIC)}\n\n")
        f.write(f"DESCRIPTION:\n{script_data.get('description', '')}\n")

    scene_clips = []
    for scene in script_data.get("scenes", []):
        num = scene["scene_number"]
        print(f"Processing Scene {num}...")

        audio_path = os.path.join(WORK_DIR, f"scene_{num:02d}.wav")
        raw_img = os.path.join(WORK_DIR, f"scene_{num:02d}_raw.jpg")
        framed_img = os.path.join(WORK_DIR, f"scene_{num:02d}_framed.jpg")
        clip_path = os.path.join(WORK_DIR, f"scene_{num:02d}.mp4")

        generate_voiceover(scene["narration"], audio_path, VIDEO_LANGUAGE)

        got_image = generate_cloudflare_image(scene.get("image_prompt", VIDEO_TOPIC), raw_img)
        if got_image:
            prepare_canvas_image(raw_img, framed_img)
        else:
            create_fallback_image(framed_img)

        render_scene_clip(framed_img, audio_path, scene.get("subtitle_text", ""), clip_path)
        scene_clips.append(clip_path)

    concat_file = os.path.join(WORK_DIR, "final_concat.txt")
    with open(concat_file, "w", encoding="utf-8") as f:
        for clip in scene_clips:
            f.write(f"file '{os.path.abspath(clip)}'\n")

    safe_slug = re.sub(r"[^a-zA-Z0-9]+", "_", VIDEO_TOPIC).strip("_")[:40]
    dur_slug = re.sub(r"\s+", "", TARGET_DURATION)
    final_mp4 = os.path.join(OUTPUT_DIR, f"{safe_slug}_{VIDEO_FORMAT.replace(':', 'x')}_{dur_slug}.mp4")

    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_file, "-c", "copy", final_mp4],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print(f"Done! Final video saved to: {final_mp4}")


if __name__ == "__main__":
    main()
                    
