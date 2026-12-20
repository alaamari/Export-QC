#!/usr/bin/env python3
"""Local-only video export QC server. Uses Python's standard library and system FFmpeg."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent
HOST, PORT = "127.0.0.1", 8765
FRAME_W, FRAME_H = 96, 54
PATCH_W, PATCH_H = FRAME_W // 2, 32
VISUAL_BYTES = FRAME_W * FRAME_H * 3
FRAME_BYTES = FRAME_W * (FRAME_H + PATCH_H) * 3
jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()


def rate(value: str | None) -> float | None:
    try:
        result = float(Fraction(value or "0/0"))
        return result if math.isfinite(result) and result > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def set_job(job_id: str, **values) -> None:
    with jobs_lock:
        jobs[job_id].update(values)


def event(kind: str, start: float, end: float | None, priority: str, title: str, detail: str) -> dict:
    return {"kind": kind, "start": round(max(0, start), 3), "end": round(max(0, end if end is not None else start), 3),
            "priority": priority, "title": title, "detail": detail}


def group_runs(rows: list[dict], predicate) -> list[tuple[int, int]]:
    runs, first = [], None
    for index, row in enumerate(rows):
        if predicate(row):
            if first is None:
                first = index
        elif first is not None:
            runs.append((first, index - 1)); first = None
    if first is not None:
        runs.append((first, len(rows) - 1))
    return runs


def luma_metrics(rgb: bytes) -> tuple[float, float, float, float]:
    total = dark = white = green = 0
    for pos in range(0, len(rgb), 3):
        r, g, b = rgb[pos], rgb[pos + 1], rgb[pos + 2]
        y = (54 * r + 183 * g + 19 * b) >> 8
        total += y
        dark += y < 12
        white += y > 245
        green += g > 190 and g > r * 1.7 and g > b * 1.45
    count = len(rgb) // 3
    return total / count, dark / count, white / count, green / count


def mean_difference(a: bytes, b: bytes) -> tuple[float, float, float]:
    total = changed = color_total = 0
    for pos in range(0, len(a), 3):
        color_total += abs(a[pos] - b[pos]) + abs(a[pos + 1] - b[pos + 1]) + abs(a[pos + 2] - b[pos + 2])
        ya = (54 * a[pos] + 183 * a[pos + 1] + 19 * a[pos + 2]) >> 8
        yb = (54 * b[pos] + 183 * b[pos + 1] + 19 * b[pos + 2]) >> 8
        delta = abs(ya - yb)
        total += delta
        changed += delta > 18
    count = len(a) // 3
    return total / count, changed / count, color_total / (count * 3)


def shares_shot_background(before: bytes, after: bytes) -> bool:
    """Look for matching structure in several areas of both frames."""
    textured = matched = 0
    matched_quadrants = set()
    for top in range(0, FRAME_H, 9):
        for left in range(0, FRAME_W, 12):
            difference = 0
            before_levels, after_levels = [], []
            for y in range(top + 1, top + 9, 3):
                for x in range(left + 1, left + 12, 3):
                    i = (y * FRAME_W + x) * 3
                    a, b = before[i:i + 3], after[i:i + 3]
                    before_levels.append(sum(a))
                    after_levels.append(sum(b))
                    difference += sum(abs(v - w) for v, w in zip(a, b))
            before_contrast = max(before_levels) - min(before_levels)
            after_contrast = max(after_levels) - min(after_levels)
            if max(before_contrast, after_contrast) < 45:
                continue
            textured += 1
            if min(before_contrast, after_contrast) >= 45 and difference <= 3 * len(before_levels) * 6:
                matched += 1
                matched_quadrants.add((left >= FRAME_W // 2, top >= FRAME_H // 2))
    broadly_similar = matched >= 4 and matched * 3 >= textured and len(matched_quadrants) >= 2
    # A genuine freeze can resume with a jump. A wider spread of matching tiles
    # can still establish continuity when a larger part of the picture has moved.
    scattered_background = matched >= 7 and matched * 6 >= textured and len(matched_quadrants) >= 3
    return broadly_similar or scattered_background


def motion_resumes_in_same_shot(rows: list[dict], first: int, last: int, fps: float) -> bool:
    # A cut can register as strong motion. Check both boundaries and require several
    # moving frame pairs from the surrounding shot, beyond the transitions themselves.
    if not (rows[first - 1]["same_shot"] and rows[last + 1]["same_shot"]):
        return False
    window = max(4, min(24, round(fps / 4)))
    before = rows[max(1, first - 1 - window):first - 1]
    after = rows[last + 2:last + 2 + window]
    needed = (window + 1) // 2
    return all(sum(row["same_shot"] and row["changed"] >= .005 for row in side) >= needed for side in (before, after))


def noise_residuals(patches: bytes) -> tuple[int | None, ...]:
    """Measure fine luminance detail in smooth areas of two unscaled patches."""
    luma = [
        (54 * patches[i] + 183 * patches[i + 1] + 19 * patches[i + 2]) >> 8
        for i in range(0, len(patches), 3)
    ]
    residuals = []
    for y in range(1, PATCH_H - 1):
        for patch_start in (0, PATCH_W):
            for x in range(patch_start + 1, patch_start + PATCH_W - 1):
                i = y * FRAME_W + x
                center = luma[i]
                left, right, above, below = luma[i - 1], luma[i + 1], luma[i - FRAME_W], luma[i + FRAME_W]
                if max(center, left, right, above, below) - min(center, left, right, above, below) > 10:
                    residuals.append(None)
                else:
                    residuals.append(4 * center - left - right - above - below)
    return tuple(residuals)


def noise_pattern_matches(before: tuple[int | None, ...], after: tuple[int | None, ...]) -> bool:
    """Check whether enough fine detail persists at the same pixel locations."""
    active = before_energy = after_energy = difference = 0
    for a, b in zip(before, after):
        if a is None or b is None or max(abs(a), abs(b)) < 4:
            continue
        active += 1
        before_energy += abs(a)
        after_energy += abs(b)
        difference += abs(a - b)
    return (
        active >= 48
        and min(before_energy, after_energy) >= 2 * active
        and 4 * difference <= before_energy + after_energy
    )


def scan_filters() -> str:
    # Amplify any nonzero RGB component before the 8-bit blackframe filter.
    # Keep this branch at source resolution and convert to full-range RGB at 16-bit precision.
    mask = ":".join(f"{channel}='if(gt(val,0),maxval,0)'" for channel in "rgb")
    pad = f"pad=w='max(iw,{PATCH_W})':h='max(ih,{PATCH_H})'"
    return (
        "[0:v:0]idet,showinfo=checksum=0,split=4[black][visual][left][right];"
        f"[black]format=gbrp16le,lutrgb={mask},scale=out_range=tv,format=yuv444p,"
        "blackframe=amount=100:threshold=17,nullsink;"
        f"[visual]scale={FRAME_W}:{FRAME_H}:flags=area,format=rgb24[small];"
        f"[left]{pad},crop={PATCH_W}:{PATCH_H}:(iw-ow)/4:(ih-oh)/3,format=rgb24[p1];"
        f"[right]{pad},crop={PATCH_W}:{PATCH_H}:3*(iw-ow)/4:2*(ih-oh)/3,format=rgb24[p2];"
        "[p1][p2]hstack[patches];[small][patches]vstack[frames]"
    )


def read_exact(pipe, size: int) -> bytes:
    chunks, remaining = [], size
    while remaining:
        chunk = pipe.read(remaining)
        if not chunk:
            break
        chunks.append(chunk); remaining -= len(chunk)
    return b"".join(chunks)


def scan_file(path: str, job_id: str) -> dict:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("FFmpeg and FFprobe were not found. Install them from the official FFmpeg project, then restart this app.")

    set_job(job_id, stage="Reading file information", progress=3)
    probe_cmd = [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=codec_name,width,height,avg_frame_rate,r_frame_rate,nb_frames,pix_fmt,field_order:format=duration,size",
                 "-of", "json", path]
    probe = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=120)
    if probe.returncode:
        raise RuntimeError((probe.stderr.strip() or "FFprobe could not read this file")[-900:])
    probed = json.loads(probe.stdout)
    streams = probed.get("streams") or []
    if not streams:
        raise RuntimeError("No video stream was found in this file.")
    stream = streams[0]
    format_info = probed.get("format") or {}
    duration = float(format_info.get("duration") or 0)
    fps = rate(stream.get("avg_frame_rate")) or rate(stream.get("r_frame_rate")) or 24.0
    expected_frames = int(duration * fps) if duration else 0

    set_job(job_id, stage="Decoding and checking every frame", progress=8)
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-v", "info", "-i", path, "-filter_complex", scan_filters(),
           "-map", "[frames]", "-fps_mode", "passthrough", "-an", "-sn", "-dn",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=FRAME_BYTES * 4)
    frame_times: dict[int, float] = {}
    stderr_notes: list[str] = []
    black_frames: set[int] = set()
    pts_re = re.compile(r"n:\s*(\d+)\s+pts:\s*-?\d+\s+pts_time:([-\d.eE+]+)")
    black_re = re.compile(r"\bframe:(\d+)\s+pblack:100\b")

    def drain_stderr():
        assert proc.stderr
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            match = pts_re.search(line)
            if match:
                try: frame_times[int(match.group(1))] = float(match.group(2))
                except ValueError: pass
            elif "Parsed_blackframe" in line:
                match = black_re.search(line)
                if match:
                    black_frames.add(int(match.group(1)))
            elif re.search(r"(error|corrupt|invalid data|damaged|conceal|decode_slice_header|Single frame detection|Repeated Fields:)", line, re.I):
                if len(stderr_notes) < 200: stderr_notes.append(line[-500:])

    log_thread = threading.Thread(target=drain_stderr, daemon=True)
    log_thread.start()
    rows: list[dict] = []
    previous = None
    previous_patches = None
    previous_noise = None
    started = time.time()
    assert proc.stdout
    while True:
        raw = read_exact(proc.stdout, FRAME_BYTES)
        if len(raw) != FRAME_BYTES:
            break
        index = len(rows)
        visual, patches = raw[:VISUAL_BYTES], raw[VISUAL_BYTES:]
        mean_y, dark, white, green = luma_metrics(visual)
        diff, changed, color_diff = mean_difference(previous, visual) if previous is not None else (999.0, 1.0, 999.0)
        same_shot = previous is not None and (diff >= .75 or changed >= .005) and shares_shot_background(previous, visual)
        noise_match = False
        current_noise = None
        if previous_patches is not None and diff <= .4 and color_diff <= .8 and changed == 0 and dark < .985 and white < .985:
            if previous_noise is None:
                previous_noise = noise_residuals(previous_patches)
            current_noise = previous_noise if patches == previous_patches else noise_residuals(patches)
            noise_match = noise_pattern_matches(previous_noise, current_noise)
        rows.append({"mean": mean_y, "dark": dark, "white": white, "green": green,
                     "diff": diff, "changed": changed, "color_diff": color_diff,
                     "noise_match": noise_match, "same_shot": same_shot, "black": False})
        previous, previous_patches, previous_noise = visual, patches, current_noise
        if index % 120 == 0:
            pct = min(83, 8 + (index / expected_frames * 72 if expected_frames else min(70, index / (fps * 60) * 70)))
            elapsed = max(.1, time.time() - started)
            set_job(job_id, progress=round(pct), stage=f"Checking frame {index + 1:,} · {elapsed:.0f}s elapsed")
    proc.stdout.close()
    return_code = proc.wait()
    log_thread.join(timeout=15)
    proc.stderr.close()
    decoded = len(rows)
    if not decoded:
        raise RuntimeError("FFmpeg could not decode any video frames.")
    events: list[dict] = []
    times = [frame_times[i] for i in range(decoded)] if all(i in frame_times for i in range(decoded)) else [i / fps for i in range(decoded)]
    frame_step = 1 / fps
    if not duration:
        duration = times[-1] + frame_step

    for index in black_frames:
        if index < decoded:
            rows[index]["black"] = True

    for first, last in group_runs(rows, lambda r: r["black"]):
        start, end = times[first], times[min(last, len(times) - 1)] + frame_step
        count = last - first + 1
        if count <= 2:
            events.append(event("black", start, end, "Critical", "Black frame / flash", f"{count} completely black frame(s). Verify this is intentional."))
        else:
            events.append(event("black_gap", start, end, "Critical", "Black interval / possible gap", f"{count} consecutive completely black frames ({end-start:.2f}s). Verify this is intentional."))

    for first, last in group_runs(rows, lambda r: r["white"] >= .985):
        start, end = times[first], times[min(last, len(times) - 1)] + frame_step
        count = last - first + 1
        title = "White flash" if count <= 2 else "White frame interval"
        events.append(event("white", start, end, "High", title, f"{count} near-white frame(s). Verify this is intentional."))

    # Repeated near-identical frames and low-motion freezes are grouped into intervals.
    almost_identical = lambda r: r["diff"] <= .4 and r["color_diff"] <= .8 and r["changed"] == 0 and r["dark"] < .985 and r["white"] < .985
    motion_at = lambda r: r["diff"] >= .75 or r["changed"] >= .005
    for first, last in group_runs(rows, almost_identical):
        start = times[max(0, first - 1)]
        end = times[min(last, len(times) - 1)] + frame_step
        if first <= 1 or last + 1 >= len(rows):
            continue
        if not (motion_at(rows[first - 1]) and motion_at(rows[last + 1])):
            continue
        pairs = last - first + 1
        if 2 <= pairs <= 5:
            events.append(event("duplicate", start, end, "High", "Possible repeated frames", f"{pairs} nearly pixel-identical frame pairs are bracketed by moving frames."))
        if end - start >= 1.5 and motion_resumes_in_same_shot(rows, first, last, fps):
            matching_noise = sum(rows[i]["noise_match"] for i in range(first, last + 1))
            # Allow a few residual changes from re-encoding a repeated picture.
            if matching_noise * 10 >= pairs * 9:
                events.append(event("freeze", start, end, "Critical", "Possible frozen picture", f"Motion stops for about {end-start:.1f}s and resumes within the same apparent shot. Sampled noise or fine texture repeats during the hold."))

    # Isolated large luma spikes with a return toward the previous level are possible flashes.
    for i in range(1, len(rows) - 1):
        a, b, c = rows[i-1]["mean"], rows[i]["mean"], rows[i+1]["mean"]
        if abs(b-a) >= 48 and abs(b-c) >= 48 and abs(a-c) <= 28 and rows[i]["dark"] < .985 and rows[i]["white"] < .985:
            events.append(event("flash", times[i], times[i] + frame_step, "Critical", "Possible one-frame flash", "Brightness spikes for one frame and returns immediately. Check for an intentional flash or transition."))

    if len(times) >= 3:
        deltas = [times[i] - times[i-1] for i in range(1, len(times)) if times[i] > times[i-1]]
        if deltas:
            sorted_deltas = sorted(deltas)
            median = sorted_deltas[len(sorted_deltas)//2]
            if median > 0:
                gap_count = 0
                for i in range(1, len(times)):
                    delta = times[i] - times[i - 1]
                    if delta > max(median * 1.8, median + .015):
                        events.append(event("timing_gap", times[i-1], times[i], "Critical", "Irregular frame-timing gap", f"Timestamp gap {delta*1000:.1f} ms; local median is {median*1000:.1f} ms. Variable-frame-rate media can produce legitimate variation."))
                        gap_count += 1
                        if gap_count >= 100: break

    # Severe all-green frames are a narrow, high-confidence subset of digital corruption.
    for i, row in enumerate(rows):
        if row["green"] >= .78:
            events.append(event("glitch", times[i], times[i] + frame_step, "Critical", "Possible green corruption frame", "Most of the decoded image is strongly green. Verify the source frame and decode warnings."))

    idet_match = re.search(r"Single frame detection:\s*TFF:\s*(\d+)\s+BFF:\s*(\d+)\s+Progressive:\s*(\d+)", "\n".join(stderr_notes))
    interlace_flagged = False
    if idet_match:
        tff, bff, progressive = map(int, idet_match.groups())
        interlaced = tff + bff
        if interlaced >= max(8, int(decoded * .05)):
            events.append(event("interlacing", 0, duration, "High", "Combing / interlaced frames detected", f"FFmpeg idet classified {interlaced:,} of {decoded:,} frames as interlaced (TFF {tff:,}, BFF {bff:,}). Confirm whether progressive output was expected."))
            interlace_flagged = True
    # Container field order can be wrong, so include it only when pixel analysis found no stronger evidence.
    field_order = stream.get("field_order", "unknown")
    if not interlace_flagged and field_order not in ("unknown", "progressive", ""):
        events.append(event("interlacing", 0, duration, "High", "Interlaced field order", f"Container reports field order '{field_order}'. Confirm whether progressive output was expected."))

    decode_errors = [line for line in stderr_notes if re.search(r"(error|corrupt|invalid data|damaged|conceal)", line, re.I)]
    if return_code != 0 or decode_errors:
        unique_errors = list(dict.fromkeys(decode_errors))[:4]
        events.append(event("corrupt", 0, duration, "Critical", "Decode warning / possible corrupt frames", "FFmpeg reported decoding problems: " + " | ".join(unique_errors)[:700]))

    events.sort(key=lambda item: (item["start"], item["kind"]))
    return {"video": {"codec": stream.get("codec_name", "unknown"), "width": stream.get("width"),
                      "height": stream.get("height"), "fps": round(fps, 3), "duration": round(duration, 3),
                      "frames_decoded": decoded, "frames_reported": stream.get("nb_frames"),
                      "pixel_format": stream.get("pix_fmt", "unknown"), "field_order": field_order},
            "events": events, "checks": {"checked": ["black", "black_gap", "freeze", "duplicate", "white", "flash", "timing_gap", "glitch", "corrupt", "interlacing"],
                      "manual_or_experimental": ["tearing", "pixelation", "banding", "noise", "flicker"]},
            "note": "Findings are candidates for editorial review. Content may intentionally contain black/white frames, freezes, repeats, or variable frame timing."}


def run_job(job_id: str, path: str):
    try:
        result = scan_file(path, job_id)
        set_job(job_id, status="done", stage="QC scan complete", progress=100, result=result)
    except Exception as exc:
        set_job(job_id, status="error", stage="Scan failed", error=str(exc))
    finally:
        try: os.unlink(path)
        except OSError: pass


class Handler(BaseHTTPRequestHandler):
    server_version = "ExportQC/1.0"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, status: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith("/api/jobs/"):
            if self.headers.get("Origin") and self.headers.get("Origin") not in (f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"):
                return self.send_json(403, {"error": "Local app origin required"})
            job_id = path.rsplit("/", 1)[-1]
            with jobs_lock: job = jobs.get(job_id)
            if job is None: return self.send_json(404, {"error": "Unknown scan"})
            return self.send_json(200, job.copy())
        target = ROOT / ("index.html" if path in ("/", "") else path.lstrip("/"))
        if not target.is_file() or ROOT not in target.resolve().parents:
            self.send_error(404); return
        data = target.read_bytes()
        content_type = "text/html; charset=utf-8" if target.suffix == ".html" else "application/octet-stream"
        self.send_response(200); self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data))); self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(data)

    def do_POST(self):
        if urlparse(self.path).path != "/api/analyze":
            self.send_json(404, {"error": "Not found"}); return
        if self.headers.get("Origin") not in (f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"):
            return self.send_json(403, {"error": "Local app origin required"})
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            self.send_json(400, {"error": "No video data received"}); return
        if length > 50 * 1024**3:
            self.send_json(413, {"error": "Video exceeds the 50 GB local scan limit"}); return
        job_id = uuid.uuid4().hex[:12]
        suffix = Path(unquote(self.headers.get("X-Filename", "video.mp4"))).suffix[:12] or ".video"
        fd, path = tempfile.mkstemp(prefix="exportqc-", suffix=suffix)
        job = {"id": job_id, "status": "running", "stage": "Receiving video locally", "progress": 1}
        with jobs_lock: jobs[job_id] = job
        try:
            with os.fdopen(fd, "wb") as out:
                remaining = length
                while remaining:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk: raise ConnectionError("Upload ended before the full video arrived")
                    out.write(chunk); remaining -= len(chunk)
        except Exception as exc:
            try: os.unlink(path)
            except OSError: pass
            set_job(job_id, status="error", stage="Upload failed", error=str(exc))
            return self.send_json(400, {"id": job_id, "error": str(exc)})
        threading.Thread(target=run_job, args=(job_id, path), daemon=True).start()
        self.send_json(202, {"id": job_id})


if __name__ == "__main__":
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("FFmpeg/FFprobe are required but are not on PATH.")
        raise SystemExit(1)
    print(f"Local Export QC is ready at http://{HOST}:{PORT}")
    print("Video files are analyzed on this Mac and temporary copies are deleted after each scan.")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
