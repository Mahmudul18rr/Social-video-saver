# Social Video Saver — Web Downloader Backend

FastAPI + [yt-dlp](https://github.com/yt-dlp/yt-dlp) server that powers the
website downloader: paste a public link → see title/thumbnail/qualities →
download the file (MP4 up to 4K where available, MP3/M4A audio).

Only download content you own or have the right to download.

## API

| Endpoint | What it does |
|---|---|
| `GET /api/health` | Health check |
| `POST /api/info` `{"url": "..."}` | Title, thumbnail, duration, format list |
| `GET /api/download?url=...&quality=720` | The file itself (`quality`: `best`, `2160`, `1440`, `1080`, `720`, `480`, `360`, `mp3`, `m4a`) |

Built-in guards: public http(s) hosts only (private/loopback blocked),
per-IP rate limits, max 2 parallel downloads, 300 MB per file
(`MAX_FILE_MB`), temp files deleted after each download.

## Deploy free on Render (recommended)

Render's free web service runs the included `Dockerfile`, so ffmpeg
(video+audio merging, MP3 extraction) is included.

1. Put this `backend/` folder in a GitHub repo (it can live in the same
   `Social-video-saver` repo as the website).
2. Go to [render.com](https://render.com) → sign up free (GitHub login works).
3. **New → Web Service** → connect the repo.
4. Settings:
   - **Root Directory:** `backend` (skip if the repo root *is* this folder)
   - **Runtime:** Docker
   - **Instance Type:** Free
   - **Health Check Path:** `/api/health`
5. **Create Web Service** and wait for the first build (a few minutes).
6. Your backend URL looks like `https://social-video-saver-api.onrender.com`.
   Open `https://…onrender.com/api/health` — it should return `{"status":"ok",…}`.

Alternative: **New → Blueprint** and point Render at the repo — the included
`render.yaml` sets everything up automatically (if `backend/` is a subfolder,
set the blueprint path to `backend/render.yaml`).

### Connect the website

Any one of these:

- **Permanent (best):** in `website/index.html`, find `var SVS_API_BASE = "";`
  and put your Render URL there, then push the updated `index.html` to
  GitHub Pages.
- **Quick test:** open the website, expand **Backend server settings** under
  the downloader, paste the Render URL, tap **Save** (stored in that browser).
- **Link test:** open `https://mahmudul18rr.github.io/Social-video-saver/?api=https://your-backend.onrender.com`

Then also set `ALLOWED_ORIGINS=https://mahmudul18rr.github.io` in Render →
Environment, so only your website can call the API from a browser.

## Free-tier reality check

- **Sleep:** Render free services sleep after ~15 min idle. The first request
  then takes ~30–60 s to wake. The website already tells users this.
- **Bandwidth/CPU:** free tier is small. 4K files are huge — the 300 MB cap
  will reject many; that's what the Android app is for.
- **Bot checks:** YouTube/Facebook/Instagram sometimes block datacenter IPs
  ("Sign in to confirm you're not a bot") or require login for private
  content. The API returns a clear error in those cases; the app on the
  user's own phone usually still works. No cookies are used or stored.
- **yt-dlp updates:** sites change often. Redeploy/restart the service to get
  the newest yt-dlp (`requirements.txt` allows the latest), or bump it
  manually when a site breaks.

## Run locally

```bash
cd backend
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt   # ffmpeg must be installed on the system
uvicorn app:app --reload --port 8000
```

Test:

```bash
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/info \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=aqz-KE-bpKQ"}'
curl -OJ "http://127.0.0.1:8000/api/download?quality=360&url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Daqz-KE-bpKQ"
```

Then serve `website/index.html` any way you like and set the backend URL to
`http://127.0.0.1:8000` under Backend server settings.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `MAX_FILE_MB` | `300` | Max file size per download |
| `MAX_PARALLEL_DOWNLOADS` | `2` | Parallel downloads allowed |
| `ALLOWED_ORIGINS` | `*` | CORS origins, comma-separated |
| `PORT` | `10000` | Set automatically by Render |
