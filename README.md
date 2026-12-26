<div align="center">

<img src="assets/pictures/aniscoop_noB.png" alt="AniScoop logo" width="200">

# AniScoop

**Automated Arabic anime news and trailers for Telegram and Instagram.**

[Instagram @ani_scoop](https://www.instagram.com/ani_scoop) ·
[Telegram @ani_scoop](https://t.me/ani_scoop)

![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-Automated-2088FF?logo=githubactions&logoColor=white)
![Telegram](https://img.shields.io/badge/Telegram-Bot%20API-26A5E4?logo=telegram&logoColor=white)
![Instagram](https://img.shields.io/badge/Instagram-Graph%20API-E4405F?logo=instagram&logoColor=white)

</div>

> **بالعربية:** AniScoop بوت آلي يجمع أهم أخبار الأنمي والتريلرات الرسمية، يرتبها حسب الأهمية والشعبية، يكتبها بالعربية، يصممها في كاروسيل وريلز، وينشرها على Telegram وInstagram عبر GitHub Actions دون خادم دائم.

## Overview

AniScoop is a Python automation system with two independent publishing pipelines:

- **News** — collects anime news from RSS sources, ranks it, writes an Arabic post, renders a designed carousel, and publishes it to Telegram and Instagram.
- **Trailers** — monitors official anime YouTube channels, prepares Arabic-subtitled video, publishes the full trailer to Telegram, and publishes a designed vertical Reel to Instagram.

The repository contains code and static assets only. Runtime queues and history are kept outside the repository, and generated media is hosted externally when a publishing API requires a public URL.

## Features

### News pipeline

- RSS collection from Anime News Network, Crunchyroll, Anime Corner, and MyAnimeList News, with ComicBook Anime, Siliconera Anime, and Anime Herald as lower-weight supporting sources.
- Ranking based on source trust, recency, expected audience interest, and trending signals from AniList and Jikan/MyAnimeList.
- Filtering of low-value categories such as merchandise, rankings, reviews, and interviews.
- Semantic duplicate detection using the anime title, event type, and season or year, so the same announcement is not republished under a different headline.
- Arabic post generation with confirmed facts, source attribution, cautious wording for rumors, and engagement-oriented captions.
- Family-safety checks for candidate images before selection.
- Designed **1080×1350 JPEG carousels** with at least two slides: a cover, the full artwork, and a details slide when useful.
- Publishing limits and spacing designed to avoid flooding the audience: up to four news posts per day by default, with shorter spacing for urgent items.
- If a news post reaches Telegram but Instagram publishing fails, the item is finalized as `ig_failed_manual`, is not retried in later runs, and the admin receives one Telegram alert to post it manually from the channel. Trailer publishing keeps its existing retry behavior.

### Trailer pipeline

- Monitoring of official channels listed in `trailer_sources.json`, including Crunchyroll, Netflix Anime, Aniplex USA, TOHO animation, MAPPA, KADOKAWA Anime, ufotable, Bandai Namco Filmworks, Wit Studio, and Toei Animation.
- Detection of official trailers, teasers, and promotional videos.
- Arabic subtitles from an available subtitle track when possible, otherwise machine-translated and burned into the video with FFmpeg.
- Family-safety checks for thumbnails and sampled video frames.
- Full trailer publishing to Telegram with an Arabic explanatory caption.
- **1080×1920 Instagram Reels** with a black-band design: Arabic hook and title above the video, AniScoop branding and a Telegram call to action below it, and subtitles kept on the video itself.
- Longer trailers are trimmed to a focused Reel segment while the full version remains available on Telegram.
- Publishing limits and spacing: up to three trailers per day by default, during daytime and evening hours in the Africa/Algiers timezone.

### Continuity

When nothing has been published for 12 hours, AniScoop can publish a carousel of anime episodes scheduled for the next 24 hours, using AniList schedule data. This is limited to once per day, runs from the morning slot onward, and does not replace real news.

### AI providers

News and video workloads use separate provider chains so they do not compete for the same quota:

| Pipeline | Primary | Fallback |
|---|---|---|
| News | Groq | OpenRouter |
| Video | Gemini | Groq, then OpenRouter |

AI is used for news analysis and Arabic writing, trailer analysis and hooks, subtitle translation, and image/frame safety checks. Provider model names can be adjusted through environment variables where supported by the code.

## Architecture

```mermaid
flowchart LR
    RSS[RSS sources] --> News[main.py<br/>rank · deduplicate · write]
    AniList[AniList / Jikan] --> News
    News --> Carousel[media_builder.py<br/>1080×1350 carousel]
    Carousel --> Telegram[Telegram]
    Carousel --> Instagram[Instagram carousel]

    YouTube[Official YouTube channels] --> Trailers[trailers.py<br/>subtitles · safety · encode]
    VideoAI[video_ai.py<br/>Gemini video AI] --> Trailers
    Trailers --> Telegram
    Trailers --> Reel[Instagram Reel<br/>1080×1920]
```

## Tech stack

- **Language:** Python 3.11
- **Automation:** GitHub Actions
- **News ingestion:** RSS with `feedparser`, article extraction with Beautiful Soup
- **Anime data:** AniList GraphQL API and Jikan API
- **AI:** Groq, OpenRouter, and Gemini through provider APIs
- **Media:** Pillow for carousel and Reel overlays; FFmpeg for subtitle burning and video encoding; yt-dlp for trailer retrieval
- **Publishing:** Telegram Bot API and Instagram Graph API

## Project structure

```text
AniScoop/
├── main.py                  # News collection, ranking, writing, and publishing
├── trailers.py              # Trailer collection, subtitles, encoding, and publishing
├── video_ai.py              # Gemini-backed AI for the video pipeline
├── media_builder.py         # News carousel rendering
├── preview.html             # Visual preview for carousel design
├── trailer_sources.json     # Official YouTube channels to monitor
├── requirements.txt         # News pipeline dependencies
├── requirements-trailers.txt
├── assets/
│   ├── fonts/               # Arabic fonts
│   └── pictures/            # AniScoop logo
└── .github/workflows/
    └── bot.yml              # Scheduled GitHub Actions workflow
```

## How it runs

AniScoop publishes six times a day at audience peak hours in **Africa/Algiers** time:

| Local time |
|---|
| 09:30 |
| 12:30 |
| 15:30 |
| 18:30 |
| 21:00 |
| 22:45 |

An external cron service triggers the workflow (`workflow_dispatch`) exactly on each slot, because GitHub's built-in scheduler can delay runs by hours. The GitHub schedule in `bot.yml` is a backup that fires 50 minutes after each slot; a guard job skips it when another run already covered the slot, and a concurrency group serialises runs, so the two triggers never publish back to back. If a run publishes nothing, the admin receives one Telegram note with the reason.

Each run executes the news pipeline and then the trailer pipeline. A manual workflow run is also available from the GitHub **Actions** tab, including a dry-run option that renders previews without publishing or saving bot state.

Bot state is restored from and saved to the GitHub Actions cache. Generated slides and Reel media are not committed to this repository.

## Configuration

Configuration is provided through environment variables locally or GitHub Actions secrets in automation. Never commit real values.

### Required for publishing

```env
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHANNEL_ID=
ADMIN_CHAT_ID=
GROQ_API_KEY=
OPENROUTER_API_KEY=
IG_USER_ID=
IG_ACCESS_TOKEN=
```

### Recommended for the video pipeline

```env
GEMINI_API_KEY=
```

Without `GEMINI_API_KEY`, the trailer pipeline falls back to Groq and OpenRouter.

### Optional

```env
CLOUDINARY_CLOUD_NAME=
CLOUDINARY_API_KEY=
CLOUDINARY_API_SECRET=
YT_COOKIES=
```

Cloudinary can host Instagram carousel slides when configured; otherwise, the bot uses temporary external hosting and verifies that the images are publicly reachable as JPEG files before publishing. `YT_COOKIES` is only needed when YouTube access requires authenticated cookies in the runner environment.

Additional tuning variables are read by the code for publishing limits, gaps, time zones, model names, and feature switches. See `main.py`, `trailers.py`, `video_ai.py`, and `.github/workflows/bot.yml` for the current names and defaults.

## Local usage

Install the dependencies:

```bash
pip install -r requirements.txt -r requirements-trailers.txt
```

The trailer pipeline also requires `ffmpeg` to be installed and available on the system path.

Run a dry run without publishing:

```bash
python main.py --dry-run
python trailers.py --dry-run
```

Run one publishing cycle:

```bash
python main.py
python trailers.py
```

For local runs, provide the configuration variables above through the environment or a local `.env` file that is not committed.

## Notes and limitations

- AniScoop depends on third-party source feeds, platform APIs, AI providers, and media-hosting services; availability and quotas can affect a run.
- Instagram publishing requires public media URLs, so generated carousel slides and Reel files may be hosted temporarily outside GitHub during publication.
- GitHub Actions scheduling can be delayed by the platform, and cached bot state is not a permanent database.
- Content is selected and summarized automatically. Posts include their source, and rumors are labeled as unconfirmed.

## Author

Built by [Aya Zaanouni](https://github.com/aya-zaa).
