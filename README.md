# Video Translation Workbench

Source-only example for ingesting a Douyin link, translating spoken Chinese,
rendering English voice/subtitles, and preparing a TikTok upload. No captured
videos, accounts, tokens, local settings, or deployment state are included.

## Local setup (Windows)

1. Install Python 3.12 and FFmpeg. Make sure `ffmpeg` and `ffprobe` are on PATH.
2. Run `py -3.12 -m venv .venv` and `.venv\Scripts\python -m pip install -r requirements.txt`.
3. Run `.venv\Scripts\python -m uvicorn douyin_translate_app.app:app --host 127.0.0.1 --port 8765`.
4. Open `http://127.0.0.1:8765/studio`.

For TikTok posting, copy `deployment/cloudflare/tiktok_credentials.env.example`
to `deployment/cloudflare/tiktok_credentials.env` and use your own TikTok
Developer Portal credentials. The callback URL and verified media domain must
match your deployment. Set `STUDIO_ADMIN_USER` and `STUDIO_ADMIN_PASSWORD` in
the process environment or create a local password file as your deployment
requires. Never commit credentials, tokens or media.

The default `media.example.com` and `support@example.com` values are placeholders;
replace them before deploying a public service. Optional Agent Reach integration
uses `AGENT_REACH_SOCIAL_PROJECT` to locate an installed extractor. Local ASR
can run without that external project.

## Tests

Run `.venv\Scripts\python -m unittest discover -s douyin_translate_app/tests -p "test_*.py"`.
The Windows deployment scripts are optional examples and require adapting task
names and tunnel configuration to your machine.

## Privacy before publishing

This repository was exported from a fresh source-only snapshot, not from the
working repository history. Before pushing changes, review `git diff --cached`
and verify that no `*.env`, token file, local database, log or media was added.
Any credential previously shared outside this repository should be rotated.
