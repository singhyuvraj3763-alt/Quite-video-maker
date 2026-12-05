import os
import re
import glob
import json
import math
import subprocess
from typing import List, Dict, Any
from pydantic import BaseModel
from google import genai
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.oauth2.credentials import Credentials

# ==========================================
# CONFIGURATION & PATHS
# ==========================================
WORKSPACE_DIR = "workspace"
SCENES_DIR = os.path.join(WORKSPACE_DIR, "scenes")
OUTPUT_DIR = "output"

os.makedirs(WORKSPACE_DIR, exist_ok=True)
os.makedirs(SCENES_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

SCRIPT_TXT_PATH = os.path.join(WORKSPACE_DIR, "story_script.txt")
PROMPTS_TXT_PATH = os.path.join(WORKSPACE_DIR, "image_prompts.txt")
SCENES_JSON_PATH = os.path.join(WORKSPACE_DIR, "scenes_data.json")
SUBTITLES_SRT_PATH = os.path.join(WORKSPACE_DIR, "subtitles.srt")
FINAL_VIDEO_PATH = os.path.join(OUTPUT_DIR, "final_video.mp4")


# ==========================================
# PYDANTIC SCHEMA FOR GUARANTEED VALID JSON
# ==========================================
class SceneItem(BaseModel):
    scene_number: int
    narration: str
    image_prompt: str


class VideoPlan(BaseModel):
    title: str
    description: str
    tags: List[str]
    scenes: List[SceneItem]


def parse_json_safely(raw_text: str) -> Dict[str, Any]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


# ==========================================
# STAGE 1: PLAN (STORY + GOOGLE FLOW PROMPTS)
# ==========================================
def run_plan_stage() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY secret in GitHub repository settings.")

    topic = os.environ.get("TOPIC", "1947 Partition Inside Drama Part 1").strip()
    details = os.environ.get("DETAILS", "").strip()
    language = os.environ.get("LANGUAGE", "English").strip()
    num_scenes = int(os.environ.get("NUM_SCENES", "16"))
    aspect_ratio = os.environ.get("ASPECT_RATIO", "16:9").strip()

    framing_note = (
        "16:9 wide cinematic documentary shot"
        if aspect_ratio == "16:9"
        else "9:16 vertical cinematic framing"
    )

    prompt = f"""
You are an expert documentary scriptwriter and visual director for YouTube.
Create a gripping, high-retention video script and visual plan for:
TOPIC: {topic}
ADDITIONAL DETAILS / ANGLE: {details if details else "High-tension storytelling with strong hook and clear chronological flow."}
LANGUAGE: {language}
EXACT NUMBER OF SCENES: {num_scenes}

STRICT RULES FOR "narration":
1. Write ONLY natural, spoken voiceover lines in {language}.
2. Do NOT use double quotation marks inside narration (use single quotes if needed).
3. Do NOT include speaker names, scene numbers, stage directions, brackets, emojis, or markdown symbols (*, #, **, -) inside "narration".
4. Keep pacing engaging and dramatic so every scene flows smoothly into the next.

STRICT RULES FOR "image_prompt":
1. Write every "image_prompt" in clear, descriptive English suitable for Google Flow image generation ({framing_note}).
2. Describe concrete historical/visual subjects, environment, lighting, mood, and camera angle.
3. End EVERY single "image_prompt" with: ", no text, no words, no letters, no watermarks"
"""

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config={
            "response_mime_type": "application/json",
            "response_schema": VideoPlan,
        },
    )

    if getattr(response, "parsed", None) is not None:
        data: Dict[str, Any] = response.parsed.model_dump()
    else:
        data = parse_json_safely(response.text)

    scenes: List[Dict[str, Any]] = data.get("scenes", [])
    if not scenes:
        raise ValueError("Gemini returned an empty scenes list.")

    # 1. Save clean voiceover script
    clean_narrations = []
    for s in scenes:
        text = re.sub(r"[*#_`]", "", str(s.get("narration", ""))).strip()
        s["narration"] = text
        clean_narrations.append(text)

    script_content = "\n\n".join(clean_narrations) + "\n"
    with open(SCRIPT_TXT_PATH, "w", encoding="utf-8") as f:
        f.write(script_content)

    # 2. Save numbered Google Flow image prompts
    prompt_blocks = []
    for idx, s in enumerate(scenes, start=1):
        img_p = str(s.get("image_prompt", "")).strip()
        prompt_blocks.append(f"=== SCENE {idx:02d} ===\n{img_p}\n")

    prompts_content = "\n".join(prompt_blocks)
    with open(PROMPTS_TXT_PATH, "w", encoding="utf-8") as f:
        f.write(prompts_content)

    # 3. Save structured JSON for Stage 2 subtitles & YouTube upload
    with open(SCENES_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    print(f"[PLAN COMPLETE] Generated {len(scenes)} scenes.")
    print("\n================ VOICEOVER SCRIPT (story_script.txt) ================")
    print(script_content)
    print("================ GOOGLE FLOW IMAGE PROMPTS (image_prompts.txt) ================")
    print(prompts_content)
    print("================================================================================")


# ==========================================
# AUDIO & SUBTITLE HELPERS FOR STAGE 2
# ==========================================
def find_voiceover_file() -> str:
    for ext in ("mp3", "wav", "m4a", "aac", "ogg", "flac"):
        candidate = os.path.join(WORKSPACE_DIR, f"voiceover.{ext}")
        if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
            return candidate
    raise FileNotFoundError(
        "Voiceover file not found! Upload your audio as workspace/voiceover.mp3 (or .wav/.m4a) before running render."
    )


def get_media_duration(file_path: str) -> float:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "json",
        file_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(json.loads(res.stdout)["format"]["duration"])


def format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours = ms_total // 3_600_000
    minutes = (ms_total % 3_600_000) // 60_000
    secs = (ms_total % 60_000) // 1000
    millis = ms_total % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def generate_proportional_srt(total_duration: float) -> bool:
    if not os.path.exists(SCENES_JSON_PATH):
        return False

    with open(SCENES_JSON_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    scenes = data.get("scenes", [])
    if not scenes:
        return False

    weights = [max(len(s.get("narration", "")), 1) for s in scenes]
    total_weight = sum(weights)

    srt_entries = []
    cursor = 0.0
    sub_idx = 1

    for s, w in zip(scenes, weights):
        scene_dur = total_duration * (w / total_weight)
        text = s.get("narration", "").strip()
        if not text:
            cursor += scene_dur
            continue

        words = text.split()
        chunks = []
        current = []
        for word in words:
            if sum(len(x) + 1 for x in current) + len(word) > 65 and current:
                chunks.append(" ".join(current))
                current = [word]
            else:
                current.append(word)
        if current:
            chunks.append(" ".join(current))

        chunk_dur = scene_dur / max(len(chunks), 1)
        for chunk in chunks:
            start_t = cursor
            end_t = min(cursor + chunk_dur, total_duration)
            srt_entries.append(
                f"{sub_idx}\n{format_srt_timestamp(start_t)} --> {format_srt_timestamp(end_t)}\n{chunk}\n"
            )
            sub_idx += 1
            cursor += chunk_dur

    with open(SUBTITLES_SRT_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(srt_entries))

    return True

# ==========================================
# STAGE 2: RENDER (EDIT YOUR IMAGES & AUDIO)
# ==========================================
def get_sorted_scene_images() -> List[str]:
    patterns = ("*.png", "*.jpg", "*.jpeg", "*.webp", "*.PNG", "*.JPG", "*.JPEG", "*.WEBP")
    matched = []
    for pat in patterns:
        matched.extend(glob.glob(os.path.join(SCENES_DIR, pat)))

    unique_files = sorted(
        set(os.path.abspath(p) for p in matched),
        key=lambda p: [
            int(token) if token.isdigit() else token.lower()
            for token in re.split(r"(\d+)", os.path.basename(p))
        ],
    )
    if not unique_files:
        raise FileNotFoundError(
            "No scene images found in workspace/scenes/! Upload your images (01.png, 02.png...) first."
        )
    return unique_files


def get_target_scene_count() -> int:
    if os.path.exists(SCENES_JSON_PATH):
        try:
            with open(SCENES_JSON_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            count = len(data.get("scenes", []))
            if count > 0:
                return count
        except Exception:
            pass
    return 0


def upload_to_youtube_if_enabled(video_path: str) -> None:
    enabled = os.environ.get("UPLOAD_TO_YOUTUBE", "false").strip().lower() in ("true", "1", "yes")
    if not enabled:
        print("[YOUTUBE] Upload skipped (upload_to_youtube=false).")
        return

    client_id = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()

    if not (client_id and client_secret and refresh_token):
        raise RuntimeError(
            "YouTube upload requested, but YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, or YOUTUBE_REFRESH_TOKEN is missing."
        )

    title = os.environ.get("TOPIC", "Historical Story").strip()[:100]
    description = ""
    tags: List[str] = []

    if os.path.exists(SCENES_JSON_PATH):
        with open(SCENES_JSON_PATH, "r", encoding="utf-8") as f:
            meta = json.load(f)
        if meta.get("title"):
            title = str(meta["title"]).strip()[:100]
        if meta.get("description"):
            description = str(meta["description"]).strip()
        if isinstance(meta.get("tags"), list):
            tags = [str(t).strip() for t in meta["tags"] if str(t).strip()][:15]

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    youtube = build("youtube", "v3", credentials=creds)

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": "27",
        },
        "status": {
            "privacyStatus": "private",
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(video_path, chunksize=1024 * 1024 * 4, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        _, response = request.next_chunk()

    print(f"[YOUTUBE UPLOAD COMPLETE] Video ID: {response.get('id')} | Title: {title}")


def run_render_stage() -> None:
    aspect_ratio = os.environ.get("ASPECT_RATIO", "16:9").strip()
    if aspect_ratio == "9:16":
        width, height = 1080, 1920
    else:
        width, height = 1920, 1080

    fps = 30
    fade_sec = 0.5

    voice_path = find_voiceover_file()
    uploaded_images = get_sorted_scene_images()

    expected_scenes = get_target_scene_count()
    if expected_scenes > len(uploaded_images):
        last_img = uploaded_images[-1]
        scene_images = uploaded_images + [last_img] * (expected_scenes - len(uploaded_images))
        print(
            f"[WARN] Found {len(uploaded_images)} images for {expected_scenes} scenes; reusing last image for remaining scenes."
        )
    else:
        scene_images = uploaded_images

    total_audio_sec = get_media_duration(voice_path)
    n = len(scene_images)
    clip_sec = max((total_audio_sec + fade_sec * max(n - 1, 0)) / max(n, 1), 2.0)
    frames_per_clip = max(int(math.ceil(clip_sec * fps)), fps * 2)

    temp_dir = os.path.join(OUTPUT_DIR, "temp_clips")
    os.makedirs(temp_dir, exist_ok=True)
    clip_paths: List[str] = []

    for idx, img_path in enumerate(scene_images):
        clip_file = os.path.join(temp_dir, f"scene_{idx:03d}.mp4")
        if idx % 2 == 0:
            zoom_expr = "min(zoom+0.0007,1.12)"
        else:
            zoom_expr = "if(lte(zoom,1.0),1.12,max(1.001,zoom-0.0007))"

        vf = (
            f"scale={width * 2}:{height * 2}:force_original_aspect_ratio=increase,"
            f"crop={width * 2}:{height * 2},"
            f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={frames_per_clip}:s={width}x{height}:fps={fps},"
            f"format=yuv420p"
        )
        subprocess.run(
            [
                "ffmpeg", "-y",
                "-loop", "1", "-i", img_path,
                "-vf", vf,
                "-t", f"{clip_sec:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                clip_file,
            ],
            check=True,
        )
        clip_paths.append(clip_file)

    merged_video = os.path.join(OUTPUT_DIR, "merged_visuals.mp4")
    if len(clip_paths) == 1:
        os.replace(clip_paths[0], merged_video)
    else:
        ff_inputs: List[str] = []
        for c in clip_paths:
            ff_inputs.extend(["-i", c])

        filter_chain: List[str] = []
        prev_label = "[0:v]"
        offset = max(clip_sec - fade_sec, 0.5)
        for i in range(1, len(clip_paths)):
            out_label = f"[v{i}]" if i < len(clip_paths) - 1 else "[vout]"
            filter_chain.append(
                f"{prev_label}[{i}:v]xfade=transition=fade:duration={fade_sec}:offset={offset:.3f}{out_label}"
            )
            prev_label = out_label
            offset += max(clip_sec - fade_sec, 0.5)

        subprocess.run(
            [
                "ffmpeg", "-y",
                *ff_inputs,
                "-filter_complex", ";".join(filter_chain),
                "-map", "[vout]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                merged_video,
            ],
            check=True,
        )

    has_srt = generate_proportional_srt(total_audio_sec)
    bgm_path = os.path.join(WORKSPACE_DIR, "bgm.mp3")
    has_bgm = os.path.exists(bgm_path) and os.path.getsize(bgm_path) > 0

    final_cmd = ["ffmpeg", "-y", "-i", merged_video, "-i", voice_path]
    filter_complex_parts: List[str] = []
    map_args: List[str] = []

    if has_bgm:
        final_cmd.extend(["-stream_loop", "-1", "-i", bgm_path])
        filter_complex_parts.append(
            "[1:a]volume=1.0[vo];[2:a]volume=0.12[bg];[vo][bg]amix=inputs=2:duration=first[aout]"
        )
        map_args.extend(["-map", "[aout]"])
    else:
        map_args.extend(["-map", "1:a"])

    if has_srt:
        escaped_srt = SUBTITLES_SRT_PATH.replace("\\", "/").replace(":", "\\:")
        filter_complex_parts.append(
            f"[0:v]subtitles='{escaped_srt}':force_style='Fontsize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2'[vfinal]"
        )
        map_args.insert(0, "[vfinal]")
        map_args.insert(0, "-map")
        video_codec_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
    else:
        map_args.insert(0, "0:v")
        map_args.insert(0, "-map")
        video_codec_args = ["-c:v", "copy"]

    if filter_complex_parts:
        final_cmd.extend(["-filter_complex", ";".join(filter_complex_parts)])

    final_cmd.extend(
        [
            *map_args,
            *video_codec_args,
            "-c:a", "aac",
            "-b:a", "192k",
            "-shortest",
            FINAL_VIDEO_PATH,
        ]
    )
    subprocess.run(final_cmd, check=True)
    print(f"[RENDER COMPLETE] Final video ready at: {FINAL_VIDEO_PATH}")

    upload_to_youtube_if_enabled(FINAL_VIDEO_PATH)


def main() -> None:
    stage = os.environ.get("STAGE", "plan").strip().lower()
    if stage == "plan":
        run_plan_stage()
    elif stage == "render":
        run_render_stage()
    else:
        raise ValueError(f"Unsupported STAGE value: '{stage}'. Use 'plan' or 'render'.")


if __name__ == "__main__":
    main()
        
