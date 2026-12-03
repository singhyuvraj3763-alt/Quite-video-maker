async def _edge_tts_save(text: str, voice: str, output_mp3: str):
    last_err = None
    for attempt in range(4):
        try:
            communicate = edge_tts.Communicate(text, voice, rate="-6%")
            await communicate.save(output_mp3)
            if os.path.exists(output_mp3) and os.path.getsize(output_mp3) > 0:
                return
        except Exception as e:
            last_err = e
            wait_s = 2 * (attempt + 1)
            print(f"[WARN] edge-tts attempt {attempt + 1} failed ({e}), retrying in {wait_s}s...")
            await asyncio.sleep(wait_s)
    raise RuntimeError(f"edge-tts failed after retries: {last_err}")


def generate_voiceover(text: str, output_wav: str, language: str):
    if language.lower() == "hindi" and SARVAM_API_KEY:
        try:
            generate_sarvam_voiceover(text, output_wav)
            return
        except Exception as e:
            print(f"[WARN] Sarvam AI failed ({e}), falling back to Edge-TTS...")

    voices = (
        ["hi-IN-MadhurNeural", "hi-IN-SwaraNeural", "en-IN-PrabhatNeural"]
        if language.lower() == "hindi"
        else ["en-US-AndrewNeural", "en-US-ChristopherNeural", "en-IN-PrabhatNeural"]
    )
    tmp_mp3 = output_wav.replace(".wav", ".mp3")

    last_voice_err = None
    for voice in voices:
        try:
            asyncio.run(_edge_tts_save(text, voice, tmp_mp3))
            subprocess.run(
                ["ffmpeg", "-y", "-i", tmp_mp3, "-ar", "22050", "-ac", "1", output_wav],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except Exception as e:
            last_voice_err = e
            print(f"[WARN] Voice '{voice}' failed ({e}), trying next voice...")

    raise RuntimeError(f"All TTS voices failed: {last_voice_err}")


def get_audio_duration(audio_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", audio_path,
    ]
    out = subprocess.check_output(cmd).decode().strip()
    return max(float(out), 2.0)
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
                
