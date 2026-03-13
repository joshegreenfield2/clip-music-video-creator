#!/usr/bin/env python3
"""Extract thumbnails from sliced clips — 1 frame per second, max 5 per clip.

Usage:
    python extract_thumbnails.py <clips_dir>

Reads clips.json from the parent of clips_dir, extracts thumbnails into
a sibling thumbnails/ directory. Produces:
  - thumbnails/clip_000_0.jpg, clip_000_1.jpg, ...
  - thumbnails/manifest.json (clip index → list of thumbnail paths + timestamps)
"""

import subprocess
import json
import sys
import os
from pathlib import Path

MAX_FRAMES_PER_CLIP = 5


def extract_thumbnails(clips_dir: str):
    clips_path = Path(clips_dir)
    public_dir = clips_path.parent
    thumbs_dir = public_dir / "thumbnails"
    thumbs_dir.mkdir(exist_ok=True)

    # Load clip metadata
    clips_json = public_dir / "clips.json"
    if not clips_json.exists():
        print(f"ERROR: {clips_json} not found")
        sys.exit(1)

    with open(clips_json) as f:
        clips = json.load(f)

    manifest = {}
    total_thumbs = 0

    for clip in clips:
        idx = clip["index"]
        duration = clip["duration"]
        clip_file = clips_path / f"clip_{idx:03d}.mp4"

        if not clip_file.exists():
            print(f"  SKIP clip_{idx:03d} (file missing)")
            continue

        # 1 frame per second, minimum 1, max MAX_FRAMES_PER_CLIP
        num_frames = max(1, min(int(duration), MAX_FRAMES_PER_CLIP))

        # Calculate timestamps to extract (evenly spaced)
        if num_frames == 1:
            timestamps = [min(duration / 2, 0.5)]
        else:
            timestamps = [i * duration / num_frames for i in range(num_frames)]

        thumb_entries = []
        for fi, ts in enumerate(timestamps):
            thumb_file = thumbs_dir / f"clip_{idx:03d}_{fi}.jpg"
            cmd = [
                "ffmpeg", "-ss", str(ts), "-i", str(clip_file),
                "-frames:v", "1", "-q:v", "5",
                "-y", str(thumb_file)
            ]
            subprocess.run(cmd, capture_output=True)

            if thumb_file.exists():
                thumb_entries.append({
                    "file": f"clip_{idx:03d}_{fi}.jpg",
                    "timestamp": round(ts, 2),
                    "source_time": round(clip["start"] + ts, 2)
                })
                total_thumbs += 1

        manifest[str(idx)] = {
            "clip_file": f"clip_{idx:03d}.mp4",
            "duration": duration,
            "source_range": f"{clip['start']:.1f}-{clip['end']:.1f}s",
            "thumbnails": thumb_entries
        }

    # Save manifest
    manifest_path = thumbs_dir / "manifest.json"
    with open(manifest_path, "w") as f:
        json.dump(manifest, f, indent=2)

    print(f"Extracted {total_thumbs} thumbnails from {len(clips)} clips")
    print(f"Manifest: {manifest_path}")
    print(f"Thumbnails: {thumbs_dir}/")

    # Print summary
    for idx_str, data in manifest.items():
        n = len(data["thumbnails"])
        print(f"  clip_{int(idx_str):03d}: {n} thumb{'s' if n > 1 else ''} ({data['duration']:.1f}s, {data['source_range']})")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <clips_dir>")
        sys.exit(1)
    extract_thumbnails(sys.argv[1])
