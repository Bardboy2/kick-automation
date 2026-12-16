#!/usr/bin/env python3
"""
cut_clips.py — FFmpeg Clip Cutter + Watermark
Takes peak timestamps from detect_peaks.py and cuts short clips from the source VOD.
Burns the Kick + Twitch logos and handle into every clip.

Usage:
    python cut_clips.py <peaks_json_path_or_stdin> [--output-dir /data/clips]

    # Or pipe directly from detect_peaks.py:
    python detect_peaks.py source.mp4 | python cut_clips.py -

Outputs JSON with paths to the cut clips.
"""

import sys
import json
import argparse
import logging
import subprocess
import os
import shutil
import tempfile
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [cut] %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger(__name__)

OUTPUT_DIR = Path(__file__).parent.parent / "data" / "clips"
FFMPEG     = "ffmpeg"

BASE_DIR    = Path(__file__).parent.parent

try:
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / "config" / ".env", override=False)
except ImportError:
    pass

KICK_USERNAME = os.environ.get("KICK_CHANNEL_SLUG", "owtyofficial")

# Touch the source as little as possible. The watermark overlay forces a video
# re-encode (you can't draw pixels without re-compressing), but audio is copied
# through untouched and the frame rate is left exactly as the source recorded
# it. Pinning -r here would duplicate frames on low-fps VODs and make judder
# worse, not better.
#   -vsync passthrough  keep the source's own frame timing
#   -pix_fmt yuv420p    yuv444/422 sources are undecodable on most mobile chips
#   -g / -keyint_min    2s keyframes so seeking lands where you tap
VIDEO_SAFE = [
    "-vsync", "passthrough",
    "-pix_fmt", "yuv420p",
    "-g", "60", "-keyint_min", "30",
]
# Audio is never re-encoded — bit-identical to the source.
AUDIO_COPY = ["-c:a", "copy"]
MUX_SAFE   = ["-movflags", "+faststart", "-avoid_negative_ts", "make_zero"]

# The same handle is used on both platforms, so clips carry both logos
# side by side followed by one username.
LOGO_PATHS      = [
    BASE_DIR / "config" / "kick_logo.png",
    BASE_DIR / "config" / "twitch_logo.png",
]
WATERMARK_COLOR = (255, 255, 255, 255)   # neutral between the two brands


# ─── Watermark builder ────────────────────────────────────────────────────────

def _get_font(size: int):
    # Linux paths matter as much as macOS ones — the VPS has no Arial, and
    # falling through to load_default() silently yields a tiny bitmap font.
    for path in [
        "/Library/Fonts/Arial Bold.ttf",
        "/Library/Fonts/Arial Black.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    log.warning("No TrueType font found — watermark text will render tiny.")
    return ImageFont.load_default()


def build_watermark(video_width: int, video_height: int, out_path: str,
                    username: str = None) -> None:
    """
    Build a watermark PNG: Kick and Twitch logos side by side, followed by the
    handle (the same on both platforms). Saved as a transparent RGBA PNG.
    """
    user = username or KICK_USERNAME

    logo_size = 60    # logo icon size in pixels
    font_size = 32
    padding   = 24
    logo_gap  = 12    # gap between the two logos
    text_gap  = 16    # gap between the logos and the handle

    font = _get_font(font_size)

    # Measure text
    tmp_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    bbox     = tmp_draw.textbbox((0, 0), user, font=font)
    tw       = bbox[2] - bbox[0]
    th       = bbox[3] - bbox[1]

    logos = []
    for path in LOGO_PATHS:
        if not path.exists():
            log.warning("Logo missing: %s", path)
            continue
        try:
            logos.append(Image.open(path).convert("RGBA")
                              .resize((logo_size, logo_size), Image.LANCZOS))
        except Exception as e:
            log.warning("Could not load logo %s: %s", path.name, e)

    logos_w = (len(logos) * logo_size + max(0, len(logos) - 1) * logo_gap) if logos else 0

    wm_w = padding * 2 + logos_w + (text_gap if logos else 0) + tw
    wm_h = max(logo_size, th) + padding * 2
    wm   = Image.new("RGBA", (wm_w, wm_h), (0, 0, 0, 0))

    x = padding
    for logo in logos:
        wm.paste(logo, (x, (wm_h - logo_size) // 2), logo)
        x += logo_size + logo_gap
    if logos:
        x += text_gap - logo_gap   # last logo added a logo_gap we don't want

    draw = ImageDraw.Draw(wm)
    ty   = (wm_h - th) // 2 - bbox[1]

    # Outline so the handle stays readable on bright footage
    for dx in range(-2, 3):
        for dy in range(-2, 3):
            if dx or dy:
                draw.text((x + dx, ty + dy), user, font=font, fill=(0, 0, 0, 200))
    draw.text((x, ty), user, font=font, fill=WATERMARK_COLOR)

    wm.save(out_path, "PNG")


def _has_audio(video_path: str) -> bool:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_type", "-of", "csv=p=0", video_path],
        capture_output=True, text=True,
    )
    return "audio" in r.stdout


def get_video_size(video_path: str) -> tuple[int, int]:
    """Return (width, height) of the video."""
    from pathlib import Path as P
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json",
           "-show_streams", video_path]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return 1080, 1920   # fallback to expected vertical size
    data = json.loads(r.stdout)
    vs = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    if not vs:
        return 1080, 1920
    return int(vs["width"]), int(vs["height"])


# ─── FFmpeg clip cutting ───────────────────────────────────────────────────────

def cut_clip(
    video_path: str,
    start: float,
    end: float,
    output_path: Path,
    vertical: bool = True,
    watermark: bool = True,
    username: str = None,
) -> bool:
    """
    Cut a clip from video_path between start and end seconds.
    Crops to 9:16 (1080x1920) if vertical=True, and burns the Kick+Twitch
    watermark into bottom-centre (unless watermark=False).

    Cut, crop and overlay happen in a single FFmpeg pass. Doing it in two
    passes meant encoding every clip twice — on a 3-minute clip that was five
    minutes of pure duplicate work.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    duration = end - start

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # Output dimensions are known up front, so the watermark can be sized
        # before the cut rather than after it.
        if vertical:
            out_w, out_h = 1080, 1920
        else:
            out_w, out_h = get_video_size(video_path)

        crop_vf = ("crop=ih*9/16:ih:(iw-ih*9/16)/2:0,"
                   "scale=1080:1920:flags=lanczos,"
                   "setsar=1") if vertical else None

        has_audio = _has_audio(video_path)

        # -ss and -t both before -i so they bind to the video input; placing
        # -t after a second -i makes it an input option for that input instead,
        # which silently encodes to the end of the source.
        cmd = [FFMPEG, "-y", "-ss", str(start), "-t", str(duration), "-i", video_path]

        if watermark:
            wm_path = str(tmp_path / "watermark.png")
            build_watermark(out_w, out_h, wm_path, username=username)
            wm_w, wm_h = Image.open(wm_path).size
            x_pos = (out_w - wm_w) // 2
            y_pos = out_h - wm_h - 20

            base = f"[0:v]{crop_vf}[base];" if crop_vf else ""
            src  = "[base]" if crop_vf else "[0:v]"
            cmd += [
                "-i", wm_path,
                "-filter_complex", f"{base}{src}[1:v]overlay={x_pos}:{y_pos}[v]",
                "-map", "[v]",
            ]
            if has_audio:
                cmd += ["-map", "0:a"]
        else:
            if crop_vf:
                cmd += ["-vf", crop_vf]

        cmd += ["-c:v", "libx264", "-crf", "23", "-preset", "fast", *VIDEO_SAFE]
        if has_audio:
            cmd += [*AUDIO_COPY]
        cmd += [*MUX_SAFE, str(output_path)]

        log.info("Cutting %.1fs → %.1fs (%.1fs)%s",
                 start, end, duration, " + watermark" if watermark else "")
        r = subprocess.run(cmd, capture_output=True, text=True)

        if r.returncode != 0 or not output_path.exists() or output_path.stat().st_size < 1000:
            log.error("FFmpeg failed:\n%s", (r.stderr or "")[-2000:])
            if not watermark:
                return False
            # Fall back to a plain cut so a watermark problem doesn't cost
            # the clip entirely.
            log.warning("Retrying without the watermark overlay.")
            return cut_clip(video_path, start, end, output_path,
                            vertical=vertical, watermark=False, username=username)

    size_mb = output_path.stat().st_size / 1e6
    log.info("Clip ready: %s (%.1f MB)", output_path.name, size_mb)
    return True


# ─── Main ─────────────────────────────────────────────────────────────────────

def cut_all(peaks_data: dict, output_dir: Path, vertical: bool = True,
            watermark: bool = True, username: str = None) -> dict:
    clips_in  = peaks_data.get("clips", [])
    clips_out = []

    for clip in clips_in:
        video_path = clip["video_path"]
        idx        = clip["clip_index"]
        start      = clip["start"]
        end        = clip["end"]
        score      = clip["score"]

        p = Path(video_path)
        source_id = p.parent.name if p.stem == "source" else p.stem
        out_name  = f"{source_id}_clip{idx:02d}.mp4"
        out_path  = output_dir / source_id / out_name

        success = cut_clip(video_path, start, end, out_path, vertical=vertical,
                           watermark=watermark, username=username)

        if success:
            clips_out.append({
                "clip_index":  idx,
                "clip_path":   str(out_path),
                "start":       start,
                "end":         end,
                "duration":    clip["duration"],
                "peak_time":   clip["peak_time"],
                "score":       score,
                "video_path":  video_path,
            })
        else:
            log.warning("Skipping clip %d due to FFmpeg error.", idx)

    return {"clips": clips_out, "total": len(clips_out)}


def main():
    parser = argparse.ArgumentParser(description="Cut clips from a VOD using peak timestamps.")
    parser.add_argument("peaks_json",  help="Path to peaks JSON file, or '-' to read from stdin")
    parser.add_argument("--output-dir", default=str(OUTPUT_DIR))
    parser.add_argument("--landscape",     action="store_true")
    parser.add_argument("--no-watermark",  action="store_true", help="Skip watermark overlay")
    parser.add_argument("--username", default=None,
                        help="Channel handle for the watermark (defaults to KICK_CHANNEL_SLUG)")
    args = parser.parse_args()

    if args.peaks_json == "-":
        peaks_data = json.load(sys.stdin)
    else:
        peaks_data = json.loads(Path(args.peaks_json).read_text())

    out_dir  = Path(args.output_dir)
    vertical  = not args.landscape
    watermark = not args.no_watermark
    result    = cut_all(peaks_data, out_dir, vertical=vertical, watermark=watermark,
                        username=args.username)

    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
