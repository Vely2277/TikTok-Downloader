# TikTok Downloader

Local-first FastAPI application for downloading publicly available TikTok videos as MP4 or extracting MP3 audio with `yt-dlp` and FFmpeg.

## API

- `GET /health` - health check.
- `POST /api/info` - accepts `{"url":"https://..."}` and returns metadata.
- `POST /api/download` - accepts `{"url":"https://...", "format":"mp4", "resolution":720}` or `"mp3"` and streams the file. The requested resolution is matched to the closest available video height; ties prefer the higher quality.
- `POST /api/batch` - accepts `{"urls":["https://..."]}` and streams a ZIP containing MP4 files (maximum 10 URLs).

If `API_KEY` is configured, send it as `X-API-Key`. Interactive OpenAPI documentation is available at `/docs`.

## Local setup

1. Install Python 3.10+ and FFmpeg. On Windows, install FFmpeg with `winget install Gyan.FFmpeg`, then reopen the terminal.
2. Create and activate an environment:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   ```

3. Start the server:

   ```powershell
   uvicorn main:app --reload
   ```

4. Open `http://127.0.0.1:8000`.

Keep yt-dlp current when TikTok changes: `python -m pip install --upgrade yt-dlp`.
The app also installs `curl-cffi` and asks yt-dlp to impersonate Chrome, which can
help when TikTok blocks ordinary HTTP fingerprints. TikTok can still temporarily
break extraction upstream; an error such as `Unexpected response from webpage
request` means yt-dlp's current TikTok extractor needs a newer compatibility fix,
or the request needs valid browser cookies.

## Render deployment

Push this folder to GitHub and create a Render **Web Service** from the repository. Render detects `render.yaml`, builds the Dockerfile, installs FFmpeg, and starts Uvicorn on Render's `PORT`. The service filesystem is ephemeral; files are streamed and cleaned up after each request.

Set `API_KEY` in Render for private API access. Cookie configuration is optional: `YT_DLP_COOKIE_FILE` can point to a mounted/provided cookie file, while `YT_DLP_COOKIES_FROM_BROWSER` is generally unsuitable on a headless server.

Use the API only for content you are authorized to download and comply with TikTok's terms and applicable law.

