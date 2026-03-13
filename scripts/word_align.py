#!/usr/bin/env python3
from __future__ import annotations
"""
Word-level lyrics alignment pipeline.

Combines:
1. Genius.com lyrics (source of truth for words)
2. Whisper word-level timestamps (approximate timing)
3. Energy onset detection (refine word start boundaries)

Output: per-word beatmap lyrics entries for Beat Map Studio.

Usage:
    python word_align.py <audio_path> <song_name> [--genius-url URL]

The script:
- Runs Whisper with word-level timestamps on the audio
- Fetches official lyrics from Genius (or uses --genius-url)
- Identifies which section of the song the audio clip covers
- Aligns Whisper words to official lyrics
- Refines timing with energy onset detection
- Saves per-word entries to the beatmap JSON
- Regenerates the SRT
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ANALYSES_DIR = Path(os.path.expanduser("~/.claude/media-analyses/songs"))


# =============================================================================
# Step 1: Genius lyrics fetch
# =============================================================================

def fetch_genius_lyrics(genius_url: str) -> str | None:
    """Fetch lyrics from a Genius.com song page. No API key needed."""
    from bs4 import BeautifulSoup

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }
    try:
        req = urllib.request.Request(genius_url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        print(f"  ✗ Genius fetch failed: {e}")
        return None

    soup = BeautifulSoup(html, "html.parser")
    containers = soup.find_all("div", attrs={"data-lyrics-container": "true"})
    if not containers:
        return None

    parts = []
    for container in containers:
        for br in container.find_all("br"):
            br.replace_with("\n")
        parts.append(container.get_text(separator="\n"))

    lyrics = "\n".join(parts).strip()
    # Clean up section headers and extra whitespace
    return re.sub(r"\n{3,}", "\n\n", lyrics)


def search_genius_url(song_name: str, artist: str = "") -> str | None:
    """Search Genius for a song and return the lyrics page URL."""
    query = f"{song_name} {artist}".strip().replace(" ", "+")
    search_url = f"https://genius.com/api/search/song?q={query}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36"
        )
    }
    try:
        req = urllib.request.Request(search_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        hits = data.get("response", {}).get("sections", [{}])[0].get("hits", [])
        if hits:
            return hits[0]["result"]["url"]
    except Exception as e:
        print(f"  ✗ Genius search failed: {e}")
    return None


def parse_genius_lines(raw_lyrics: str) -> list[str]:
    """Parse Genius lyrics into clean lines, removing section headers and metadata."""
    lines = []
    for line in raw_lyrics.split("\n"):
        line = line.strip()
        # Skip section headers like [Chorus], [Verse 1], metadata
        if not line or line.startswith("[") or line.endswith("]"):
            continue
        # Skip Genius metadata lines
        if any(skip in line.lower() for skip in [
            "contributor", "translation", "lyrics from", "live performance",
            "you might also like", "embed"
        ]):
            continue
        lines.append(line)
    return lines


# =============================================================================
# Step 2: Whisper word-level transcription
# =============================================================================

def run_whisper_api(audio_path: str) -> list[dict]:
    """Run OpenAI Whisper API with word-level timestamps (~3s, costs API tokens)."""
    import openai

    mp3_path = "/tmp/word_align_whisper.mp3"
    subprocess.run(
        ["ffmpeg", "-i", audio_path, "-c:a", "libmp3lame", "-b:a", "192k", "-y", mp3_path],
        capture_output=True,
    )

    client = openai.OpenAI()
    with open(mp3_path, "rb") as f:
        result = client.audio.transcriptions.create(
            model="whisper-1",
            file=f,
            response_format="verbose_json",
            timestamp_granularities=["word"],
        )

    return [{"word": w.word.strip(), "start": w.start, "end": w.end} for w in result.words]


def run_faster_whisper(audio_path: str, model_size: str = "medium") -> list[dict]:
    """Run faster-whisper locally with word-level timestamps + confidence scores (~75s on CPU)."""
    from faster_whisper import WhisperModel

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, info = model.transcribe(audio_path, word_timestamps=True, language="en")

    words = []
    for segment in segments:
        for word in segment.words:
            words.append({
                "word": word.word.strip(),
                "start": round(word.start, 3),
                "end": round(word.end, 3),
                "probability": round(word.probability, 3),
            })
    return words


def ensemble_timestamps(api_words: list[dict], fw_words: list[dict]) -> list[dict]:
    """Ensemble API + faster-whisper timestamps. Prefer FW when confident, average when close."""
    ensembled = []
    for i in range(min(len(api_words), len(fw_words))):
        a, f = api_words[i], fw_words[i]
        diff_start = abs(f["start"] - a["start"])

        if f.get("probability", 0) > 0.9:
            start, end, source = f["start"], f["end"], "FW-high"
        elif diff_start < 0.06:
            start = (a["start"] + f["start"]) / 2
            end = (a["end"] + f["end"]) / 2
            source = "avg"
        else:
            start, end, source = a["start"], a["end"], "API"

        ensembled.append({
            "word": a["word"],
            "start": round(start, 3),
            "end": round(end, 3),
            "source": source,
            "probability": f.get("probability", 0),
        })

    # Handle any extra words from the longer list
    longer = api_words if len(api_words) > len(fw_words) else fw_words
    for i in range(min(len(api_words), len(fw_words)), len(longer)):
        w = longer[i]
        ensembled.append({
            "word": w["word"],
            "start": w["start"],
            "end": w["end"],
            "source": "single",
            "probability": w.get("probability", 0),
        })

    return ensembled


def run_whisper_word_level(audio_path: str, use_ensemble: bool = True) -> list[dict]:
    """Run word-level transcription. If ensemble=True, runs both API + faster-whisper."""
    import time

    if not use_ensemble:
        print("  → Using OpenAI API only")
        return run_whisper_api(audio_path)

    # Run both in sequence
    print("  → Running OpenAI Whisper API...")
    t0 = time.time()
    api_words = run_whisper_api(audio_path)
    print(f"    API: {len(api_words)} words in {time.time()-t0:.1f}s")

    print("  → Running faster-whisper (local, medium model)...")
    t1 = time.time()
    fw_words = run_faster_whisper(audio_path)
    print(f"    FW:  {len(fw_words)} words in {time.time()-t1:.1f}s")

    print("  → Ensembling timestamps...")
    result = ensemble_timestamps(api_words, fw_words)
    sources = [w["source"] for w in result]
    print(f"    Sources: FW-high={sources.count('FW-high')}, avg={sources.count('avg')}, API={sources.count('API')}")

    return result


# =============================================================================
# Step 3: Match Whisper output to Genius lyrics section
# =============================================================================

def identify_clip_section(whisper_words: list[dict], genius_lines: list[str]) -> list[str]:
    """
    Identify which section of the full song the audio clip covers.
    Uses Whisper output to find the matching region in Genius lyrics.
    Returns the official lyrics lines for the clip.
    """
    # Build whisper text (lowercased, stripped)
    whisper_text = " ".join(w["word"].lower().strip(".,!?'\"") for w in whisper_words)

    # Try sliding window over genius lines to find best match
    best_score = 0
    best_start = 0
    best_end = len(genius_lines)

    for start in range(len(genius_lines)):
        for end in range(start + 1, min(start + 20, len(genius_lines) + 1)):
            section_text = " ".join(
                genius_lines[start:end]
            ).lower().strip(".,!?'\"")

            # Count matching words
            section_words = set(section_text.split())
            whisper_words_set = set(whisper_text.split())
            overlap = len(section_words & whisper_words_set)
            # Normalize by section size to prefer tighter matches
            score = overlap / max(len(section_words), 1)

            if score > best_score:
                best_score = score
                best_start = start
                best_end = end

    matched_lines = genius_lines[best_start:best_end]
    return matched_lines


# =============================================================================
# Step 4: Align Whisper words to official lyrics
# =============================================================================

def align_whisper_to_official(whisper_words: list[dict], official_lines: list[str]) -> list[dict]:
    """Align Whisper words to official lyrics, correcting mishearings."""
    official_words = []
    for line in official_lines:
        for word in line.split():
            official_words.append(word)

    aligned = []
    w_idx = 0

    for o_word in official_words:
        o_lower = o_word.lower().strip(".,!?'\"")

        best_match = None
        best_score = 0
        search_range = min(5, len(whisper_words) - w_idx)

        for offset in range(search_range):
            wi = w_idx + offset
            if wi >= len(whisper_words):
                break
            w_lower = whisper_words[wi]["word"].lower().strip(".,!?'\"")

            if w_lower == o_lower:
                best_match = offset
                best_score = 3
                break

            if o_lower.startswith(w_lower) or w_lower.startswith(o_lower):
                if best_score < 2:
                    best_match = offset
                    best_score = 2

            common = sum(1 for c in o_lower if c in w_lower)
            similarity = common / max(len(o_lower), len(w_lower), 1)
            if similarity > 0.5 and best_score < 1:
                best_match = offset
                best_score = 1

        if best_match is not None:
            w_idx += best_match
            ww = whisper_words[w_idx]
            aligned.append({
                "word": o_word,
                "start": ww["start"],
                "end": ww["end"],
                "whisper_word": ww["word"],
            })
            w_idx += 1
        else:
            if aligned:
                prev_end = aligned[-1]["end"]
                aligned.append({
                    "word": o_word,
                    "start": prev_end,
                    "end": prev_end + 0.3,
                    "whisper_word": "INTERPOLATED",
                })

    return aligned


# =============================================================================
# Step 5: Energy onset detection
# =============================================================================

def extract_energy_envelope(audio_path: str, sr: int = 22050):
    """Extract audio energy envelope using ffmpeg + numpy."""
    cmd = [
        "ffmpeg", "-i", str(audio_path),
        "-ac", "1", "-ar", str(sr),
        "-f", "f32le", "-acodec", "pcm_f32le", "-",
    ]
    result = subprocess.run(cmd, capture_output=True)
    samples = np.frombuffer(result.stdout, dtype=np.float32)

    win_size = int(sr * 0.02)
    hop_size = int(sr * 0.005)
    n_frames = (len(samples) - win_size) // hop_size + 1

    energy = np.zeros(n_frames)
    for i in range(n_frames):
        start = i * hop_size
        frame = samples[start : start + win_size]
        energy[i] = np.sum(frame**2)

    times = np.arange(n_frames) * hop_size / sr
    return times, energy


def detect_onsets(times, energy, threshold_factor=1.5):
    """Detect energy onsets (sudden increases)."""
    diff = np.diff(energy)
    diff = np.maximum(diff, 0)

    hop_s = times[1] - times[0] if len(times) > 1 else 0.005
    local_window = int(0.2 / hop_s)

    onsets = []
    for i in range(local_window, len(diff) - local_window):
        local_region = diff[max(0, i - local_window) : i + local_window]
        local_mean = np.mean(local_region)
        local_std = np.std(local_region)
        threshold = local_mean + threshold_factor * local_std

        if diff[i] > threshold and diff[i] > np.max(diff) * 0.02:
            peak_window = int(0.03 / hop_s)
            local_peak = diff[max(0, i - peak_window) : i + peak_window + 1]
            if diff[i] >= np.max(local_peak):
                onsets.append(times[i])

    filtered = []
    for t in onsets:
        if not filtered or t - filtered[-1] > 0.05:
            filtered.append(t)
    return filtered


def snap_word_start(word_start, onsets, max_shift=0.12):
    """Snap a word start to nearest energy onset."""
    best = word_start
    best_dist = max_shift
    for onset in onsets:
        dist = abs(onset - word_start)
        if dist < best_dist:
            best_dist = dist
            best = onset
    return best


# =============================================================================
# Step 6: Post-processing
# =============================================================================

def fix_timing_artifacts(aligned):
    """Fix impossibly short durations and overlaps."""
    for i, w in enumerate(aligned):
        duration = w["end"] - w["start"]
        if duration < 0.08:
            if i + 1 < len(aligned):
                w["end"] = aligned[i + 1]["start"]
            elif i > 0:
                w["start"] = aligned[i - 1]["end"]
            if w["end"] - w["start"] < 0.08:
                w["end"] = w["start"] + 0.15

    for i in range(len(aligned) - 1):
        if aligned[i]["end"] > aligned[i + 1]["start"]:
            mid = (aligned[i]["end"] + aligned[i + 1]["start"]) / 2
            aligned[i]["end"] = mid
            aligned[i + 1]["start"] = mid

    return aligned


def build_beatmap_lyrics(aligned):
    """Convert aligned words to beatmap lyrics format."""
    lyrics = []
    for idx, a in enumerate(aligned):
        lyrics.append({
            "index": idx + 1,
            "start_s": round(a["start"], 3),
            "end_s": round(a["end"], 3),
            "text": a["word"],
        })
    return lyrics


def save_srt(lyrics, official_lines, srt_path):
    """Generate SRT grouped by original lines."""
    srt_parts = []
    srt_idx = 1
    word_i = 0

    for line in official_lines:
        line_words = line.split()
        n = len(line_words)
        if word_i + n > len(lyrics):
            break
        start_s = lyrics[word_i]["start_s"]
        end_s = lyrics[word_i + n - 1]["end_s"]

        def fmt(s):
            h = int(s // 3600)
            m = int((s % 3600) // 60)
            sec = int(s % 60)
            ms = int((s % 1) * 1000)
            return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"

        srt_parts.append(f"{srt_idx}")
        srt_parts.append(f"{fmt(start_s)} --> {fmt(end_s)}")
        srt_parts.append(line)
        srt_parts.append("")
        srt_idx += 1
        word_i += n

    with open(srt_path, "w") as f:
        f.write("\n".join(srt_parts))


# =============================================================================
# Main
# =============================================================================

def main():
    parser = argparse.ArgumentParser(description="Word-level lyrics alignment")
    parser.add_argument("audio_path", help="Path to audio file (WAV/MP3)")
    parser.add_argument("song_name", help="Song name as it appears in media-analyses")
    parser.add_argument("--genius-url", help="Genius.com lyrics URL (auto-searched if omitted)")
    parser.add_argument("--artist", default="", help="Artist name for Genius search")
    parser.add_argument("--lines", nargs="+", help="Override: specify official lyrics lines directly")
    parser.add_argument("--no-ensemble", action="store_true", help="Skip faster-whisper, use OpenAI API only (faster but less accurate)")
    args = parser.parse_args()

    print("=" * 60)
    print("Word-Level Lyrics Alignment Pipeline")
    print("=" * 60)

    # Step 1: Get official lyrics from Genius
    if args.lines:
        official_lines_full = args.lines
        print(f"\n[1/6] Using provided lyrics ({len(official_lines_full)} lines)")
    else:
        genius_url = args.genius_url
        if not genius_url:
            print(f"\n[1/6] Searching Genius for '{args.song_name}' {args.artist}...")
            genius_url = search_genius_url(args.song_name, args.artist)
            if genius_url:
                print(f"  → Found: {genius_url}")
            else:
                print("  ✗ Could not find song on Genius. Use --genius-url or --lines.")
                sys.exit(1)
        else:
            print(f"\n[1/6] Fetching lyrics from {genius_url}")

        raw_lyrics = fetch_genius_lyrics(genius_url)
        if not raw_lyrics:
            print("  ✗ Could not fetch lyrics from Genius.")
            sys.exit(1)
        official_lines_full = parse_genius_lines(raw_lyrics)
        print(f"  → {len(official_lines_full)} lines from Genius")

    # Step 2: Whisper word-level transcription
    use_ensemble = not args.no_ensemble
    mode = "ensemble (API + faster-whisper)" if use_ensemble else "API only"
    print(f"\n[2/6] Running Whisper word-level on {args.audio_path} [{mode}]...")
    whisper_words = run_whisper_word_level(args.audio_path, use_ensemble=use_ensemble)
    print(f"  → {len(whisper_words)} words from Whisper")
    print(f"  → Text: {' '.join(w['word'] for w in whisper_words)}")

    # Step 3: Identify which section of the song this clip covers
    if args.lines:
        clip_lines = args.lines
    else:
        print(f"\n[3/6] Identifying clip section in full lyrics...")
        clip_lines = identify_clip_section(whisper_words, official_lines_full)
        print(f"  → Matched {len(clip_lines)} lines:")
        for line in clip_lines:
            print(f"    \"{line}\"")

    # Step 4: Align Whisper to official lyrics
    print(f"\n[4/6] Aligning Whisper words to official lyrics...")
    aligned = align_whisper_to_official(whisper_words, clip_lines)
    print(f"  → {len(aligned)} words aligned")
    for a in aligned:
        match = "✓" if a["whisper_word"] != "INTERPOLATED" else "~"
        changed = ""
        if a["whisper_word"] != "INTERPOLATED":
            w_clean = a["whisper_word"].lower().strip(".,!?'\"")
            o_clean = a["word"].lower().strip(".,!?'\"")
            if w_clean != o_clean:
                changed = f" ← whisper: \"{a['whisper_word']}\""
        print(f"  {match} {a['start']:6.2f}-{a['end']:6.2f}  {a['word']}{changed}")

    # Step 5: Fix artifacts + energy onset refinement
    print(f"\n[5/6] Fixing timing artifacts + energy onset detection...")
    aligned = fix_timing_artifacts(aligned)

    times, energy = extract_energy_envelope(args.audio_path)
    onsets = detect_onsets(times, energy)
    print(f"  → {len(onsets)} energy onsets detected")

    snap_count = 0
    for a in aligned:
        original = a["start"]
        snapped = snap_word_start(a["start"], onsets, max_shift=0.12)
        if abs(snapped - original) > 0.01:
            a["start"] = round(snapped, 3)
            snap_count += 1
    aligned = fix_timing_artifacts(aligned)
    print(f"  → {snap_count} word starts snapped to energy onsets")

    # Step 6: Save to beatmap + SRT
    print(f"\n[6/6] Saving to beatmap...")
    lyrics = build_beatmap_lyrics(aligned)

    beatmap_path = ANALYSES_DIR / f"{args.song_name}-beatmap.json"
    if beatmap_path.exists():
        with open(beatmap_path) as f:
            beatmap = json.load(f)
        beatmap["lyrics"] = lyrics
        beatmap["saved_at"] = datetime.now(timezone.utc).isoformat()
        with open(beatmap_path, "w") as f:
            json.dump(beatmap, f, indent=2)
        print(f"  → Updated beatmap: {beatmap_path}")
    else:
        print(f"  ✗ Beatmap not found at {beatmap_path}")
        print(f"  → Saving lyrics to /tmp/word_align_result.json instead")
        with open("/tmp/word_align_result.json", "w") as f:
            json.dump(lyrics, f, indent=2)

    srt_path = ANALYSES_DIR / f"{args.song_name}.srt"
    save_srt(lyrics, clip_lines, srt_path)
    print(f"  → Regenerated SRT: {srt_path}")

    # Print final alignment
    print("\n" + "=" * 60)
    print("FINAL WORD-LEVEL ALIGNMENT")
    print("=" * 60)
    line_idx = 0
    word_in_line = 0
    for lyric in lyrics:
        line_words = clip_lines[line_idx].split()
        if word_in_line == 0:
            print(f"\n  [{clip_lines[line_idx]}]")
        print(f"    {lyric['index']:3d}. {lyric['start_s']:7.3f} - {lyric['end_s']:7.3f}  \"{lyric['text']}\"")
        word_in_line += 1
        if word_in_line >= len(line_words):
            word_in_line = 0
            line_idx = min(line_idx + 1, len(clip_lines) - 1)

    print(f"\n✓ Done! Reload '{args.song_name}' in Beat Map Studio to see per-word lyrics.")


if __name__ == "__main__":
    main()
