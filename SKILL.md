---
name: clip-music-video-creator
description: >
  Download a music video, detect every camera cut, slice it into clips, identify the chorus
  from lyrics, and assemble a Remotion project where every clip transition snaps to a beat.
  Supports dialogue mode: extract dialogue from source video, isolate vocals with demucs,
  place dialogue at intro/outro with matching video, and duck the music like a sidechain
  compressor. Use when the user wants to remix a music video, chop up a music video into
  clips, create a highlight reel, build a video edit from a YouTube music video URL, or
  create a themed edit (love story, drama, etc.) with dialogue bookends. Triggers on:
  "remix this music video", "chop up this video", "make a montage", "use the chorus",
  "detect the cuts", "add dialogue", "love story edit", "themed edit", YouTube music video
  URLs combined with editing intent.
---

# Music Video Remix Pipeline

Take a music video URL → detect every camera cut → slice into clips → find the chorus → detect beats → build a Remotion project where every clip transition snaps to a beat.

**Every video MUST be beat-mapped. No exceptions.** Clip transitions always land on detected beats — this is what makes the edit feel musical rather than arbitrary.

## Master Folder Structure

All video generation projects live under `~/Documents/ClipVideoGeneration/`. Songs are shared at the top level across all project types. Each project type has its own `videos/` and `exports/` folders.

```
~/Documents/ClipVideoGeneration/
├── songs/                              # SHARED song assets (reused across ALL project types)
│   └── <song-name>--<artist>/
│       ├── chorus.mp3                  # Chorus audio clip
│       ├── lyrics.json                 # Canonical word-level timing (Whisper + official lyrics)
│       ├── beats.json                  # Beat grid (madmom)
│       └── info.json                   # Song metadata + YouTube URL
│
├── clip-music-videos/                  # WITH dialogue bookends (love story, themed edits)
│   ├── videos/                         # Individual video edit projects (numbered sequentially)
│   │   └── <NN>-<descriptive-name>/
│   │       ├── source.mp4              # Downloaded scene pack
│   │       ├── info.json               # YouTube URL, title, song reference
│   │       ├── clips/                  # Sliced scene clips
│   │       ├── thumbnails/             # Frame thumbnails for clip selection
│   │       ├── dialogue/               # Isolated vocal tracks (demucs)
│   │       └── project/                # Remotion project (src/, public/, package.json, etc.)
│   └── exports/                        # Final rendered videos
│       └── <NN>_<Name>.mp4
│
└── music-edits/                        # WITHOUT dialogue (pure beat-synced clip montages)
    ├── videos/                         # Same per-video structure as above (minus dialogue/)
    │   └── <NN>-<descriptive-name>/
    │       ├── source.mp4
    │       ├── info.json
    │       ├── clips/
    │       ├── thumbnails/
    │       └── project/
    └── exports/
        └── <NN>_<Name>.mp4
```

**Which type to use:**
- **clip-music-videos/** — When the edit has dialogue bookends (intro/outro speech from the source video). Uses sidechain ducking, demucs vocal isolation, dialogue subtitles.
- **music-edits/** — When the edit is purely beat-synced clips with music and lyrics. No dialogue extraction, no demucs, no sidechain. Simpler pipeline (skip steps 9a-9h).

## Song Asset Reuse (CRITICAL)

Before starting ANY new video:

1. **Check `songs/` folder** for the song being used
2. If `lyrics.json` exists → use it directly. Do NOT re-transcribe or re-derive lyrics.
3. If `beats.json` exists → use it directly. Do NOT re-run madmom.
4. If `chorus.mp3` exists → copy it to the new project's `public/audio/`
5. If the song is NEW (not in `songs/` yet):
   - Run the full pipeline (Whisper transcription, official lyrics lookup, beat detection)
   - Save chorus.mp3, lyrics.json, beats.json to `songs/<song>--<artist>/`
   - All future videos with this song skip steps 5-8

## Source URL Tracking (MANDATORY)

After downloading ANY source video:
1. Create `info.json` in the video folder with `youtube_url` and `youtube_title`
2. Update the memory reference file with the URL
3. Before downloading, check existing info.json files to avoid re-downloading the same video

## Pipeline Overview

```
YouTube URL
  ↓
1. Download (yt-dlp, H.264)
  ↓
2. Detect camera cuts (ffmpeg scene detection)
  ↓
3. Slice at cuts → individual clip files
  ↓
4. Extract thumbnails (1 frame/sec per clip, max 5)
  ↓
5. CHECK songs/ folder — if lyrics + beats exist, SKIP to step 9
  ↓
5b. Extract audio → transcribe with Whisper → get lyrics + timestamps
  ↓
6. Identify chorus (repeated lyric patterns)
  ↓
7. Extract chorus audio segment
  ↓
8. Detect beats in chorus audio (madmom) → beat grid → SAVE to songs/
  ↓
9. Select clips using thumbnails + assign beat-snapped durations
  ↓
10. Build Remotion project (clips cut on beats, lyrics from songs/ folder)
  ↓
11. Render to clip-music-videos/exports/ or music-edits/exports/
```

## Step 1: Download

Use yt-dlp with H.264 forced — macOS can't play AV1/VP9 natively.

```bash
yt-dlp -f "bestvideo[vcodec^=avc]+bestaudio" --merge-output-format mp4 \
  -o "~/Downloads/%(title)s.%(ext)s" "<URL>"
```

After download, grab metadata:
```bash
ffprobe -v quiet -print_format json -show_format -show_streams "<video>.mp4"
```

Note the fps (`r_frame_rate`), resolution, and duration — you'll need these later.

## Step 2: Detect Camera Cuts

ffmpeg's scene detection filter compares consecutive frames. A score > threshold means a cut.

```bash
ffmpeg -i "<video>.mp4" \
  -filter:v "select='gt(scene,0.3)',showinfo" \
  -vsync vfr -f null - 2>&1 \
  | grep "pts_time:" \
  | sed 's/.*pts_time:\([0-9.]*\).*/\1/' \
  | sort -n | uniq
```

**Threshold 0.3** works well for music videos (fast cuts, varied lighting). If you get too few cuts, lower to 0.25. If too many false positives (e.g., from strobe effects), raise to 0.4.

The output is a list of timestamps (seconds) where cuts occur.

## Step 3: Slice at Cut Points

For each consecutive pair of cut timestamps, extract a clip. Key details:

- **`-ss` before `-i`** for fast seeking (input seeking) — OK for slicing clips where frame-exact accuracy isn't critical
- **Video only** (`-an`) — audio comes from the chorus later
- **Re-encode** with `libx264 -preset ultrafast -crf 18` for clean cut boundaries (copy mode can't cut on non-keyframes)
- **Skip clips < 0.2s** — these are usually detection artifacts, not real shots

```python
import subprocess, json

cuts = [0.0, 0.542, 1.418, ...]  # from step 2, with 0.0 prepended and video duration appended
clips = []

for i in range(len(cuts) - 1):
    start, end = cuts[i], cuts[i + 1]
    duration = end - start
    if duration < 0.2:
        continue
    idx = len(clips)
    clips.append({"index": idx, "start": start, "end": end, "duration": round(duration, 3)})
    subprocess.run([
        "ffmpeg", "-ss", str(start), "-i", VIDEO_PATH,
        "-t", str(duration), "-an",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
        "-y", f"{OUT_DIR}/clip_{idx:03d}.mp4"
    ], capture_output=True)

# Save metadata
with open(f"{OUT_DIR}/clips.json", "w") as f:
    json.dump(clips, f, indent=2)
```

This produces `clip_000.mp4`, `clip_001.mp4`, etc. plus a `clips.json` manifest.

## Step 4: Extract Thumbnails

Extract representative frames from each clip so you can **see** what's in each shot before selecting clips for the final video. This prevents blind selection (e.g., accidentally using a black intro frame as the opening shot).

```bash
python ~/.claude/skills/clip-music-video-creator/scripts/extract_thumbnails.py <clips_dir>
```

The script reads `clips.json` from the parent directory and produces:
- `thumbnails/clip_000_0.jpg`, `clip_000_1.jpg`, ... (1 frame per second, max 5 per clip)
- `thumbnails/manifest.json` — maps each clip index to its thumbnail files + timestamps

**How it works**: For each clip, it calculates evenly spaced timestamps based on duration (1fps, capped at 5 frames). Short clips (<1s) get a single frame at the midpoint. Each frame is extracted with `ffmpeg -frames:v 1 -q:v 5` (quality 5 = good JPEG without being huge).

**Using thumbnails for clip selection**: Read the thumbnail images to understand the visual content of each clip. This lets you:
- Skip black/blank frames, title cards, logos
- Identify the most visually striking shots (food close-ups, action, landscapes)
- Choose clips that tell a visual story rather than random selection
- Avoid duplicate-looking shots

## Step 5: Extract Audio + Transcribe

### Extract audio

WAV for analysis, but Whisper has a **25MB upload limit** — convert to MP3 first.

```bash
# Extract as MP3 (small enough for Whisper)
ffmpeg -i "<video>.mp4" -vn -c:a libmp3lame -b:a 128k "<output>.mp3" -y
```

### Transcribe with Whisper

```python
import openai, json

client = openai.OpenAI()
with open("<audio>.mp3", "rb") as f:
    result = client.audio.transcriptions.create(
        model="whisper-1",
        file=f,
        response_format="verbose_json",
        timestamp_granularities=["segment"]
    )

segments = [{"start": s.start, "end": s.end, "text": s.text} for s in result.segments]
```

This gives you timestamped lyrics segments.

## Step 6: Identify the Chorus

The chorus is the section of lyrics that **repeats**. Look for segments with similar text appearing at multiple timestamps.

**Pattern**: In most songs, the hook/chorus appears 2-3 times. Find the first repeated phrase cluster — that's your chorus. Compare the opening lines of each segment group; if the same words appear at e.g., 0s, 72s, and 128s, those are chorus occurrences.

**Which occurrence to use**: The second occurrence (first return after a verse) is usually the most natural and energetic. It avoids intro buildup and has full instrumental backing.

Record the start and end timestamps of the chosen chorus occurrence.

## Step 7: Extract Chorus Audio

```bash
ffmpeg -i "<video>.mp4" -ss <chorus_start> -to <chorus_end> \
  -vn -c:a libmp3lame -b:a 192k "<output>/chorus.mp3" -y
```

Note the chorus duration — this determines the total video length.

## Step 8: Detect Beats in Chorus Audio (MANDATORY)

**Every video must be beat-mapped.** Use madmom to detect beat positions in the chorus audio. This creates the grid that all clip transitions snap to.

```python
import madmom
import numpy as np
import json

proc = madmom.features.beats.DBNBeatTrackingProcessor(fps=100)
act = madmom.features.beats.RNNBeatProcessor()("<project>/public/audio/chorus.mp3")
beats = proc(act)

bpm = round(60 / np.mean(np.diff(beats)), 1)
beat_frames = [round(b * 30) for b in beats]  # at 30fps

print(f"BPM: {bpm}, Beats: {len(beats)}")

# Save beat grid
with open("<project>/beats.json", "w") as f:
    json.dump({
        "bpm": bpm,
        "beats": beats.tolist(),
        "beat_frames_30fps": beat_frames
    }, f, indent=2)
```

**Use the venv**: `~/.claude/skills/venv/bin/python3` (madmom is already installed).

The beat grid is the backbone of the edit — every clip cut must land on one of these beat frames.

## Step 9: Select Clips + Assign Beat-Snapped Durations

Two things happen in this step: **visual selection** (using thumbnails) and **rhythmic placement** (using the beat grid).

### Visual selection (from thumbnails)

Read thumbnail images to understand each clip's content:
- **Skip**: Black/blank frames, static title cards, logos, end credits
- **Prefer**: Visually dynamic shots (close-ups, action, movement, vivid colors)
- **Story arc**: Open with a striking establishing shot, build energy in the middle, close with a memorable image
- **Variety**: Don't pick consecutive clips from the same scene — spread selections across the full source

### Beat-snapped duration assignment

Once you've chosen ~15-18 clips, assign each a duration that spans exactly N beats (usually 2 beats per clip for punchy music video pace, 3 beats for breathing room).

```python
# Example: 132 BPM, 33 beats across 15s chorus
# 16 clips × 2 beats each = 32 beats → fills the chorus

beat_frames = [round(b * 30) for b in beats]  # from Step 8
total_video_frames = int(chorus_duration * 30)

clip_assignments = []
beat_idx = 0
for i, clip_index in enumerate(selected_clips):
    start_frame = 0 if i == 0 else beat_frames[beat_idx]
    beat_idx += 2  # 2 beats per clip (adjust for pacing)
    end_frame = total_video_frames if i == len(selected_clips) - 1 else beat_frames[beat_idx]
    clip_assignments.append({
        "clip": clip_index,
        "frames": end_frame - start_frame
    })
```

**Pacing guidelines**:
- **2 beats per clip** (~0.9s at 130 BPM) — punchy, high-energy, standard for music videos
- **3 beats per clip** (~1.4s) — gives breathing room for dramatic shots
- **Mix** — use 2-beat for action clips, 3-beat for establishing/closing shots
- **First clip** can span 2-3 beats for a slightly longer opening reveal
- **Last clip** should end exactly at the final beat or final frame

## Step 10: Build Remotion Project (Beat-Synced)

### Project structure

```
output/<project-name>/
├── src/
│   ├── index.ts          # registerRoot
│   ├── Root.tsx           # Composition definition
│   └── <Name>.tsx         # Main video component
├── public/
│   ├── clips/             # All sliced clip files
│   ├── audio/chorus.mp3   # Chorus audio
│   └── clips.json         # Clip metadata
├── package.json
├── tsconfig.json
└── remotion.config.ts
```

### Clip durations come from the beat grid

Do NOT hand-pick frame durations. Use the beat grid from Step 8. Each clip spans exactly N beats (usually 2). The `beats.json` file has `beat_frames_30fps` — use those as your Sequence `from` values.

### Frame math

- **FPS**: 30 (standard for web video)
- **Total frames** = chorus_duration_seconds × 30
- Each clip boundary = a beat frame from `beats.json`
- Typical: 2 beats per clip (~0.9s at 130 BPM), 3 beats for hero shots

### Component pattern

```tsx
const CLIP_SEQUENCE: { clip: number; frames: number }[] = [
  { clip: 34, frames: 39 },  // beat 0-2 (from beat grid)
  { clip: 8,  frames: 27 },  // beat 2-4
  // ... every transition snaps to a beat
];

// Use OffthreadVideo for each clip in a Sequence
<AbsoluteFill>
  <Audio src={staticFile("audio/chorus.mp3")} volume={1} />
  {CLIP_SEQUENCE.map((entry, i) => {
    const from = runningTotal;
    runningTotal += entry.frames;
    return (
      <Sequence key={i} from={from} durationInFrames={entry.frames}>
        <OffthreadVideo
          src={staticFile(`clips/clip_${String(entry.clip).padStart(3, "0")}.mp4`)}
          style={{ width: "100%", height: "100%", objectFit: "cover" }}
        />
      </Sequence>
    );
  })}
</AbsoluteFill>
```

### Transitions should match the beat energy

- **Scale punch** (1.1x → 1.0x in 4 frames) — hits hard with the beat
- **Ken Burns** (slow 1.0x → 1.05x zoom) — for hero/establishing shots
- **Drift** (gentle horizontal pan) — adds subtle motion
- **2-frame fade-in** — snappy, not mushy. Beats are percussive, transitions should be too.

### package.json scripts

Always use `npx remotion` — not `bun`:

```json
{
  "scripts": {
    "dev": "npx remotion studio",
    "render": "npx remotion render <CompositionName> out/video.mp4"
  }
}
```

### Dependencies

```json
{
  "@remotion/cli": "4.0.301",
  "@remotion/player": "4.0.301",
  "react": "^19.0.0",
  "react-dom": "^19.0.0",
  "remotion": "4.0.301"
}
```

## Step 11: Launch & Preview

```bash
cd output/<project-name> && npm install && npm run dev
```

Tell the user the localhost URL (usually http://localhost:3000). They preview in browser, request changes, and you edit the source files — Remotion hot-reloads.

To render final output:
```bash
npm run render
```

## Troubleshooting

| Problem | Fix |
|---------|-----|
| Whisper 413 error (file too large) | Convert to MP3 at 128k before uploading — WAV is too big |
| Too few cuts detected | Lower scene threshold to 0.25 |
| Too many false cuts (strobes, flashes) | Raise threshold to 0.4 |
| Clips have audio bleed | Ensure `-an` flag is on the ffmpeg slice command |
| QuickTime won't play downloaded video | Re-download with `bestvideo[vcodec^=avc]` (H.264) |
| yt-dlp format errors | `brew upgrade yt-dlp` and retry with `--cookies-from-browser chrome` |
| Remotion can't find clips | Clips must be in `public/clips/` — Remotion's `staticFile()` serves from `public/` |
| create-video interactive prompt hangs | Scaffold the project manually (package.json + src/ + tsconfig) instead |
| Dialogue lip sync is off | Use `-ss` AFTER `-i` (not before) for frame-accurate seeking. Extract audio and video from exact same timestamps. Never use `OffthreadVideo` `startFrom` for dialogue. |
| Wrong lyrics showing in subtitles | Check you're using lyrics from `songs/` canonical file, not re-transcribing. Ensure chorus.mp3 matches the section you're displaying lyrics for. |
| Genius.com blocked by bot protection | Use songlyrics.com as fallback — no auth needed, reliable scraping |

## Lyrics Pipeline (Canonical Timing)

The lyrics timing file (`lyrics.json`) lives in the song folder and is reused by ALL videos using that song. It contains word-level frame positions at 30fps.

### Generating lyrics.json (first time only)

1. **Transcribe chorus.mp3 with Whisper word-level API**:
```python
import openai
client = openai.OpenAI()
with open("chorus.mp3", "rb") as f:
    result = client.audio.transcriptions.create(
        model="whisper-1", file=f,
        response_format="verbose_json",
        timestamp_granularities=["word"]
    )
words = [{"word": w.word.strip(), "start": w.start, "end": w.end} for w in result.words]
```

2. **Fetch official lyrics** — Whisper mishears words. Get the real lyrics:
   - Try `songlyrics.com` (reliable, no auth needed)
   - Fallback: `genius.com` (may be blocked by bot protection)
   - Match Whisper's words to official lyrics by position, replacing Whisper's text with official text while keeping Whisper's timing

3. **Convert to frame positions** and save:
```python
lyrics_json = {
    "song": "Song Name",
    "artist": "Artist",
    "section": "chorus",
    "fps": 30,
    "lines": [
        {
            "text": "I know nothing could matter",
            "from_frame": 0, "to_frame": 113,
            "words": [
                {"word": "I", "from_frame": 0, "to_frame": 15},
                {"word": "know", "from_frame": 16, "to_frame": 43},
                # ...
            ]
        },
        # ...
    ]
}
```

### Using lyrics.json in Remotion

Convert `lyrics.json` to the `LYRIC_LINES` TypeScript constant. Each line has `from`/`to` (frame range) and `words` array with per-word `from`/`to`. The `LyricsOverlay` component reads `useCurrentFrame()` and highlights the active word.

```tsx
interface LyricWord { word: string; from: number; to: number; }
interface LyricLine { from: number; to: number; words: LyricWord[]; }
```

**Important**: Lyrics only display during the music montage section. Use `isInDialogue(frame)` to suppress lyrics during dialogue bookends.

## Lyrics Subtitles (DEFAULT: always on)

**Every clip music video MUST have lyrics subtitles by default.** Use `--no-subtitles` flag to opt out.

### Subtitle style (simple + elegant):
- Full line appears at once, all words visible
- Fade in (8 frames) / fade out (12 frames)
- Current word = full brightness, other words = 65% opacity (dimmed)
- No scaling, no position changes, no springs — nothing moves
- Position: `bottom: 25%` (quarter up from bottom), centered
- Font: Inter/SF Pro, 48px, weight 700, uppercase, drop shadow
- One line at a time — no overlapping lines

### Remotion pattern:
```tsx
// Each line: absolute positioned, fixed spot, simple fade
{line.words.map((word, wi) => {
  const isActive = frame >= word.startFrame && frame < word.endFrame;
  return <span style={{ opacity: isActive ? 1 : 0.65 }}>{word.text}</span>;
})}
```

## Word-Level Lyrics Alignment

Use the word alignment pipeline to get per-word timing for subtitles:

```bash
~/.claude/skills/venv/bin/python3 ~/.claude/skills/clip-music-video-creator/scripts/word_align.py \
  "<audio_file>" "<song_name>" \
  --genius-url "<genius_lyrics_url>" \
  --artist "<artist_name>"
```

**Script**: `scripts/word_align.py`

### Pipeline:
1. **Genius.com lyrics** (source of truth for words) — scrape `data-lyrics-container="true"` divs, no API key needed
2. **OpenAI Whisper API** word-level (`timestamp_granularities=["word"]`) — approximate timing per word
3. **faster-whisper** (local, CTranslate2, medium model) — second timing source with confidence scores
4. **Ensemble** — prefer faster-whisper when confidence > 0.9, average when sources agree (<60ms), API fallback otherwise. Use `--no-ensemble` for API-only (faster, ~6s vs ~37s)
5. **Section identification** — Whisper output identifies which part of the full song the clip covers
6. **Fuzzy alignment** — match Whisper words to Genius lyrics, correcting mishearings
7. **Energy onset detection** — extract audio energy envelope, snap word starts to nearest vocal onset (±120ms)
8. **Save** — per-word entries to beatmap JSON + regenerate SRT

### Key rules:
- **Genius.com is the source of truth for lyrics text.** NEVER trust Whisper's words — only its timing.
- Whisper commonly mishears lyrics (e.g., "all you need" → "more you need", "we are" → "we own")
- Use `--lines` to override section matching if the auto-detection picks the wrong section
- Output is one word per lyric cue in Beat Map Studio — user tweaks in BMS, then timing flows to Remotion/CapCut
- The `--genius-url` flag takes the full Genius page URL (e.g., `https://genius.com/Artist-song-title-lyrics`)
- If you don't have the URL, the script can search Genius automatically via their API

### Dependencies:
- `openai` (Whisper API) — in skills venv
- `faster-whisper` (local CTranslate2) — in skills venv, medium model, CPU int8
- `beautifulsoup4` (Genius scraping) — in skills venv
- First run downloads faster-whisper medium model (~1.5GB), cached after

### Accuracy:
- ~90-93% accurate out of the box (ensemble improves over API-only)
- Slow ballads (< 80 BPM) = better accuracy (words spaced apart)
- Fast rap/dense lyrics = lower accuracy, more manual tweaking needed
- Energy onset snapping corrects ~40-80% of Whisper's timing slop

## Customization Options

- **Chorus selection**: User can pick which chorus occurrence (1st, 2nd, 3rd) or specify custom start/end times
- **Clip ordering**: Chronological (default), random shuffle, or energy-based (louder segments of audio → more cuts)
- **Transitions**: None (hard cuts), fade, scale punch, or wipe between clips
- **Aspect ratio**: 1920x1080 (default), 1080x1080 (square/TikTok), 1080x1920 (vertical)
- **Video length**: Defaults to chorus length, but user can specify a different section (verse, bridge, full song)
- **Dialogue mode**: Add `--dialogue` to extract dialogue from source and create intro/outro bookends (see below)

## Dialogue Mode (`--dialogue`)

Add dialogue from the source video as intro/outro bookends over the beat-synced music edit. The music plays continuously but ducks under dialogue like a sidechain compressor.

**Target length**: 25-40 seconds total (dialogue intro + music edit + dialogue outro).

### Pipeline additions (after Step 9)

```
9a. Transcribe source video → find all dialogue segments
  ↓
9b. Select dialogue lines that match the theme (love story, drama, etc.)
  ↓
9c. Extract dialogue audio + matching video at exact same timestamps
  ↓
9d. Isolate vocals with demucs (remove background score)
  ↓
9e. Verify every word with Whisper + faster-whisper ensemble
  ↓
9f. Extend song audio to cover full video duration (dialogue + music + dialogue)
  ↓
9g. Re-detect beats for the extended audio
  ↓
9h. Build Remotion composition with sidechain ducking
```

### Step 9a: Transcribe Source Video for Dialogue

```python
import openai, json

client = openai.OpenAI()
# Extract full audio from source
# ffmpeg -i source.mp4 -vn -c:a libmp3lame -b:a 128k source_audio.mp3

with open("source_audio.mp3", "rb") as f:
    result = client.audio.transcriptions.create(
        model="whisper-1",
        file=f,
        response_format="verbose_json",
        timestamp_granularities=["segment"]
    )

segments = [{"start": s.start, "end": s.end, "text": s.text.strip()} for s in result.segments]
```

### Step 9b: Select Dialogue Lines

Choose lines that:
- **Match the theme** — for a love story: vulnerability, longing, confession
- **Work as bookends** — intro sets up emotional context, outro delivers payoff
- **Have natural pauses** — start/end at sentence boundaries, not mid-speech
- **Are clean** — no overlapping speakers, no background noise

**Good patterns for themes:**
- **Love story**: Vulnerability → confession (intro: longing/conflict, outro: declaration)
- **Drama**: Tension → resolution
- **Empowerment**: Doubt → determination

### Step 9c: Extract Dialogue Audio + Matching Video

**CRITICAL: Audio and video MUST come from the exact same timestamps.** The viewer sees the character speaking and hears their voice — any mismatch is immediately noticeable.

**Lip Sync Rule**: Use `-ss` AFTER `-i` (output seeking) for frame-accurate extraction. Using `-ss` BEFORE `-i` (input seeking) seeks to the nearest keyframe and can cause lip sync drift of 0.5-2s.

```bash
# Extract dialogue audio — note -ss AFTER -i for frame accuracy
ffmpeg -i source.mp4 -ss <start_time> -t <duration> -vn -c:a libmp3lame -b:a 192k \
  -y project/public/audio/dialogue_intro.mp3

# Extract matching video (SAME timestamps, SAME -ss placement!)
ffmpeg -i source.mp4 -ss <start_time> -t <duration> -an \
  -c:v libx264 -preset ultrafast -crf 18 \
  -y project/public/clips/dialogue_intro.mp4
```

**NEVER use `OffthreadVideo`'s `startFrom` prop for dialogue clips** — it seeks to the nearest keyframe, not the exact frame, causing lip sync drift. Instead, extract the video from the exact same timestamp range as the audio so both start at frame 0 = first word.

**Padding rule**: Always add 2 seconds of padding AFTER the estimated last word timestamp. Speech tails off — cutting exactly at the last word's Whisper timestamp will truncate it. Extract generously, then verify through the Dialogue Validation Loop (Step 9e-ii).

**DIALOGUE_END MUST be calculated from actual Whisper word timing, NOT estimated or hardcoded.**
- Run the ensemble alignment (Step 9e) BEFORE setting DIALOGUE_END
- Formula: `DIALOGUE_END = ceil((ensemble_last_word_end + 0.8) * fps)`
- NEVER hardcode DIALOGUE_END without checking against actual speech duration
- The 0.8s breathing room accounts for speech tails and natural silence after the last word

### Step 9d: Isolate Vocals with Demucs

The source video has background score mixed with dialogue. If you play that raw audio over the song, you get two competing music tracks. Demucs separates vocals from everything else.

```bash
# demucs is installed via conda (not the skills venv)
demucs --two-stems vocals -o /tmp/demucs_out dialogue_intro.mp3
demucs --two-stems vocals -o /tmp/demucs_out dialogue_outro.mp3

# Output: /tmp/demucs_out/htdemucs/<name>/vocals.wav (clean dialogue)
# Convert to MP3
ffmpeg -i /tmp/demucs_out/htdemucs/dialogue_intro/vocals.wav \
  -c:a libmp3lame -b:a 192k dialogue_intro_vocals.mp3
```

**Dependency**: `demucs` (installed via conda/pip, requires PyTorch). Also needs `torchcodec` for saving.

**Use the isolated vocals** (`_vocals.mp3`) in the Remotion component, NOT the raw dialogue audio. This ensures only the voice plays over the song.

### Step 9d-ii: Normalize Dialogue Audio (Post-Isolation)

After demucs isolation, the dialogue vocals are often significantly quieter than the song audio. **Always check and normalize.**

```bash
# Check levels
ffmpeg -i dialogue_vocals.mp3 -af "volumedetect" -f null - 2>&1 | grep mean_volume
ffmpeg -i chorus.mp3 -af "volumedetect" -f null - 2>&1 | grep mean_volume

# If dialogue is >10 dB quieter than song, normalize to -16 LUFS
ffmpeg -i dialogue_vocals.mp3 -af "loudnorm=I=-16:LRA=11:TP=-1.5" \
  -c:a libmp3lame -b:a 192k dialogue_vocals_norm.mp3 -y
```

Target: dialogue should be within 5-8 dB of the song mean volume. The sidechain ducking helps, but if dialogue is 20+ dB quieter it won't be audible even when music is ducked.

### Step 9d-iii: Content Safety

When selecting clips and dialogue, **avoid graphic content**:
- No self-harm, violence, or gore
- No explicit nudity
- No graphic drug use
- Review thumbnails carefully before selecting clips
- If a source video contains such content, skip those clips entirely

### Step 9e: Verify Every Word (Ensemble Alignment)

**CRITICAL: Do NOT trust a single extraction without verification.** Run both Whisper sources on the extracted dialogue clip to confirm every word is fully captured.

```python
# 1. Whisper API (word-level)
result = client.audio.transcriptions.create(
    model="whisper-1", file=f,
    response_format="verbose_json",
    timestamp_granularities=["word"]
)

# 2. faster-whisper (phoneme-level, local)
from faster_whisper import WhisperModel
model = WhisperModel("medium", compute_type="int8")
segments, info = model.transcribe(audio_path, word_timestamps=True, language="en")
```

**Check for truncation**: If the last word from either source appears cut off (e.g., "tormen..." instead of "torment"), the extraction is too short. Re-extract with more padding and re-verify.

**Ensemble for dialogue timing** (used for subtitle display and sidechain regions):
- faster-whisper confidence > 0.9 → use faster-whisper timing
- Both sources agree within 60ms → average them
- Otherwise → use Whisper API timing

### Step 9e-ii: Dialogue Validation Loop (MANDATORY for all dialogue videos)

This is a deterministic, gated validation pipeline. Every gate is NON-NEGOTIABLE. If a gate fails, the pipeline loops back and fixes before proceeding. A dialogue video should NEVER be exported with truncated speech.

#### Phase 1: Extract + Verify

1. Extract dialogue clip with `-ss` AFTER `-i` for frame accuracy
2. Add 2s padding after the estimated last word timestamp
3. Run Whisper API word-level on the extracted audio
4. Run faster-whisper (local, medium model) on the same audio
5. Ensemble: take the LATER end time of the two sources for the last word
6. **GATE CHECK**: If last word ends within 0.3s of clip end → re-extract with more padding, repeat from step 3

#### Phase 2: Calculate + Validate Timing

7. `DIALOGUE_END_SECONDS = last_word_end + 0.8` (breathing room)
8. `DIALOGUE_END_FRAMES = ceil(DIALOGUE_END_SECONDS * 30)`
9. **GATE CHECK**: If `DIALOGUE_END_FRAMES > total_frames * 0.35` → the dialogue line is too long for this song length. Either:
   - Choose a shorter dialogue line, OR
   - Use a longer song version
10. `MONTAGE_START = DIALOGUE_END_FRAMES` (snap to nearest beat)
11. Verify montage has enough frames remaining for at least 4 clips

#### Phase 3: Post-Render QA

12. After rendering, extract audio from the rendered MP4
13. Run Whisper on the rendered audio (just the first `DIALOGUE_END_SECONDS`)
14. **GATE CHECK**: Compare detected words to expected dialogue text
    - If any expected word is MISSING → the dialogue was truncated
    - Re-check DIALOGUE_END timing, increase if needed, re-render
15. If all words present → PASS, video is good

#### Summary of gates

| Gate | Check | On Failure |
|------|-------|------------|
| Gate 1 (Phase 1, step 6) | Last word ends > 0.3s before clip end | Re-extract with more padding, re-run Whisper |
| Gate 2 (Phase 2, step 9) | DIALOGUE_END_FRAMES <= 35% of total | Choose shorter line or longer song |
| Gate 3 (Phase 3, step 14) | All expected words detected in render | Increase DIALOGUE_END, re-render |

### Step 9f: Song Length & Natural Fade-Out

**Target total video duration: 30-40 seconds.** Longer videos lose engagement. Find a natural endpoint:
- After "die on this hill" (~35s) is a natural breath/fade point in most songs
- Cut on a beat or at a point where the song naturally decays
- Apply a gentle volume fade-out over the last 45 frames (~1.5s) in the musicVolume function
- The outro dialogue should end at or before the song fade-out

**Song audio must cover the FULL video duration** (dialogue + music edit + dialogue). If the original chorus extraction is too short, re-extract a longer section:

```bash
ffmpeg -i "<song_source>" -vn -ss 0 -t <total_video_seconds + 2> \
  -c:a libmp3lame -b:a 192k project/public/audio/chorus.mp3
```

### Step 9g: Re-detect Beats

After extending the audio, re-run madmom to get the full beat grid:

```python
proc = madmom.features.beats.DBNBeatTrackingProcessor(fps=100)
act = madmom.features.beats.RNNBeatProcessor()("chorus.mp3")
beats = proc(act)
```

### Step 9h: Sidechain Compression (Music Ducking)

The song plays continuously from frame 0 to the end. When dialogue is present, the music ducks to ~15% volume. When dialogue stops, it rides back up.

**Sidechain parameters:**
- **Attack**: 6 frames (~0.2s) — fast knockdown when dialogue signal arrives
- **Release**: 18 frames (~0.6s) — smooth ride-up when signal stops
- **Duck floor**: 0.15 (15% volume)
- **Lookahead**: Attack begins ~6 frames BEFORE dialogue starts (pre-duck)
- **Stay ducked threshold**: 45 frames (~1.5s) — if the next phrase starts within this window, DON'T ride back up between phrases. This prevents jarring volume pumping between close dialogue lines.

**Speech regions**: Define precise frame ranges for each speech phrase (from ensemble alignment). The sidechain ducks per-phrase. If two phrases are close together (gap < STAY_DUCKED), the music stays ducked through the gap instead of briefly riding back up.

```tsx
const ATTACK = 6;
const RELEASE = 18;
const DUCK = 0.15;
const STAY_DUCKED = 45; // if next phrase within 1.5s, stay ducked

const SPEECH_REGIONS: [number, number][] = [
  [0, 116],     // phrase 1
  [125, 222],   // phrase 2 — gap of 9 frames, stays ducked
  // ...
];

function musicVolume(frame: number): number {
  for (let i = 0; i < SPEECH_REGIONS.length; i++) {
    const [start, end] = SPEECH_REGIONS[i];
    const nextStart =
      i < SPEECH_REGIONS.length - 1 ? SPEECH_REGIONS[i + 1][0] : Infinity;
    const gapToNext = nextStart - end;

    if (frame >= start - ATTACK && frame < start)
      return interpolate(frame, [start - ATTACK, start], [1.0, DUCK], {clamp});
    if (frame >= start && frame <= end) return DUCK;
    if (frame > end && frame < nextStart) {
      // If next phrase is close, stay ducked through the gap
      if (gapToNext <= STAY_DUCKED) return DUCK;
      // Otherwise release normally
      if (frame < end + RELEASE)
        return interpolate(frame, [end, end + RELEASE], [DUCK, 1.0], {clamp});
    }
  }
  // Gentle fade out at end of video
  if (frame > TOTAL_FRAMES - 45)
    return interpolate(frame, [TOTAL_FRAMES - 45, TOTAL_FRAMES], [1.0, 0], {clamp});
  return 1.0;
}
```

### Dialogue Subtitles

During dialogue sections, show dialogue text in **yellow italic**. During music sections, show song lyrics in **white uppercase** (word-by-word highlight). Never show both simultaneously.

```tsx
// Dialogue: yellow, italic, sentence-level display
const DIALOGUE_STYLE = {
  fontSize: 42,
  fontWeight: 600,
  fontStyle: "italic",
  color: "#FFD700",  // gold/yellow
};

// Song lyrics: white, uppercase, word-level highlight
const LYRIC_STYLE = {
  fontSize: 48,
  fontWeight: 700,
  textTransform: "uppercase",
  color: "white",
};

// Toggle based on whether we're in a dialogue region
function isInDialogue(frame: number): boolean {
  return SPEECH_REGIONS.some(([s, e]) => frame >= s - 10 && frame <= e + 10);
}
```

### Dialogue Visual Pattern

During dialogue, the video clip MUST match the audio source — show the actual scene the dialogue comes from, with a slow Ken Burns zoom (1.0x → 1.06x over ~10s). During the music edit, use the fast beat-synced cuts with scale punch transitions.

```tsx
// Dialogue sections: slow zoom, matching video
<Sequence from={0} durationInFrames={firstBeatFrame}>
  <DialogueClip src="clips/dialogue_intro.mp4" />
</Sequence>

// Music section: beat-synced fast cuts
{BEAT_SEQUENCE.map((entry, i) => (
  <Sequence key={i} from={entry.from} durationInFrames={entry.duration}>
    <ClipWithPunch clip={entry.clip} />
  </Sequence>
))}

// Dialogue outro: slow zoom, matching video
<Sequence from={lastBeatEnd} durationInFrames={TOTAL - lastBeatEnd}>
  <DialogueClip src="clips/dialogue_outro.mp4" />
</Sequence>
```

### Themed Clip Selection

When using dialogue mode, clip selection should reinforce the theme:

**Love story clips** (look for in thumbnails):
- Two-shots of the couple together (events, ballrooms, conversations)
- Close-ups showing romantic/tender expressions
- Dance scenes, walking together, laughing
- Solo beauty shots of each character (longing, pensive, determined)
- Reprise key couple shots near the end for emotional bookending

**Story arc through the music section:**
1. **Opening** (first 2-3 clips): Connection/meeting shots
2. **Build** (middle clips): Joy together, dancing, intimacy
3. **Tension** (2-3 clips): Solo pensive shots, dramatic framing
4. **Climax** (final clips): Passionate moments, reprises of couple shots

### Complete Project Structure (Dialogue Mode)

```
project/
├── src/
│   ├── index.ts
│   ├── Root.tsx              # Both compositions registered
│   ├── <Name>Edit.tsx        # Music-only version
│   └── <Name>LoveStory.tsx   # Dialogue version
├── public/
│   ├── clips/
│   │   ├── clip_000.mp4...   # Scene clips (video only)
│   │   ├── dialogue_intro.mp4  # Dialogue video (matching audio timestamps)
│   │   └── dialogue_outro.mp4  # Dialogue video (matching audio timestamps)
│   ├── audio/
│   │   ├── chorus.mp3          # Song audio (extended to cover full video)
│   │   ├── dialogue_intro_vocals.mp3  # Isolated vocals (demucs)
│   │   └── dialogue_outro_vocals.mp3  # Isolated vocals (demucs)
│   └── clips.json
├── package.json
├── tsconfig.json
└── remotion.config.ts
```

### Dialogue Troubleshooting

| Problem | Fix |
|---------|-----|
| Dialogue word gets cut off | Add 1-2s padding after last Whisper timestamp, re-verify with both sources |
| Background music bleeds through dialogue | Run demucs vocal isolation, use `_vocals.mp3` files |
| Music duck sounds abrupt/robotic | Increase RELEASE to 24 frames (~0.8s), decrease ATTACK to 4 frames |
| Music duck sounds too gradual | Decrease RELEASE to 12 frames (~0.4s), increase ATTACK to 8 frames |
| Two music tracks competing | You're using raw dialogue audio instead of isolated vocals — switch to demucs output |
| Song ends before video | Re-extract longer song audio, re-detect beats for extended section |
| demucs fails with torchcodec error | `pip install torchcodec` |
| Dialogue subtitles overlap song lyrics | Check `isInDialogue()` covers full speech region + 10 frame padding |
