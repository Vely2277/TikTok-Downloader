# TikTok Downloader

Local-first FastAPI application for downloading publicly available TikTok videos as MP4 or extracting MP3 audio with `yt-dlp` and FFmpeg.
MP4 downloads are checked for both video and audio streams. Compatible AAC audio is kept as-is;
other audio codecs are normalized to AAC while the video stream is copied without re-encoding.
FFprobe verifies the final file before it is sent to the browser or added to a batch archive.

## API

- `GET /health` - health check.
- `POST /api/info` - accepts `{"url":"https://..."}` and returns metadata.
- `POST /api/download` - accepts `{"url":"https://...", "format":"mp4", "resolution":720}` or `"mp3"` and streams the file. The requested resolution is matched to the closest available video height; ties prefer the higher quality.
- `POST /api/batch` - admin-only asynchronous batch job. Send `X-Admin-Password` and JSON such as `{"links":"url1, url2\nurl3", "project_name":"Vacation Clips", "format":"mp4", "resolution":720}`.
- `POST /api/admin/verify` - validates the admin password before revealing the batch workspace.
- `GET /api/batch/{job_id}` - admin-only progress status for a batch job.
- `GET /api/batch/{job_id}/download` - admin-only ZIP download after completion.

If `API_KEY` is configured, send it as `X-API-Key`. Interactive OpenAPI documentation is available at `/docs`.
Set `ADMIN_PASSWORD` before starting the server to enable the batch administrator interface.
Open `/admin` to access the separate protected batch page; the public homepage contains no batch controls.
Batch links are unlimited and may be separated by commas, spaces, tabs, or new lines. Each item gets five
initial attempts, then failed items get three additional attempts. The batch pauses for three seconds
after every four successful downloads. The generated ZIP archive is retained for one hour so a
failed or interrupted transfer can be retried. Successful files are
named with the project name and original input number.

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
   $env:ADMIN_PASSWORD = "choose-a-strong-local-password"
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

Push this folder to GitHub and create a Render **Web Service** from the repository. Render detects `render.yaml`, builds the Dockerfile, installs FFmpeg, and starts Uvicorn on Render's `PORT`. Batch jobs run asynchronously, but very large batches still consume service time, disk space, and bandwidth. The service filesystem is ephemeral; files are streamed and cleaned up after each request.

Set `API_KEY` in Render for optional single-download API access and set `ADMIN_PASSWORD`
for the protected batch interface. Cookie configuration is optional:
`YT_DLP_COOKIE_FILE` can point to a mounted/provided cookie file, while
`YT_DLP_COOKIES_FROM_BROWSER` is generally unsuitable on a headless server.

Use the API only for content you are authorized to download and comply with TikTok's terms and applicable law.

