#!/usr/bin/env python3
"""S Upscale server — strong/full backend for 1080p / 2K / 4K video upscaling.

Zero Python dependencies: only ffmpeg + ffprobe on the machine.
Run:  python3 server.py            (PORT env, default 8080)

API
  GET    /api/health               server + ffmpeg status, queue stats
  POST   /api/jobs                 raw video body; headers X-Filename,
                                   X-Target (1080p|2k|4k), X-Quality
                                   (fast|balanced|best), X-Enhance (1|0)
  GET    /api/jobs/<id>            job status, progress %, ETA, specs
  POST   /api/jobs/<id>/cancel     cancel a queued/processing job
  GET    /api/jobs/<id>/download   finished MP4 (Range supported)

Env: PORT, MAX_UPLOAD_MB (500), MAX_PARALLEL (1), JOB_TTL_MIN (60)
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "public"
UPLOADS = ROOT / "data" / "uploads"
OUTPUTS = ROOT / "data" / "outputs"
UPLOADS.mkdir(parents=True, exist_ok=True)
OUTPUTS.mkdir(parents=True, exist_ok=True)

MAX_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "500")) * 1024 * 1024
MAX_PARALLEL = max(1, int(os.environ.get("MAX_PARALLEL", "1")))
JOB_TTL = int(os.environ.get("JOB_TTL_MIN", "30")) * 60  # dono videos 30 min mein delete
TARGETS = {"1080p": 1920, "2k": 2560, "4k": 3840}  # long side in pixels
PRESETS = {"fast": ("veryfast", "19"), "balanced": ("veryfast", "17"), "best": ("veryfast", "15")}
ALLOWED_EXT = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")

jobs = {}
jobs_lock = threading.Lock()
work_sem = threading.Semaphore(MAX_PARALLEL)
started_at = time.time()


# ---------------------------------------------------------------- processing
def ffprobe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_streams", "-show_format", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    data = json.loads(out.stdout or "{}")
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not video:
        raise ValueError("Is file mein video stream nahi mila.")
    fps = 0.0
    if video.get("avg_frame_rate") and "/" in video["avg_frame_rate"]:
        num, den = video["avg_frame_rate"].split("/")
        fps = round(int(num) / max(1, int(den)), 2)
    return {
        "width": int(video["width"]),
        "height": int(video["height"]),
        "codec": video.get("codec_name", ""),
        "fps": fps,
        "duration": float(data.get("format", {}).get("duration") or video.get("duration") or 0),
        "has_audio": audio is not None,
    }


def output_size(w, h, target):
    """Long side hits the target, aspect kept, even numbers, never downscale."""
    scale = 1.0 if max(w, h) >= target else target / max(w, h)
    return max(2, round(w * scale / 2) * 2), max(2, round(h * scale / 2) * 2), scale


def build_filter(ow, oh, enhance, iw=0, ih=0, quality="balanced"):
    """Full strong chain: denoise -> deband -> do-step Lanczos scale
    -> CAS sharpen -> halki unsharp -> rang. Best mode sab se mazboot."""
    parts = ["format=yuv420p", "setsar=1"]
    if enhance:
        # 2026-12-26: denoise halka — zyada denoise detail kha kar
        # chehre mom-jaisay kar deta tha, original look ke khilaf hai
        if quality == "best":
            parts.append("hqdn3d=1.2:1.2:4:4")    # halka noise saaf
        else:
            parts.append("hqdn3d=1.0:1.0:3:3")    # light noise saaf
        parts.append("gradfun=1.2:8")             # banding (rangon ki seedhi) khatam
    flags = "lanczos+accurate_rnd+full_chroma_inp+full_chroma_int"
    # bara jump ho to do steps mein scale — kinare saaf rehte hain
    if False and iw and ih and max(ow / iw, oh / ih) > 2.0:
        mw = max(2, round((iw + ow) / 2 / 2) * 2)
        mh = max(2, round((ih + oh) / 2 / 2) * 2)
        parts.append(f"scale={mw}:{mh}:flags={flags}")
    parts.append(f"scale={ow}:{oh}:flags={flags}")
    if enhance:
        # sharpen/rang bhi halke — zyada karne se kinare nakli aur
        # rang peela/tez ho jata tha, asal jaisa nahi rehta tha
        parts.append("cas=0.6" if quality == "best" else "cas=0.5")
        if quality in ("balanced", "best"):
            parts.append("unsharp=5:5:0.35:5:5:0.0" if quality == "best" else "unsharp=5:5:0.3:5:5:0.0")
        parts.append("vibrance=0.10" if quality == "best" else "vibrance=0.08")
        parts.append("eq=contrast=1.03:saturation=1.04" if quality == "best" else "eq=contrast=1.02:saturation=1.03")
    parts.append("format=yuv420p")
    return ",".join(parts)


def queue_position(job_id):
    with jobs_lock:
        queued = [j["id"] for j in sorted(jobs.values(), key=lambda j: j["created_at"])
                  if j["status"] == "queued"]
    return queued.index(job_id) + 1 if job_id in queued else 0


def run_job(job_id):
    with jobs_lock:
        job = jobs[job_id]
    src = Path(job["src"])
    dst = OUTPUTS / f"{job_id}.mp4"
    with work_sem:  # ek waqt mein limited jobs — server crash nahi hoga
        with jobs_lock:
            if job["status"] == "cancelled":
                src.unlink(missing_ok=True)
                return
        try:
            info = ffprobe(src)
            ow, oh, scale = output_size(info["width"], info["height"], TARGETS[job["target"]])
            preset, crf = PRESETS.get(job["quality"], PRESETS["balanced"])
            with jobs_lock:
                job.update(status="processing", source=info,
                           output={"width": ow, "height": oh},
                           scale=round(scale, 2), progress=0, eta_sec=None,
                           started_at=time.time())
            # Best = AI detail mode (Real-ESRGAN), agar model mojood ho
            if job["quality"] == "best" and scale > 1.01:
                try:
                    from ai_upscale import ai_available, ai_upscale_video
                except Exception:
                    ai_available = lambda: False  # noqa: E731
                if ai_available():
                    ok = ai_upscale_video(src, dst, info, ow, oh,
                                          job, jobs_lock, crf=crf)
                    with jobs_lock:
                        cancelled = job["status"] == "cancelled"
                    if cancelled or not ok:
                        dst.unlink(missing_ok=True)
                        return
                    out_info = ffprobe(dst)
                    if (out_info["width"], out_info["height"]) != (ow, oh):
                        raise RuntimeError(
                            f"Size mismatch: chahiye tha {ow}x{oh}, bana "
                            f"{out_info['width']}x{out_info['height']}")
                    with jobs_lock:
                        job.update(status="done", progress=100, eta_sec=0,
                                   dst=str(dst), ai=True,
                                   output={**out_info,
                                           "size_mb": round(dst.stat().st_size / 1048576, 2)},
                                   finished_at=time.time())
                    return
            cmd = [
                "ffmpeg", "-y", "-noautorotate", "-i", str(src),
                "-map", "0:v:0", "-map", "0:a?",
                "-vf", build_filter(ow, oh, job["enhance"],
                                    info["width"], info["height"], job["quality"]),
                "-c:v", "libx264", "-preset", preset, "-crf", crf,
                # halki RAM wale free server (512MB) par bhi 4K chal jaye
                "-threads", "0", "-x264-params", "rc-lookahead=0:ref=1:bframes=0",
                "-profile:v", "high", "-level", "5.1",
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
                "-movflags", "+faststart",
            ]
            if info["has_audio"]:
                cmd += ["-c:a", "aac", "-b:a", "192k"]
            else:
                cmd += ["-an"]
            cmd += ["-progress", "pipe:1", "-nostats", str(dst)]

            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
            with jobs_lock:
                job["pid"] = proc.pid
            duration = info["duration"] or 0
            t0 = time.time()
            for line in proc.stdout:
                m = re.match(r"out_time_ms=(\d+)", line.strip())
                if m and duration > 0:
                    done_sec = int(m.group(1)) / 1_000_000
                    pct = min(99, int(done_sec / duration * 100))
                    elapsed = time.time() - t0
                    eta = int(elapsed / max(done_sec, 0.1) * (duration - done_sec)) \
                        if done_sec > 0.5 else None
                    with jobs_lock:
                        job["progress"] = pct
                        job["eta_sec"] = eta
            stderr = proc.stderr.read()
            proc.wait()
            with jobs_lock:
                cancelled = job["status"] == "cancelled"
            if cancelled:
                dst.unlink(missing_ok=True)
                return
            if proc.returncode != 0 or not dst.exists():
                # Fallback: saada filter se dobara — ajeeb file par bhi chal jaye
                simple = ["ffmpeg", "-y", "-noautorotate", "-i", str(src),
                          "-map", "0:v:0", "-map", "0:a?",
                          "-vf", f"format=yuv420p,setsar=1,scale={ow}:{oh}:flags=lanczos,format=yuv420p",
                          "-c:v", "libx264", "-preset", "veryfast", "-crf", crf,
                          "-profile:v", "high", "-level", "5.1",
                          "-movflags", "+faststart"]
                simple += ["-c:a", "aac", "-b:a", "192k"] if info["has_audio"] else ["-an"]
                simple.append(str(dst))
                r = subprocess.run(simple, capture_output=True, text=True)
                if r.returncode != 0 or not dst.exists():
                    raise RuntimeError("ffmpeg fail: " + (r.stderr or stderr or "")[-400:])
            out_info = ffprobe(dst)
            # Asli size check: jo wada kiya, wahi file mein hai ya nahi
            if (out_info["width"], out_info["height"]) != (ow, oh):
                raise RuntimeError(
                    f"Size mismatch: chahiye tha {ow}x{oh}, bana "
                    f"{out_info['width']}x{out_info['height']}")
            with jobs_lock:
                job.update(status="done", progress=100, eta_sec=0, dst=str(dst),
                           output={**out_info,
                                   "size_mb": round(dst.stat().st_size / 1048576, 2)},
                           finished_at=time.time())
        except Exception as e:  # noqa: BLE001
            with jobs_lock:
                if job["status"] != "cancelled":
                    job.update(status="error", error=str(e))
        finally:
            src.unlink(missing_ok=True)


def cleanup_loop():
    """Purani files khud saaf — disk kabhi full nahi hogi."""
    while True:
        time.sleep(60)
        now = time.time()
        with jobs_lock:
            old = [jid for jid, j in jobs.items()
                   if now - j.get("finished_at", j["created_at"]) > JOB_TTL
                   and j["status"] in ("done", "error", "cancelled")]
            for jid in old:
                dst = jobs[jid].get("dst")
                if dst:
                    Path(dst).unlink(missing_ok=True)
                del jobs[jid]


# --------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SUpscale/2.0"

    def log_message(self, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Filename, X-Target, X-Quality, X-Enhance, Range")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            data = (PUBLIC / "index.html").read_bytes()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/health":
            with jobs_lock:
                counts = {}
                for j in jobs.values():
                    counts[j["status"]] = counts.get(j["status"], 0) + 1
            self.send_json(200, {
                "ok": True, "service": "S Upscale", "version": "2.0",
                "ffmpeg": shutil.which("ffmpeg") is not None,
                "uptime_sec": int(time.time() - started_at),
                "max_parallel": MAX_PARALLEL, "jobs": counts,
                "targets": {k: v for k, v in TARGETS.items()},
            })
            return
        m = re.match(r"^/api/jobs/([a-f0-9]+)(/download)?$", path)
        if m:
            with jobs_lock:
                job = dict(jobs[m.group(1)]) if m.group(1) in jobs else None
            if not job:
                self.send_json(404, {"error": "Job nahi mila (shayad expire ho gaya)."})
                return
            if m.group(2):
                self._download(job)
                return
            for k in ("src", "dst", "pid"):
                job.pop(k, None)
            if job["status"] == "queued":
                job["queue_position"] = queue_position(job["id"])
            self.send_json(200, job)
            return
        self.send_json(404, {"error": "Not found"})

    def _download(self, job):
        if job["status"] != "done":
            self.send_json(409, {"error": "Video abhi tayyar nahi."})
            return
        data_path = Path(job["dst"])
        if not data_path.exists():
            self.send_json(410, {"error": "File expire ho gayi, dobara upscale karo."})
            return
        size = data_path.stat().st_size
        name = re.sub(r"[^\w.\- ]", "_",
                      f"{Path(job['filename']).stem}-{job['target'].upper()}.mp4")
        start, end = 0, size - 1
        range_hdr = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
        partial = bool(m and (m.group(1) or m.group(2)))
        if partial:
            if m.group(1):
                start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
            if not m.group(1) and m.group(2):  # suffix range
                start = max(0, size - int(m.group(2)))
                end = size - 1
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self._cors()
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.end_headers()
        with open(data_path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(1024 * 256, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_POST(self):
        path = urlparse(self.path).path
        m = re.match(r"^/api/jobs/([a-f0-9]+)/cancel$", path)
        if m:
            with jobs_lock:
                job = jobs.get(m.group(1))
                if not job:
                    self.send_json(404, {"error": "Job nahi mila."})
                    return
                pid = job.get("pid")
                job["status"] = "cancelled"
            if pid:
                try:
                    os.kill(pid, 15)
                except OSError:
                    pass
            self.send_json(200, {"id": m.group(1), "status": "cancelled"})
            return
        if path != "/api/jobs":
            self.send_json(404, {"error": "Not found"})
            return
        target = (self.headers.get("X-Target") or "4k").lower()
        quality = (self.headers.get("X-Quality") or "balanced").lower()
        enhance = (self.headers.get("X-Enhance") or "1") == "1"
        filename = Path(unquote(self.headers.get("X-Filename") or "video.mp4")).name
        length = int(self.headers.get("Content-Length") or 0)
        if target not in TARGETS:
            self.send_json(400, {"error": "Target 1080p, 2k ya 4k hona chahiye."})
            return
        if quality not in PRESETS:
            quality = "balanced"
        if length <= 0 or length > MAX_BYTES:
            self.send_json(413, {"error": f"File size limit {MAX_BYTES // 1048576}MB hai."})
            return
        job_id = uuid.uuid4().hex
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXT:
            ext = ".mp4"
        src = UPLOADS / f"{job_id}{ext}"
        remaining = length
        with open(src, "wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(1024 * 256, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        if remaining > 0:
            src.unlink(missing_ok=True)
            self.send_json(400, {"error": "Upload adhoora reh gaya, dobara try karo."})
            return
        job = {"id": job_id, "status": "queued", "progress": 0, "target": target,
               "quality": quality, "enhance": enhance, "filename": filename,
               "src": str(src), "created_at": time.time()}
        with jobs_lock:
            jobs[job_id] = job
        threading.Thread(target=run_job, args=(job_id,), daemon=True).start()
        self.send_json(202, {"id": job_id, "status": "queued",
                             "queue_position": queue_position(job_id)})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    threading.Thread(target=cleanup_loop, daemon=True).start()
    print(f"S Upscale server v2: http://0.0.0.0:{port}  (parallel={MAX_PARALLEL})")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
