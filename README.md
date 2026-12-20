# 🎌 AniScoop — Automated Anime News Bot

**AniScoop** is a 24/7 automated anime news publishing bot that fetches, analyzes, queues, and cross-posts updates to **Telegram** and **Instagram** with smart priority-based scheduling — running entirely in the cloud for free via **GitHub Actions**.

---

## ✨ Key Features

* **Cross-Platform Publishing:** Automatically publishes news updates to both a **Telegram Channel** (Telegram Bot API) and **Instagram** (Meta Graph API), with independent success/failure tracking (`tg_published` & `ig_published`).
* **AI-Powered Content & Safety:** Uses **Groq AI** to summarize articles strictly from source text, detect duplicates, classify status (`رسمي`, `إشاعة / غير رسمي`, `تأكيد / تحديث`), flag breaking news (`is_urgent`), and filter images for family-friendly safety.
* **Smart Priority Scheduling & Daily Cap:**
* **Daily Cap:** Limits autonomous channel publishing to a maximum of **2 posts per day**.
* **Urgent News:** Short publishing interval (3-minute gap) for breaking announcements detected by AI.
* **Normal News:** Balanced publishing interval (90-minute gap) to keep feeds clean and avoid spam.


* **Manual-Drafting Workflow:** Excess or queued updates during waiting periods are sent directly to the admin chat (`ADMIN_CHAT_ID`) for manual review/scheduling and automatically removed from the auto-publish queue so they are never double-posted. Admin drafts are tracked separately from published channel posts.
* **High Reliability & Retry Logic:** Posts are removed from `anime_queue.json` **only after** confirmed delivery to Telegram. Failed sends stay queued with up to **3 automatic retries** (`MAX_RETRIES = 3`) before being marked as `failed`, backed by structured Python `logging`.
* **Persistent State Tracking:** Uses JSON files (`anime_history.json` & `anime_queue.json`) to prevent duplicate posts, preserve source excerpts, and manage the publishing queue.
* **Cloud-Native & Serverless:** Automated execution via **GitHub Actions** every 10 minutes — no local server or paid hosting required.
* **Secure Secret Management:** All API keys and tokens are protected using `.env` locally (ignored via `.gitignore`) and **GitHub Secrets** in production.

---

## 🛠️ Tech Stack

* **Language:** Python 3.11
* **APIs & Integrations:**
* Telegram Bot API
* Meta Graph API (Instagram)
* Groq AI (Text & Vision models)
* Jikan API (MyAnimeList fallback images)


* **Automation & CI/CD:** GitHub Actions
* **Data Storage:** JSON (state, history & queue persistence)

---

## ⚙️ How It Works

1. **GitHub Actions** triggers the bot every 10 minutes (defined in `.github/workflows/bot.yml`).
2. `main.py` runs in single-cycle mode (`RUN_ONCE=true`), fetches the latest anime news from RSS feeds, extracts article content, and analyzes each item via Groq AI before adding valid entries to `anime_queue.json`.
3. The smart scheduler checks the daily cap (**2 posts/day**), elapsed time since the last **published** post, and priority (**Urgent** vs. **Normal**):
* If due and under the daily cap, it publishes to Telegram and Instagram (removing from queue only after confirmed delivery).
* If waiting or at the daily cap, it sends a draft to the admin chat (`ADMIN_CHAT_ID`) and removes it from the auto-publish queue.


4. Published items, skipped items, and admin drafts are logged in `anime_history.json` and automatically committed back to the repository.

---

## 🚀 Local Setup

1. **Clone the repository:**
```bash
git clone https://github.com/aya-zaa/AniScoop.git
cd AniScoop

```


2. **Install dependencies:**
```bash
pip install -r requirements.txt

```


3. **Configure environment variables:**
Create a `.env` file in the root directory and add your credentials:
```env
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_CHANNEL_ID=your_channel_id
ADMIN_CHAT_ID=your_admin_chat_id
GROQ_API_KEY=your_groq_api_key
IG_USER_ID=your_instagram_user_id
IG_ACCESS_TOKEN=your_instagram_access_token

```


4. **Run locally:**
```bash
python main.py

```



---

## 🔐 Deployment (GitHub Actions)

To run the bot automatically 24/7 on GitHub:

1. Go to your repository **Settings → Secrets and variables → Actions**.
2. Add the same environment variables listed above as **Repository secrets**.
3. Go to the **Actions** tab, select **AniScoop Auto Publisher**, and click **Run workflow** to trigger your first run.

---

*Built with Python & Automation by [Aya](https://www.google.com/search?q=https://github.com/aya-zaa).*
