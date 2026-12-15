# S Upscale — Video to 2K / 4K (online website + strong server)

Simple video ko 1080p, 2K (2560×1440) ya 4K (3840×2160) mein upscale karne ki
online website. Vertical video par 4K = 2160×3840, 2K = 1440×2560.
Na app, na extension — browser mein link kholo, video dalo, download karo.

## Server ki taqat (v2)
- **Queue system** — ek waqt mein limited jobs (default 1), baqi line mein;
  server overload/crash nahi hota. Queue number user ko dikhta hai.
- **Asli size guarantee** — output file ko ffprobe se check kiya jata hai;
  jo size wada kiya (maslan 2160×3840), file mein wahi na ho to error.
- **Enhance chain** — denoise (hqdn3d) → deband (gradfun) → Lanczos upscale
  → CAS sharpen → vibrance/colour, BT.709 colour tags, high bitrate (CRF 16–20).
- **Progress + ETA** — asal % aur baqi waqt ka andaza.
- **Cancel** — chalti job roki ja sakti hai.
- **Range download** — video website par play bhi hoti hai, download resume bhi.
- **Auto cleanup** — tayyar files 60 minute baad khud delete, disk full nahi hoti.
- **Health check** — `GET /api/health` (queue stats ke saath).
- **CORS on** — website alag domain par ho to bhi API chalegi.

## Chalana
Sirf `ffmpeg` chahiye, koi Python package nahi.

```bash
python3 server.py                 # http://localhost:8080
PORT=3000 MAX_PARALLEL=2 python3 server.py
```

Docker:
```bash
docker compose up -d --build      # http://localhost:8080
```

## Online live karna
Static hosting (Cloudflare Pages/Netlify) par nahi chalegi — upscale server par
ffmpeg se hota hai. Live ke liye ffmpeg wala server chahiye: VPS ya Docker
hosting. Free hosting par CPU slow hota hai — chhoti clips (10–30s) theek,
lambi video ka 4K wahan bohat dair lega.

## Sach wali baat (quality)
Output file ka size asal 2K/4K hota hai aur video pehle se saaf/sharp lagti
hai, lekin jo detail original mein thi hi nahi, wo nayi nahi banti. Asli AI
detail (Real-ESRGAN type) ke liye GPU server chahiye.

## Settings (env)
- `PORT` (8080) • `MAX_UPLOAD_MB` (500) • `MAX_PARALLEL` (1) • `JOB_TTL_MIN` (60)
