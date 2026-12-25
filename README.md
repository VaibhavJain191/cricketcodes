# Cricket IG Studio

Modular multi-agent cricket news Reel generator built with Python and **HyperFrames** (`npx hyperframes`).

## Project Structure

```text
cricket ig/
├── brand/
│   ├── theme.css              # Dark sports-broadcast theme (#0A0F1E, #B8FF00, Barlow Condensed + Inter)
│   └── logo.png               # Corner brand logo slot (replace with your channel logo)
├── pipeline/
│   ├── fetch_news.py          # Fetches ESPNcricinfo, ICC, BBC Cricket RSS & clusters >=2 sources
│   ├── run_agents.py          # Writer + Hook / Share / Judge reviewer loop (max 2 retries if avg < 8)
│   ├── voice_sync.py          # ElevenLabs (or edge-tts fallback) + faster-whisper word timestamps
│   ├── prepare_reel.py        # Bundles plan.json + timestamps.json -> templates/reel_base/data.js
│   └── run_all.py             # End-to-end orchestrator
├── templates/
│   └── reel_base/
│       ├── index.html         # 1080x1920 HyperFrames composition
│       ├── reel.css           # Broadcast layout, stat bars, kinetic caption dock
│       └── reel.js            # Paused GSAP timeline synced to timestamps.json
├── output/                    # Generated clusters, plan.json, review_log.json, voiceover, timestamps, mp4
├── .env.example
└── requirements.txt
```

## Setup

1. Install Python dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in any API keys:
   - `GEMINI_API_KEY` or `OPENAI_API_KEY` (optional — falls back to deterministic local mode if unset)
   - `ELEVENLABS_API_KEY` (optional — falls back to free `edge-tts` if unset)
3. Ensure **Node.js >= 22.19+** and **FFmpeg** are installed on `PATH` for `npx hyperframes render`.

## Run the Pipeline

### Live RSS + Full Voice Sync + Render
```powershell
python pipeline/run_all.py --render
```

### Step-by-Step
```powershell
# 1. Fetch & cluster RSS news (use --mock for offline testing)
python pipeline/fetch_news.py

# 2. Run Writer + 3-Reviewer Loop (avg score < 8 triggers revision, max 2 retries)
python pipeline/run_agents.py

# 3. Synthesize speech + exact word timestamps (use --estimate-only to preview without TTS/Whisper)
python pipeline/voice_sync.py

# 4. Bundle JSON into templates/reel_base/data.js for zero-CORS HyperFrames rendering
python pipeline/prepare_reel.py

# 5. Render final 1080x1920 MP4
npx hyperframes render -c templates/reel_base/index.html --output output/final_reel.mp4
```

### Quick Browser Preview
Open `templates/reel_base/index.html?preview=1` after running `prepare_reel.py` (or run `npx hyperframes preview`).
