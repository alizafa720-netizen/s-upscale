"""AI detail upscale (Real-ESRGAN general x4v3 denoise-0.5, ONNX CPU).
Har frame par AI nayi saaf detail banata hai, phir target size par
lanczos se fit hota hai. Slow hai lekin quality sab se zyada.

2026-12-26 original-look fix:
- Model ab official denoise_strength 0.5 wala blended model hai
  (x4v3 + wdn-x4v3 aadha aadha) — purana pure-denoise model chehre
  mom-jaisay smooth kar deta tha. Size/speed wahi.
- AI input cap 640 -> 960: pehle 540x960 source pehle 360x640 chhota
  hota tha, AI 1440x2560 banata tha, phir lanczos 2160x3840 — asal
  detail pehle step mein hi mar jati thi. Ab pura frame AI ko jata hai.
- Tile 256 -> 384: overlap ka fazool kaam kam, ~17% tez.
- Post chain halki: cas 0.6+unsharp ki jagah sirf cas 0.45, rang
  natural (vibrance/eq kam), aur rgb->yuv bt709 matrix se taake
  rang peela/ajeeb na ho."""
import os
import subprocess
import threading
import time
from pathlib import Path

_DIR = Path(__file__).resolve().parent
MODEL = _DIR / "realesr-general-x4v3-dn50.onnx"
if not MODEL.exists():  # purani deployment ka model fallback
    MODEL = _DIR / "realesr-general-x4v3.onnx"
_session = None
_lock = threading.Lock()


def ai_available():
    if not MODEL.exists():
        return False
    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def _get_session():
    global _session
    with _lock:
        if _session is None:
            import onnxruntime as ort
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = os.cpu_count() or 2
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            _session = ort.InferenceSession(
                str(MODEL), sess_options=opts, providers=["CPUExecutionProvider"])
        return _session


def _ai_frame(sess, frame_rgb):
    """frame_rgb: uint8 HxWx3 -> uint8 4H x 4W x3 (tiled for big frames)."""
    import numpy as np
    h, w = frame_rgb.shape[:2]
    tile, pad = 384, 12
    if h <= tile and w <= tile:
        x = frame_rgb.astype(np.float32).transpose(2, 0, 1)[None] / 255.0
        y = sess.run(None, {sess.get_inputs()[0].name: x})[0][0]
        return (np.clip(y.transpose(1, 2, 0), 0, 1) * 255).astype(np.uint8)
    out = np.zeros((h * 4, w * 4, 3), dtype=np.uint8)
    for ty in range(0, h, tile):
        for tx in range(0, w, tile):
            y0, y1 = max(0, ty - pad), min(h, ty + tile + pad)
            x0, x1 = max(0, tx - pad), min(w, tx + tile + pad)
            crop = frame_rgb[y0:y1, x0:x1]
            x = crop.astype(np.float32).transpose(2, 0, 1)[None] / 255.0
            y = sess.run(None, {sess.get_inputs()[0].name: x})[0][0]
            big = (np.clip(y.transpose(1, 2, 0), 0, 1) * 255).astype(np.uint8)
            oy, ox = (ty - y0) * 4, (tx - x0) * 4
            hh, ww = min(tile, h - ty) * 4, min(tile, w - tx) * 4
            out[ty * 4:ty * 4 + hh, tx * 4:tx * 4 + ww] = big[oy:oy + hh, ox:ox + ww]
    return out


def ai_upscale_video(src, dst, info, ow, oh, job, jobs_lock, crf="15"):
    """Decode -> AI har frame -> encode target size + asal audio.
    job progress/eta update hota hai; cancel check har frame par."""
    import numpy as np
    iw, ih, fps = info["width"], info["height"], info["fps"] or 24
    total = max(1, int(round((info["duration"] or 0) * fps)))
    # Speed: AI ko sirf utna frame do jitna target ke liye chahiye
    # (target/4), bari video pehle chhoti — AI detail wahi, waqt aadha.
    aw = max(2, min(iw, round(ow / 4 / 2) * 2))
    ah = max(2, min(ih, round(oh / 4 / 2) * 2))
    # RAM/speed cap: AI frame ki lambi side max 960 (4K target ke liye
    # 2160/4=540 x 3840/4=960 pura frame AI ko jata hai, detail nahi marti)
    if max(aw, ah) > 960:
        s = 960 / max(aw, ah)
        aw = max(2, round(aw * s / 2) * 2)
        ah = max(2, round(ah * s / 2) * 2)
    sess = _get_session()
    dec = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", str(src),
         "-vf", f"scale={aw}:{ah}:flags=lanczos",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE)
    vf = (f"scale={ow}:{oh}:flags=lanczos+accurate_rnd"
          ":out_color_matrix=bt709:out_range=tv,"
          "cas=0.45,vibrance=0.05,eq=contrast=1.01,format=yuv420p")
    enc_cmd = ["ffmpeg", "-y", "-v", "error",
               "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{aw * 4}x{ah * 4}", "-r", str(fps), "-i", "-",
               "-i", str(src), "-map", "0:v", "-vf", vf,
               "-c:v", "libx264", "-preset", "veryfast", "-crf", crf,
               "-maxrate", "30M", "-bufsize", "60M",
               "-threads", "2", "-x264-params", "rc-lookahead=0:ref=1:bframes=0",
               "-profile:v", "high", "-level", "5.1",
               "-color_primaries", "bt709", "-color_trc", "bt709",
               "-colorspace", "bt709", "-movflags", "+faststart"]
    if info["has_audio"]:
        enc_cmd += ["-map", "1:a", "-c:a", "aac", "-b:a", "192k"]
    else:
        enc_cmd += ["-an"]
    enc_cmd.append(str(dst))
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE,
                           stderr=subprocess.PIPE)
    frame_bytes = aw * ah * 3
    done, t0 = 0, time.time()
    try:
        while True:
            with jobs_lock:
                if job["status"] == "cancelled":
                    dec.kill(); enc.kill()
                    return False
            raw = dec.stdout.read(frame_bytes)
            if len(raw) < frame_bytes:
                break
            frame = np.frombuffer(raw, dtype=np.uint8).reshape(ah, aw, 3)
            big = _ai_frame(sess, frame)
            try:
                enc.stdin.write(big.tobytes())
            except BrokenPipeError:
                break
            done += 1
            elapsed = time.time() - t0
            eta = int(elapsed / done * max(0, total - done)) if done else None
            with jobs_lock:
                job["progress"] = min(99, int(done / total * 100))
                job["eta_sec"] = eta
    finally:
        try:
            dec.stdout.close(); dec.wait(timeout=10)
        except Exception:
            dec.kill()
        try:
            enc.stdin.close()
        except Exception:
            pass
    err = enc.stderr.read().decode(errors="ignore")
    enc.wait()
    if enc.returncode != 0:
        raise RuntimeError("AI encode fail: " + err[-400:])
    return True
