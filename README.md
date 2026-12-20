# 🎌 AniScoop — Automated Anime News Bot

---

## 🌟 About AniScoop

**AniScoop** is an autonomous, anime-focused news bot designed to keep Arabic anime communities updated around the clock. It monitors major global anime sources (**Anime News Network** & **Crunchyroll**), uses **Groq AI** to write accurate, hallucination-free Arabic posts, screens every image for family-friendly safety, and publishes smartly to **Telegram** and **Instagram** with zero hosting costs.

---

## ⚡ Key Features

* 📡 **Automated News Gathering:** Monitors global RSS feeds and extracts full article text (skipping low-content items to prevent AI hallucinations).
* 🧠 **AI Editorial Engine (Groq):** Detects duplicates, classifies updates (`رسمي` · `إشاعة / غير رسمي` · `تأكيد / تحديث`), flags breaking stories (`is_urgent`), and crafts clean Arabic posts strictly from the source text.
* 🛡️ **Family-Friendly Vision Filter:** Searches RSS, article pages, and **Jikan API (MyAnimeList)** for candidate visuals, then inspects them via Groq Vision AI before publishing.
* ⏱️ **Smart Priority Scheduling:**
* **Channel Publishing (Open):** Automatically publishes available news to Telegram & Instagram with **no daily cap**, respecting clean gaps:
* **Breaking / Urgent News:** `3-minute` minimum gap (`URGENT_GAP_SECONDS = 180`).
* **Normal News:** `90-minute` minimum gap (`NORMAL_GAP_SECONDS = 5400`).




* 📩 **Admin Draft Workflow (Capped at 2/day):** During waiting periods, sends up to **2 drafts per day** (`MAX_ADMIN_DRAFTS_PER_DAY = 2`) to the admin chat (`ADMIN_CHAT_ID`) for manual review/scheduling. Once delivered, drafts are removed from the auto-publish queue and logged separately so they never affect channel gap timing or get double-posted.
* 🔁 **Fault-Tolerant Delivery:** Queue items are removed **only after** confirmed Telegram delivery. Failed sends stay queued with up to **3 retries** (`MAX_RETRIES = 3`) before being marked `failed`, backed by structured Python `logging`.
* 📊 **Independent Cross-Platform Tracking:** Records `tg_published` and `ig_published` status separately inside `anime_history.json`, along with `source_excerpt` inside `anime_queue.json`.
* ☁️ **Zero-Server Deployment:** Runs automatically every **10 minutes** via **GitHub Actions** (`RUN_ONCE=true`), committing state back to the repo safely.

---

## 🔄 How It Works

1. **Trigger:** GitHub Actions wakes the bot every **10 minutes** (`.github/workflows/bot.yml`).
2. **Collect & Analyze:** `collect_news_to_queue()` pulls unseen articles, extracts full text, runs Groq AI analysis + `is_urgent` detection, selects a safe image, and appends valid items to `anime_queue.json` (`queue_state: "pending"`).
3. **Schedule & Route:** `process_queue()` picks the highest-priority pending item (urgent first, otherwise oldest) and checks the time elapsed since the last **real channel post**:
* **Waiting gap active:** Sends a draft to `ADMIN_CHAT_ID` (if under `2/day`), removes it from the queue, and logs it as `أُرسل للأدمن`.
* **Gap elapsed:** Publishes to **Telegram**, then **Instagram** (if configured), updates `anime_history.json` with independent status flags, and pops the item from `anime_queue.json` only after Telegram succeeds.


4. **Persist:** Updated `anime_history.json` and `anime_queue.json` are committed back to the repository automatically.

---

## 🛠️ Tech Stack

| Layer | Technology |
| --- | --- |
| **Core** | Python 3.11, `asyncio`, `logging` |
| **AI & Safety** | Groq API (Text & Vision models) |
| **Sources & Media** | Feedparser (RSS), BeautifulSoup4, Jikan API (MyAnimeList) |
| **Publishing** | Telegram Bot API, Meta Graph API (Instagram) |
| **Automation & State** | GitHub Actions, JSON persistence |

---

## 🚀 Quick Start (Local)

1. **Clone the repository**
```bash
git clone https://github.com/aya-zaa/AniScoop.git
cd AniScoop

```


2. **Install dependencies**
```bash
pip install -r requirements.txt

```


3. **Configure `.env`**
```env
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_CHANNEL_ID=your_channel_id
ADMIN_CHAT_ID=your_admin_chat_id
GROQ_API_KEY=your_groq_api_key
IG_USER_ID=your_instagram_user_id
IG_ACCESS_TOKEN=your_instagram_access_token

```


4. **Run the bot**
```bash
python main.py

```



---

## 🔐 Deployment (GitHub Actions)

1. Go to **Settings → Secrets and variables → Actions** in your repository.
2. Add the environment variables above as **Repository secrets**.
3. Open the **Actions** tab, choose **AniScoop Auto Publisher**, and click **Run workflow**.

---
