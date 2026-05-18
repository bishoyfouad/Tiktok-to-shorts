# TikTok → YouTube Shorts Auto-Pipeline

Automatically scrapes TikTok hashtag pages, downloads matching videos, and uploads them to YouTube Shorts — fully hands-free after the initial setup.

## Features
- Scrapes TikTok hashtag pages via Selenium (bypasses yt-dlp blocking)
- Filters by duration (≤ 59s) and English language
- Perceptual hash deduplication to catch reposts across different accounts
- Parallel downloads with smart batching
- Auto-uploads to YouTube Studio via Selenium (no OAuth required)
- Configurable title/description templates with automatic `#Shorts` tagging
- SQLite-backed upload history with legacy JSON migration
- Retry logic on failed uploads
- HTML dashboard report generated after every run

## Setup
1. Install Python 3.8+
2. Install Brave Browser and log into YouTube in it
3. Run the script — dependencies install automatically

\`\`\`
python tiktok_to_shorts.py
\`\`\`

## Config
Edit the constants at the top of the file:
- `SEARCH_HASHTAGS` — hashtags to scrape
- `VIDEOS_PER_HASHTAG` — how many videos to pull per tag
- `MAX_DOWNLOADS_PER_RUN` — upload cap per run
- `TITLE_TEMPLATE` / `DESC_TEMPLATE` — YouTube metadata format

## Requirements
- Python 3.8+
- Brave Browser (Chrome also works with minor edits)
- yt-dlp, selenium, imagehash, langdetect, Pillow, requests (auto-installed)

## Disclaimer
This tool automates interactions with TikTok and YouTube. Use at your own risk — it may violate the Terms of Service of both platforms.
