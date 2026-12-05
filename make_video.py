#!/usr/bin/env python3
"""
Automated YouTube video pipeline for GitHub Actions.

Gemini (script JSON) -> assets/ or Cloudflare Workers AI (images) -> Sarvam / edge-tts / gTTS (voice)
-> FFmpeg (Ken Burns + captions + audio mix) -> YouTube Data API v3 upload.

Every stage has retries and fallbacks so one flaky API never kills the run.
"""
from __future__ import annotations

import asyncio
import base64
import glob
import io
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import traceback
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import requests
from PIL import Image, ImageOps, ImageStat

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
FPS = 30
TAIL_PAUSE = 0.35          # seconds of silence after each scene's narration
WORK_SCALE = 1.15          # smooth zoompan at 1.12x max zoom with faster rendering
ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "output"
ASSETS_DIR = ROOT / "assets"

DEFAULT_GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]


def env(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else default


def log(msg: str) -> None:
    print(msg, flush=True)


def backoff_sleep(attempt: int, base: float = 3.0, cap: float = 60.0) -> None:
    delay = min(cap, base * (2 ** (attempt - 1))) + random.uniform(0, 2)
    log(f"   ...waiting {delay:.1f}s before retry")
    time.sleep(delay)


TOPIC = env("TOPIC")
LANGUAGE = env("LANGUAGE", "English")
ASPECT = env("ASPECT_RATIO", "16:9")
VISUAL_STYLE = env("VISUAL_STYLE", "cinematic historical documentary illustration, moody lighting, clean composition, no text")
PRIVACY = env("PRIVACY_STATUS", "private")
IS_HINDI = LANGUAGE.lower().startswith("hi")
IS_VERTICAL = ASPECT.strip() == "9:16"

if IS_VERTICAL:
    W, H = 1080, 1920
    CF_W, CF_H = 576, 1024
else:
    W, H = 1920, 1080
    CF_W, CF_H = 1024, 576
WORK_W, WORK_H = int(W * WORK_SCALE), int(H * WORK_SCALE)


def parse_duration(raw: str) -> int:
    try:
        d = int(float(re.sub(r"[^\d.]", "", raw or "") or "60"))
    except ValueError:
        d = 60
    return max(10, min(d, 900))


DURATION = parse_duration(env("DURATION_SECONDS", "60"))
WPM = 115 if IS_HINDI else 130
TOTAL_WORDS = max(20, round(DURATION / 60 * WPM))
N_SCENES = max(1, min(60, round(DURATION / 12.5)))
WORDS_PER_SCENE = max(8, round(TOTAL_WORDS / N_SCENES))

WORK = Path(tempfile.mkdtemp(prefix="vid"))


# --------------------------------------------------------------------------- #
# Shell helpers
# --------------------------------------------------------------------------- #
def run(cmd: list, timeout: int = 1800) -> subprocess.CompletedProcess:
    cmd = [str(c) for c in cmd]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"Command failed ({p.returncode}): {' '.join(cmd)[:300]}\n{p.stderr[-1800:]}")
    return p


def probe_duration(path: Path) -> float:
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return float(p.stdout.strip())
    except Exception:
        return 0.0


def ffmpeg(*args) -> None:
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args])


# --------------------------------------------------------------------------- #
# Text cleaning
# --------------------------------------------------------------------------- #
_URL = re.compile(r"https?://\S+")
_MD = re.compile(r"[*_#`~^|<>\[\]{}\\=+]")


def clean_text(t) -> str:
    t = str(t or "")
    t = _URL.sub(" ", t)
    t = (t.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
          .replace("\u2014", ", ").replace("\u2013", "-").replace("\u2026", "...").replace("&", " and "))
    out = []
    for ch in t:
        cat = unicodedata.category(ch)
        if ch in "\ufe0f\ufe0e\u200b\u200d\u2060\ufeff\u20e3":
            continue
        if cat in ("So", "Sk", "Cs", "Co", "Cn", "Cc"):
            out.append(" ")
            continue
        out.append(ch)
    t = _MD.sub(" ", "".join(out))
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\s+([,.!?;:\u0964\u0965])", r"\1", t)
    return t


# --------------------------------------------------------------------------- #
# 1. Script generation (Gemini)
# --------------------------------------------------------------------------- #
def build_prompt(note: str = "") -> str:
    if IS_HINDI:
        lang_rule = ("Write youtube_title, youtube_description, every narration and every on_screen_text in natural, "
                     "spoken Hindi (Devanagari script). Keep image_prompt in English.")
    else:
        lang_rule = ("Write youtube_title, youtube_description, every narration and every on_screen_text in clear, "
                     "natural spoken English. Keep image_prompt in English.")
    return f"""You are an award-winning YouTube documentary scriptwriter.
Topic: {TOPIC}

Create a faceless documentary-style video script.
- Number of scenes: exactly {N_SCENES}
- Narration length: about {WORDS_PER_SCENE} words per scene (about {TOTAL_WORDS} words total). Each scene is 10-15 seconds when spoken.
- {lang_rule}

Return ONLY one JSON object (no markdown fences, no commentary) with exactly this shape:
{{
  "youtube_title": "catchy title under 90 characters",
  "youtube_description": "2-4 short paragraphs summarising the video, then 3-5 hashtags",
  "tags": ["10 to 15 relevant keywords"],
  "scenes": [
    {{
      "narration": "spoken words for this scene",
      "image_prompt": "vivid, concrete visual description of what the viewer sees, in English",
      "on_screen_text": "very short headline, max 6 words"
    }}
  ]
}}

Rules:
- Scene 1 must open with a strong hook; the final scene ends with a short call to action (like and subscribe).
- Be factually careful. Do not invent statistics, quotes or dates. Prefer well-established facts.
- Narration is plain spoken text only: no emojis, no markdown, no stage directions, no scene labels, no URLs.
- image_prompt must describe a single clear image (subject, setting, mood). Never ask for text, captions, logos or watermarks in the image.
- REAL PEOPLE: never describe the face, portrait, likeness, or appearance of any real person (including historical figures and business leaders). Show them through settings, objects, documents, buildings, products, or archival-style items instead.
- Do not describe any image as a solid colour, blank, or plain background.
{note}""".strip()


def parse_json_text(text: str) -> dict:
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.I)
    t = re.sub(r"\s*```$", "", t)
    s, e = t.find("{"), t.rfind("}")
    if s >= 0 and e > s:
        t = t[s:e + 1]
    t = re.sub(r",\s*([}\]])", r"\1", t)
    return json.loads(t, strict=False)


def normalize_plan(d) -> dict:
    if isinstance(d, list):
        d = {"scenes": d}
    if not isinstance(d, dict):
        raise ValueError("Gemini JSON is not an object")
    raw = d.get("scenes")
    if not isinstance(raw, list) or not raw:
        raise ValueError("Gemini JSON has no scenes")
    scenes = []
    for s in raw[: N_SCENES * 2]:
        if isinstance(s, str):
            s = {"narration": s}
        if not isinstance(s, dict):
            continue
        narr = clean_text(s.get("narration") or s.get("text") or "")
        if len(narr) < 3:
            continue
        scenes.append({
            "narration": narr,
            "image_prompt": clean_text(s.get("image_prompt") or s.get("visual") or "") or clean_text(TOPIC),
            "on_screen_text": clean_text(s.get("on_screen_text") or "")[:60],
        })
    if not scenes:
        raise ValueError("No usable scenes after cleaning")
    tags = d.get("tags") or []
    if isinstance(tags, str):
        tags = [x.strip() for x in tags.split(",")]
    tags = [clean_text(x).replace("#", "")[:40] for x in tags if isinstance(x, str) and clean_text(x)]
    return {
        "youtube_title": clean_text(d.get("youtube_title") or TOPIC)[:100] or TOPIC[:100],
        "youtube_description": str(d.get("youtube_description") or "").replace("<", "").replace(">", "").strip(),
        "tags": tags,
        "scenes": scenes,
    }


def classify_error(e: Exception) -> str:
    code = getattr(e, "code", None)
    msg = str(e).upper()
    if code in (429, 500, 502, 503, 504) or any(x in msg for x in ("RESOURCE_EXHAUSTED", "UNAVAILABLE", "OVERLOADED", "DEADLINE", "TIMEOUT")):
        return "retry"
    if isinstance(e, (ValueError, json.JSONDecodeError)):
        return "retry"
    return "skip"


def discover_models(client, already: set) -> list:
    names = []
    try:
        for m in client.models.list():
            n = (getattr(m, "name", "") or "").replace("models/", "")
            acts = getattr(m, "supported_actions", None) or []
            if ("flash" in n and "generateContent" in acts and n not in already
                    and not any(x in n for x in ("image", "tts", "live", "audio", "embedding", "robotics", "computer"))):
                names.append(n)
    except Exception as e:
        log(f"   model discovery failed: {e}")
    names.sort(key=lambda n: ("lite" not in n, n), reverse=False)
    return names[:4]


def gemini_generate_plan(note: str = "") -> dict:
    from google import genai
    from google.genai import types

    key = env("GEMINI_API_KEY") or env("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY secret is missing.")
    client = genai.Client(api_key=key)
    queue = [m.strip() for m in env("GEMINI_MODELS", ",".join(DEFAULT_GEMINI_MODELS)).split(",") if m.strip()]
    tried: set = set()
    discovered = False
    last_err = None
    prompt = build_prompt(note)

    while queue or not discovered:
        if not queue:
            discovered = True
            log("Configured Gemini models exhausted; discovering available flash models...")
            queue = discover_models(client, tried)
            if not queue:
                break
        model = queue.pop(0)
        if model in tried:
            continue
        tried.add(model)
        for attempt in range(1, 4):
            try:
                log(f"Gemini: {model} (attempt {attempt}/3)")
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.8,
                        max_output_tokens=16384,
                    ),
                )
                text = getattr(resp, "text", None)
                if not text:
                    raise ValueError("empty response (possibly blocked)")
                return normalize_plan(parse_json_text(text))
            except Exception as e:  # noqa: BLE001
                last_err = e
                kind = classify_error(e)
                log(f"   {model} failed [{kind}]: {str(e)[:300]}")
                if kind == "skip":
                    break
                if attempt < 3:
                    backoff_sleep(attempt)
    raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")


def generate_plan() -> dict:
    note = ""
    plan = None
    for round_no in (1, 2):
        plan = gemini_generate_plan(note)
        words = sum(len(s["narration"].split()) for s in plan["scenes"])
        log(f"Script: {len(plan['scenes'])} scenes, {words} words (target {TOTAL_WORDS})")
        if 0.7 * TOTAL_WORDS <= words <= 1.4 * TOTAL_WORDS or round_no == 2:
            break
        direction = "longer" if words < TOTAL_WORDS else "shorter"
        note = (f"- IMPORTANT: your previous draft had {words} words. Make the narration {direction} so the total is "
                f"about {TOTAL_WORDS} words ({WORDS_PER_SCENE} per scene).")
    return plan


# --------------------------------------------------------------------------- #
# 2. Images
# --------------------------------------------------------------------------- #
_cf_disabled = False


def decode_valid_image(data: bytes):
    if not data or len(data) < 5 * 1024:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        im = im.convert("RGB")
    except Exception:
        return None
    if min(im.size) < 256:
        return None
    if max(ImageStat.Stat(im.resize((64, 64))).stddev) < 12:
        return None
    return im


def _extract_cf_bytes(resp: requests.Response) -> bytes:
    ctype = (resp.headers.get("content-type") or "").lower()
    if "json" in ctype:
        body = resp.json() or {}
        res = body.get("result")
        if isinstance(res, dict):
            for key in ("image", "b64_json"):
                val = res.get(key)
                if isinstance(val, str) and val.strip():
                    return base64.b64decode(val)
            for list_key in ("images", "data"):
                arr = res.get(list_key)
                if isinstance(arr, list) and arr:
                    first = arr[0]
                    if isinstance(first, str) and first.strip():
                        return base64.b64decode(first)
                    if isinstance(first, dict):
                        for key in ("image", "b64_json"):
                            val = first.get(key)
                            if isinstance(val, str) and val.strip():
                                return base64.b64decode(val)
        return b""
    return resp.content


def cloudflare_image(prompt: str):
    global _cf_disabled
    acct, tok = env("CLOUDFLARE_ACCOUNT_ID"), env("CLOUDFLARE_API_TOKEN")
    if _cf_disabled or not acct or not tok:
        log("   Cloudflare skipped: CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN is missing")
        return None
    flux = "@cf/black-forest-labs/flux-1-schnell"
    sdxl = "@cf/stabilityai/stable-diffusion-xl-base-1.0"
    p = prompt[:1900]
    variants = [
        (flux, {"prompt": p, "steps": 4}),
        (sdxl, {"prompt": p, "width": CF_W, "height": CF_H, "num_steps": 20}),
    ]
    for model, payload in variants:
        req_payload = dict(payload, seed=random.randint(1, 2**31 - 1))
        url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{model}"
        for attempt in range(1, 4):
            try:
                r = requests.post(url, headers={"Authorization": f"Bearer {tok}"}, json=req_payload, timeout=150)
                if r.status_code in (401, 403):
                    log(f"   Cloudflare auth error {r.status_code}: {r.text[:250]} -> disabling Cloudflare")
                    _cf_disabled = True
                    return None
                if r.status_code in (429, 500, 502, 503, 504):
                    log(f"   Cloudflare {model} HTTP {r.status_code}: {r.text[:200]}")
                    if attempt < 3:
                        backoff_sleep(attempt)
                    continue
                if r.status_code != 200:
                    log(f"   Cloudflare {model} HTTP {r.status_code}: {r.text[:250]} -> next variant")
                    break
                data = _extract_cf_bytes(r)
                im = decode_valid_image(data)
                if im:
                    return im
                log(f"   Cloudflare {model} returned blank/invalid image (attempt {attempt}/3)")
                req_payload["seed"] = random.randint(1, 2**31 - 1)
            except Exception as e:  # noqa: BLE001
                log(f"   Cloudflare {model} error: {str(e)[:250]}")
                if attempt < 3:
                    backoff_sleep(attempt)
    return None


def asset_image(idx: int):
    for ext in ("jpg", "jpeg", "png", "webp"):
        p = ASSETS_DIR / f"scene_{idx + 1:03d}.{ext}"
        if p.exists():
            try:
                im = Image.open(p)
                im.load()
                log(f"   using your photo: {p.name}")
                return im.convert("RGB")
            except Exception as e:  # noqa: BLE001
                log(f"   could not read {p.name}: {str(e)[:150]}")
    return None


def get_scene_image(prompt: str, idx: int) -> Image.Image:
    im = asset_image(idx)
    if im is not None:
        return im
    im = cloudflare_image(f"{prompt}, {VISUAL_STYLE}")
    if im is None:
        raise RuntimeError("no valid image from Cloudflare (see Cloudflare lines above)")
    return im

def save_work_image(im: Image.Image, path: Path) -> None:
    im = ImageOps.fit(im.convert("RGB"), (WORK_W, WORK_H), Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    im.save(path, "JPEG", quality=92)


# --------------------------------------------------------------------------- #
# 3. Voice-over
# --------------------------------------------------------------------------- #
def to_wav(src: Path, dst: Path) -> None:
    ffmpeg("-i", src, "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", dst)


def concat_wavs(parts: list, dst: Path) -> None:
    lst = dst.with_suffix(".txt")
    lst.write_text("".join(f"file '{p}'\n" for p in parts))
    ffmpeg("-f", "concat", "-safe", "0", "-i", lst, "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", dst)


def split_chunks(text: str, limit: int = 450) -> list:
    sentences = re.split(r"(?<=[\.\?\!\u0964\u0965])\s+", text)
    chunks, cur = [], ""
    for s in sentences:
        while len(s) > limit:
            cut = s.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            piece, s = s[:cut], s[cut:].strip()
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(piece)
        if not s:
            continue
        if len(cur) + len(s) + 1 <= limit:
            cur = (cur + " " + s).strip()
        else:
            if cur:
                chunks.append(cur)
            cur = s
    if cur:
        chunks.append(cur)
    return chunks


def tts_sarvam(text: str, out_wav: Path, stem: str) -> bool:
    key = env("SARVAM_API_KEY")
    if not key or not IS_HINDI:
        return False
    combos = [(env("SARVAM_MODEL", "bulbul:v2"), env("SARVAM_SPEAKER", "abhilash")), ("bulbul:v1", "arvind")]
    for model, speaker in combos:
        try:
            parts = []
            for i, chunk in enumerate(split_chunks(text, 450)):
                data = None
                for attempt in range(1, 4):
                    r = requests.post(
                        "https://api.sarvam.ai/text-to-speech",
                        headers={"api-subscription-key": key, "Content-Type": "application/json"},
                        json={"inputs": [chunk], "target_language_code": "hi-IN", "speaker": speaker, "model": model,
                              "pitch": 0, "pace": 1.0, "loudness": 1.5, "speech_sample_rate": 22050,
                              "enable_preprocessing": True},
                        timeout=90,
                    )
                    if r.status_code == 200:
                        data = base64.b64decode(r.json()["audios"][0])
                        break
                    if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                        backoff_sleep(attempt)
                        continue
                    raise RuntimeError(f"Sarvam HTTP {r.status_code}: {r.text[:200]}")
                if not data:
                    raise RuntimeError("Sarvam returned no audio")
                p = WORK / f"{stem}_sv{i}.wav"
                p.write_bytes(data)
                parts.append(p)
            concat_wavs(parts, out_wav)
            return out_wav.exists()
        except Exception as e:  # noqa: BLE001
            log(f"   Sarvam {model} failed: {str(e)[:250]}")
    return False


async def _edge_once(text: str, voice: str, out: str) -> None:
    import edge_tts
    await edge_tts.Communicate(text, voice).save(out)


def tts_edge(text: str, out_wav: Path, stem: str) -> bool:
    if env("EDGE_VOICE"):
        voices = [(env("EDGE_VOICE"), 4)]
    elif IS_HINDI:
        voices = [("hi-IN-MadhurNeural", 4), ("hi-IN-SwaraNeural", 2)]
    else:
        voices = [("en-IN-PrabhatNeural", 4), ("en-US-AndrewNeural", 3)]
    mp3 = WORK / f"{stem}_edge.mp3"
    for voice, attempts in voices:
        for i in range(1, attempts + 1):
            try:
                if mp3.exists():
                    mp3.unlink()
                asyncio.run(asyncio.wait_for(_edge_once(text, voice, str(mp3)), 120))
                if mp3.exists() and mp3.stat().st_size > 1000:
                    to_wav(mp3, out_wav)
                    return True
            except Exception as e:  # noqa: BLE001
                log(f"   edge-tts {voice} attempt {i}/{attempts}: {type(e).__name__}: {str(e)[:150]}")
            time.sleep(random.uniform(2, 5))
    return False


def tts_gtts(text: str, out_wav: Path, stem: str) -> bool:
    from gtts import gTTS
    mp3 = WORK / f"{stem}_gtts.mp3"
    for i in range(1, 4):
        try:
            gTTS(text=text, lang="hi" if IS_HINDI else "en").save(str(mp3))
            if mp3.exists() and mp3.stat().st_size > 1000:
                to_wav(mp3, out_wav)
                return True
        except Exception as e:  # noqa: BLE001
            log(f"   gTTS attempt {i}/3: {str(e)[:200]}")
            time.sleep(random.uniform(2, 4))
    return False


def synthesize(text: str, idx: int) -> tuple[Path, float]:
    stem = f"scene_{idx:03d}"
    out = WORK / f"{stem}_raw.wav"
    engines = []
    if IS_HINDI and env("SARVAM_API_KEY"):
        engines.append(("Sarvam", tts_sarvam))
    engines += [("edge-tts", tts_edge), ("gTTS", tts_gtts)]
    for name, fn in engines:
        try:
            if out.exists():
                out.unlink()
            if fn(text, out, stem):
                d = probe_duration(out)
                if d > 0.5:
                    log(f"   voice: {name} ({d:.1f}s)")
                    return out, d
        except Exception as e:  # noqa: BLE001
            log(f"   {name} crashed: {str(e)[:200]}")
    d = max(2.0, len(text.split()) / (WPM / 60))
    log(f"   WARNING: all TTS engines failed, using {d:.1f}s of silence for this scene")
    ffmpeg("-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", f"{d:.3f}", "-c:a", "pcm_s16le", out)
    return out, d


def pad_audio(src: Path, target: float, dst: Path) -> None:
    ffmpeg("-i", src, "-af", f"apad=whole_dur={target:.4f}", "-t", f"{target:.4f}",
           "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", dst)


# --------------------------------------------------------------------------- #
# 4. Video assembly
# --------------------------------------------------------------------------- #
def find_font(hindi: bool) -> str | None:
    if hindi:
        pats = ["NotoSansDevanagari-Bold.ttf", "NotoSansDevanagari-Regular.ttf", "NotoSansDevanagari*.ttf",
                "NotoSansDevanagari*.otf"]
    else:
        pats = ["DejaVuSans-Bold.ttf", "NotoSans-Bold.ttf", "DejaVuSans.ttf", "NotoSans-Regular.ttf"]
    for pat in pats:
        hits = sorted(glob.glob(f"/usr/share/fonts/**/{pat}", recursive=True))
        hits = [h for h in hits if "UI" not in os.path.basename(h)] or hits
        if hits:
            return hits[0]
    try:
        q = "Noto Sans Devanagari:bold" if hindi else "DejaVu Sans:bold"
        f = subprocess.run(["fc-match", "-f", "%{file}", q], capture_output=True, text=True, timeout=20).stdout.strip()
        if f and Path(f).exists():
            return f
    except Exception:
        pass
    return None


def prepare_font() -> Path | None:
    src = find_font(IS_HINDI)
    if not src:
        log("WARNING: no usable font found; captions disabled")
        return None
    dst = WORK / ("font" + Path(src).suffix.lower())
    shutil.copy(src, dst)
    log(f"Caption font: {src}")
    return dst


def chunk_narration(text: str, max_chars: int) -> list:
    chunks, cur = [], []
    for w in text.split():
        if cur and len(" ".join(cur + [w])) > max_chars:
            chunks.append(" ".join(cur))
            cur = [w]
        else:
            cur.append(w)
            if re.search(r"[.!?\u0964]$", w) and len(" ".join(cur)) > max_chars * 0.5:
                chunks.append(" ".join(cur))
                cur = []
    if cur:
        chunks.append(" ".join(cur))
    return chunks


def drawtext_filter(textfile: Path, font: Path, size: int, y_expr: str, enable: str | None) -> str:
    f = (f"drawtext=fontfile={font}:textfile={textfile}:expansion=none:fontsize={size}:fontcolor=white:"
         f"borderw=3:bordercolor=black@0.9:box=1:boxcolor=black@0.45:boxborderw=16:line_spacing=8:"
         f"x=(w-text_w)/2:y={y_expr}")
    if enable:
        f += f":enable='{enable}'"
    return f


def build_text_filters(idx: int, narration: str, headline: str, speech_dur: float, scene_dur: float,
                       font: Path | None) -> list:
    if font is None:
        return []
    if IS_VERTICAL:
        wrap_w, size, head_size = (20 if IS_HINDI else 22), 58, 64
        sub_y, head_y = "h-text_h-330", "h*0.10"
    else:
        wrap_w, size, head_size = (36 if IS_HINDI else 42), 54, 62
        sub_y, head_y = "h-text_h-110", "h*0.07"
    filters = []
    chunks = chunk_narration(narration, wrap_w * 2)
    total = sum(len(c) for c in chunks) or 1
    t = 0.05
    span = max(0.5, speech_dur - 0.05)
    for i, c in enumerate(chunks):
        start = t
        t += span * len(c) / total
        end = scene_dur if i == len(chunks) - 1 else t
        tf = WORK / f"sub_{idx:03d}_{i:02d}.txt"
        tf.write_text(textwrap.fill(c, wrap_w, break_long_words=False), encoding="utf-8")
        filters.append(drawtext_filter(tf, font, size, sub_y, f"gte(t,{start:.3f})*lt(t,{end:.3f})"))
    if headline:
        hf = WORK / f"head_{idx:03d}.txt"
        hf.write_text(textwrap.fill(headline, max(12, wrap_w - 4), break_long_words=False), encoding="utf-8")
        filters.append(drawtext_filter(hf, font, head_size, head_y, f"lt(t,{min(3.5, scene_dur):.2f})"))
    return filters


def render_scene(idx: int, img: Path, frames: int, text_filters: list, out: Path) -> None:
    n = frames
    effect = idx % 4
    if effect == 0:
        z, x, y = f"1+0.12*on/{n}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif effect == 1:
        z, x, y = f"1.12-0.12*on/{n}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif effect == 2:
        z, x, y = "1.12", f"(iw-iw/zoom)*on/{n}", "ih/2-(ih/zoom/2)"
    else:
        z, x, y = "1.12", f"(iw-iw/zoom)*(1-on/{n})", "ih/2-(ih/zoom/2)"
    zoompan = f"zoompan=z='{z}':x='{x}':y='{y}':d={n}:s={W}x{H}:fps={FPS}"
    enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-r", str(FPS),
           "-g", "60", "-an", "-frames:v", str(n)]
    attempts = []
    if text_filters:
        attempts.append(["-i", img, "-vf", ",".join([zoompan] + text_filters + ["format=yuv420p"]), *enc, out])
    attempts.append(["-i", img, "-vf", f"{zoompan},format=yuv420p", *enc, out])
    attempts.append(["-loop", "1", "-framerate", str(FPS), "-i", img, "-vf",
                     f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},format=yuv420p", *enc, out])
    last = None
    for k, args in enumerate(attempts):
        try:
            ffmpeg(*args)
            if out.exists() and out.stat().st_size > 1000:
                if k:
                    log(f"   (scene {idx}: used fallback render mode {k})")
                return
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"   render attempt {k + 1} failed: {str(e)[-400:]}")
    raise RuntimeError(f"Scene {idx} could not be rendered: {last}")


def concat_videos(clips: list, dst: Path) -> None:
    lst = WORK / "clips.txt"
    lst.write_text("".join(f"file '{c}'\n" for c in clips))
    try:
        ffmpeg("-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", dst)
    except Exception as e:  # noqa: BLE001
        log(f"concat copy failed, re-encoding: {str(e)[-300:]}")
        ffmpeg("-f", "concat", "-safe", "0", "-i", lst, "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
               "-pix_fmt", "yuv420p", "-r", str(FPS), dst)


def mux_final(video: Path, voice: Path, total: float, out: Path) -> None:
    tail = ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            "-t", f"{total:.3f}", "-movflags", "+faststart", out]
    base = ["-i", video, "-i", voice]
    attempts = []
    bgm = ROOT / "bgm.mp3"
    if bgm.exists():
        log("Background music found: bgm.mp3 (mixing at -22 dB)")
        for mix in ("amix=inputs=2:duration=first:dropout_transition=0:normalize=0",
                    "amix=inputs=2:duration=first:dropout_transition=0"):
            attempts.append(base + ["-stream_loop", "-1", "-i", bgm, "-filter_complex",
                                    f"[2:a]volume=-22dB[bg];[1:a][bg]{mix}[a]", "-map", "0:v", "-map", "[a]"] + tail)
    attempts.append(base + ["-map", "0:v", "-map", "1:a"] + tail)
    last = None
    for args in attempts:
        try:
            ffmpeg(*args)
            if out.exists() and out.stat().st_size > 50_000:
                return
        except Exception as e:  # noqa: BLE001
            last = e
            log(f"mux attempt failed: {str(e)[-400:]}")
    raise RuntimeError(f"Final mux failed: {last}")


# --------------------------------------------------------------------------- #
# 5. YouTube upload
# --------------------------------------------------------------------------- #
def build_metadata(plan: dict) -> tuple[str, str, list]:
    title = re.sub(r"[<>]", "", plan["youtube_title"]).strip() or TOPIC[:100]
    desc = plan["youtube_description"] or TOPIC
    is_short = IS_VERTICAL and DURATION <= 180
    if is_short:
        if "#shorts" not in desc.lower():
            desc += "\n\n#Shorts"
        if len(title) + 8 <= 100 and "#shorts" not in title.lower():
            title += " #Shorts"
    tags, total = [], 0
    for t in plan["tags"]:
        t = re.sub(r"[<>\"]", "", t).strip()
        if t and total + len(t) + 1 <= 450:
            tags.append(t)
            total += len(t) + 1
    return title[:100], desc[:4900], tags


def upload_to_youtube(path: Path, title: str, description: str, tags: list) -> str:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    creds = Credentials(
        token=None,
        refresh_token=env("YOUTUBE_REFRESH_TOKEN"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=env("YOUTUBE_CLIENT_ID"),
        client_secret=env("YOUTUBE_CLIENT_SECRET"),
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    for attempt in range(1, 4):
        try:
            creds.refresh(Request())
            break
        except Exception as e:  # noqa: BLE001
            log(f"Token refresh failed (attempt {attempt}/3): {str(e)[:300]}")
            if "invalid_grant" in str(e) or attempt == 3:
                raise RuntimeError(
                    "Could not refresh the YouTube access token. If your OAuth consent screen is in 'Testing' mode, "
                    "refresh tokens expire after 7 days - publish the app (In production) and generate a new refresh token."
                ) from e
            backoff_sleep(attempt)

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    lang = "hi" if IS_HINDI else "en"
    body = {
        "snippet": {"title": title, "description": description, "tags": tags, "categoryId": "27",
                    "defaultLanguage": lang, "defaultAudioLanguage": lang},
        "status": {"privacyStatus": PRIVACY if PRIVACY in ("private", "unlisted", "public") else "private",
                   "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response, retries = None, 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log(f"   upload {int(status.progress() * 100)}%")
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and retries < 8:
                retries += 1
                backoff_sleep(retries, base=2)
                continue
            raise
        except (ConnectionError, TimeoutError, OSError) as e:
            if retries < 8:
                retries += 1
                log(f"   network hiccup during upload: {e}")
                backoff_sleep(retries, base=2)
                continue
            raise
    return response["id"]


def write_summary(lines: list) -> None:
    text = "\n".join(lines) + "\n"
    target = env("GITHUB_STEP_SUMMARY")
    if target:
        try:
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(text)
        except Exception:
            pass
    log(text)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    if not TOPIC:
        log("ERROR: topic input is empty.")
        return 1
    log(f"Topic: {TOPIC}\nLanguage: {LANGUAGE} | Aspect: {ASPECT} ({W}x{H}) | Duration: {DURATION}s | "
        f"Scenes: ~{N_SCENES} | Words: ~{TOTAL_WORDS}")
    OUT_DIR.mkdir(exist_ok=True)

    plan = generate_plan()
    scenes = plan["scenes"]
    font = prepare_font()

    clips, voices, skipped, total = [], [], [], 0.0
    for i, sc in enumerate(scenes):
        log(f"\n=== Scene {i + 1}/{len(scenes)} ===")
        try:
            raw_wav, speech = synthesize(sc["narration"], i)
            frames = max(FPS, math.ceil((speech + TAIL_PAUSE) * FPS))
            scene_dur = frames / FPS
            padded = WORK / f"scene_{i:03d}_pad.wav"
            pad_audio(raw_wav, scene_dur, padded)

            img_path = WORK / f"scene_{i:03d}.jpg"
            save_work_image(get_scene_image(sc["image_prompt"], i), img_path)

            tf = build_text_filters(i, sc["narration"], sc["on_screen_text"], speech, scene_dur, font)
            clip = WORK / f"clip_{i:03d}.mp4"
            render_scene(i, img_path, frames, tf, clip)

            clips.append(clip)
            voices.append(padded)
            total += scene_dur
            time.sleep(0.5)
        except Exception as e:  # noqa: BLE001
            log(f"Scene {i + 1} FAILED: {str(e)[-500:]}")
            skipped.append(i + 1)

    if skipped:
        msg = f"Aborted: {len(skipped)}/{len(scenes)} scene(s) failed ({skipped}). Skipping YouTube upload."
        log(f"ERROR: {msg}")
        write_summary(["## Video build aborted (incomplete scenes)", "", f"- {msg}",
                       "- Check the logs above for Cloudflare status codes, limits, or image errors."])
        return 1

    log("\n=== Assembling final video ===")
    voice_all = WORK / "voice_all.wav"
    concat_wavs(voices, voice_all)
    voice_norm = WORK / "voice_norm.wav"
    try:
        ffmpeg("-i", voice_all, "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ar", "44100", "-ac", "1",
               "-c:a", "pcm_s16le", voice_norm)
    except Exception as e:  # noqa: BLE001
        log(f"loudnorm failed, using un-normalised voice: {str(e)[-200:]}")
        voice_norm = voice_all
    video_all = WORK / "video_all.mp4"
    concat_videos(clips, video_all)

    final = OUT_DIR / f"video_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.mp4"
    mux_final(video_all, voice_norm, total, final)
    fdur = probe_duration(final)
    log(f"Final video: {final} ({final.stat().st_size / 1e6:.1f} MB, {fdur:.1f}s)")
    if fdur < 3:
        log("ERROR: final video looks broken.")
        return 1

    title, desc, tags = build_metadata(plan)
    (OUT_DIR / "metadata.json").write_text(
        json.dumps({"title": title, "description": desc, "tags": tags, "topic": TOPIC}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    if not (env("YOUTUBE_CLIENT_ID") and env("YOUTUBE_CLIENT_SECRET") and env("YOUTUBE_REFRESH_TOKEN")):
        write_summary(["## Video built (upload skipped)", "", "YouTube secrets are not set. Download the video from the "
                       "**generated-video** workflow artifact.", f"- Title: {title}"])
        return 0

    log("\n=== Uploading to YouTube ===")
    try:
        vid = upload_to_youtube(final, title, desc, tags)
    except Exception as e:  # noqa: BLE001
        write_summary(["## Video built, but YouTube upload FAILED", "", f"- Error: `{str(e)[:400]}`",
                       "- The video is saved in the **generated-video** workflow artifact."])
        return 1
    url = f"https://www.youtube.com/watch?v={vid}"
    write_summary(["## Video uploaded", "", f"- **Title:** {title}", f"- **Visibility:** {PRIVACY}",
                   f"- **URL:** {url}", f"- **Length:** {fdur:.0f}s", f"- **Format:** {ASPECT} ({W}x{H})"])
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        write_summary(["## Pipeline failed", "", "```", traceback.format_exc()[-1500:], "```"])
        code = 1
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    sys.exit(code)
