#!/usr/bin/env python3
"""Assemble the Loom Crew walkthrough video.

Inputs:
  /tmp/opencode/video/frames.tsv     screencast frames (elapsed_s, path)
  /tmp/opencode/video/audio/beat*.mp3  narration (edge-tts)
  /tmp/opencode/video/pytest_beat.png  closing still
  live API (to find the run's dataset_ready timestamp)

Output: /tmp/opencode/video/loomcrew-walkthrough.mp4

Timeline: intro (real-time landing) -> run (3x speed, labelled) ->
results (real-time) -> pytest still. Narration beats placed per segment.
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.request

VIDEO_DIR = "/tmp/opencode/video"
DEMO_URL = "https://rajgadhwal99--loomcrew-web.us-east.modal.run"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def run_id_and_done_t():
    """Latest run + the trace t of its dataset_ready event (seconds after run start)."""
    with urllib.request.urlopen(f"{DEMO_URL}/runs", timeout=30) as r:
        runs = json.loads(r.read().decode())["runs"]
    if not runs:
        return None, None
    rid = runs[0]["id"]
    with urllib.request.urlopen(f"{DEMO_URL}/runs/{rid}", timeout=30) as r:
        d = json.loads(r.read().decode())
    t_done = None
    for e in d.get("trace", []):
        if e.get("action") == "dataset_ready":
            t_done = e.get("t")
    return rid, t_done


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video-dir", default=VIDEO_DIR)
    ap.add_argument("--speed", type=float, default=3.0)
    ap.add_argument("--intro-end", type=float, default=13.0, help="recording time the Run click lands")
    ap.add_argument("--click-offset", type=float, default=2.0, help="recording-seconds between click and run start")
    ap.add_argument("--pytest-hold", type=float, default=24.0)
    ap.add_argument("--beat3-frac", type=float, default=0.52, help="where in the middle segment the repair happens")
    args = ap.parse_args()
    video_dir = args.video_dir

    tsv = f"{video_dir}/frames.tsv"
    frames = []
    with open(tsv) as f:
        for line in f:
            t, p = line.rstrip("\n").split("\t")
            frames.append((float(t), p))
    if not frames:
        sys.exit("no frames recorded")
    t_end = frames[-1][0]
    print(f"frames: {len(frames)}, recording span {t_end:.1f}s")

    rid, t_done_run = run_id_and_done_t()
    print(f"latest run: {rid}, dataset_ready at t={t_done_run}")
    if t_done_run is None:
        t_done_rec = t_end
    else:
        t_done_rec = min(args.intro_end + args.click_offset + t_done_run, t_end - 1)
    print(f"run completion at recording t≈{t_done_rec:.1f}s")

    # --- concat list: per-frame display durations, middle segment sped up ---
    outro_cut = min(t_end, t_done_rec + 60)  # stop 60 s after the run completes
    concat = f"{video_dir}/concat.txt"
    with open(concat, "w") as f:
        for i, (t, p) in enumerate(frames):
            if t >= outro_cut:
                break
            nxt = frames[i + 1][0] if i + 1 < len(frames) else t + 2.0
            dur = max(0.04, min(nxt, outro_cut) - t)
            if args.intro_end < t < t_done_rec:
                dur /= args.speed  # speed up the waiting/middle
            f.write(f"file '{p}'\nduration {dur:.3f}\n")

    intro_dur = args.intro_end
    mid_dur = (t_done_rec - args.intro_end) / args.speed
    out_dur_dur = max(0.0, outro_cut - t_done_rec)  # outro real-time
    pytest_start = intro_dur + mid_dur + out_dur_dur
    total = pytest_start + args.pytest_hold
    mid_label_start, mid_label_end = intro_dur, intro_dur + mid_dur
    print(f"segments: intro {intro_dur:.1f}s | mid {mid_dur:.1f}s ({args.speed}x) | "
          f"outro {out_dur_dur:.1f}s | pytest {args.pytest_hold:.1f}s | total {total:.1f}s")

    # --- video: concat -> scale/speed-label -> silent mp4 ---
    vid = f"{video_dir}/video_silent.mp4"
    label_file = f"{video_dir}/speed_label.txt"
    with open(label_file, "w") as f:
        f.write(f"demo record sped up {args.speed:g}× (real run)")
    vf = (
        "scale=1600:912:force_original_aspect_ratio=decrease,pad=1600:912:(ow-iw)/2:(oh-ih)/2:color=0x0b0e14,"
        f"drawtext=textfile='{label_file}':"
        "fontsize=22:fontcolor=white@0.85:box=1:boxcolor=black@0.55:boxborderw=8:"
        f"x=w-tw-24:y=16:enable='between(t,{mid_label_start:.2f},{mid_label_end:.2f})',"
        "format=yuv420p"
    )
    vid_frames = f"{video_dir}/video_frames.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat,
         "-vf", vf, "-r", "12", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
         vid_frames],
        check=True, capture_output=True,
    )

    # closing pytest still, rendered separately with identical encode params,
    # then joined by stream-copy concat (image-in-concat durations are unreliable)
    vid_still = f"{video_dir}/video_still.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loop", "1", "-t", f"{args.pytest_hold:.3f}",
         "-i", f"{video_dir}/pytest_beat.png",
         "-vf", vf, "-r", "12", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
         vid_still],
        check=True, capture_output=True,
    )
    join_list = f"{video_dir}/join.txt"
    with open(join_list, "w") as f:
        f.write(f"file '{vid_frames}'\nfile '{vid_still}'\n")
    vid = f"{video_dir}/video_silent.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", join_list,
         "-c", "copy", vid],
        check=True, capture_output=True,
    )

    # --- audio: place beats, mix ---
    beats = [
        ("beat1", 0.5),
        ("beat2", intro_dur + 0.5),
        ("beat3", intro_dur + mid_dur * args.beat3_frac),
        ("beat4", intro_dur + mid_dur + 0.5),
        ("beat5", pytest_start + 0.5),
    ]
    inputs = ["-i", vid]
    for name, _ in beats:
        inputs += ["-i", f"{video_dir}/audio/{name}.mp3"]
    filt = []
    for i, (_, ms) in enumerate(beats):
        delay_ms = int(ms * 1000)
        filt.append(f"[{i + 1}:a]adelay={delay_ms}|{delay_ms}[a{i}]")
    mix = "".join(f"[a{i}]" for i in range(len(beats)))
    filt.append(f"{mix}amix=inputs={len(beats)}:normalize=0:duration=longest[aout]")
    aud = f"{video_dir}/audio_final.m4a"
    subprocess.run(
        ["ffmpeg", "-y", *inputs, "-filter_complex", ";".join(filt),
         "-map", "[aout]", "-c:a", "aac", "-b:a", "160k", aud],
        check=True, capture_output=True,
    )

    # --- mux ---
    out = f"{video_dir}/loomcrew-walkthrough.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-i", vid, "-i", aud, "-c:v", "copy", "-c:a", "copy",
         "-movflags", "+faststart", out],
        check=True, capture_output=True,
    )
    probe = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", out],
        capture_output=True, text=True, check=True,
    )
    dur = float(json.loads(probe.stdout)["format"]["duration"])
    size = os.path.getsize(out) / 1e6
    print(f"OK: {out} — {dur:.1f}s, {size:.1f} MB")


if __name__ == "__main__":
    main()