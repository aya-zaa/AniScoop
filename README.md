````markdown
# 🎌 AniScoop — Automated Anime News Bot

**AniScoop** is a 24/7 automated anime news publishing bot that fetches, queues, and cross-posts updates to **Telegram** and **Instagram** with smart priority-based scheduling — running entirely in the cloud for free via **GitHub Actions**.

---

## ✨ Key Features

- **Cross-Platform Publishing:** Automatically publishes news updates to both a **Telegram Channel** (Telegram Bot API) and **Instagram** (Meta Graph API).
- **Smart Priority Scheduling:**
  - **Urgent News:** Short publishing interval (3-minute gap) for breaking announcements.
  - **Normal News:** Balanced publishing interval (90-minute gap) to keep feeds clean and avoid spam.
- **Manual-Drafting Workflow:** Sends queued content directly to the admin chat during low-activity periods for easy review and manual scheduling.
- **Persistent State Tracking:** Uses JSON files (`anime_history.json` & `anime_queue.json`) to prevent duplicate posts and manage the publishing queue.
- **Cloud-Native & Serverless:** Automated execution via **GitHub Actions** every 10 minutes — no local server or paid hosting required.
- **Secure Secret Management:** All API keys and tokens are protected using `.env` locally (ignored via `.gitignore`) and **GitHub Secrets** in production.

---

## 🛠️ Tech Stack

- **Language:** Python 3.11
- **APIs & Integrations:**
  - Telegram Bot API
  - Meta Graph API (Instagram)
  - Groq AI
- **Automation & CI/CD:** GitHub Actions
- **Data Storage:** JSON (state & queue persistence)

---

## ⚙️ How It Works

1. **GitHub Actions** triggers the bot every 10 minutes (defined in `.github/workflows/bot.yml`).
2. `main.py` runs in single-cycle mode (`RUN_ONCE=true`), fetches the latest anime news, and adds new items to `anime_queue.json`.
3. The smart scheduler checks elapsed time and priority (**Urgent** vs. **Normal**) to decide what to publish to Telegram and Instagram.
4. Published items are logged in `anime_history.json` and automatically committed back to the repository.

---

## 🚀 Local Setup

1. **Clone the repository:**
   ```bash
   git clone [https://github.com/aya-zaa/AniScoop.git](https://github.com/aya-zaa/AniScoop.git)
   cd AniScoop
   ```
````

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
TG_CHAT_ID=your_tg_chat_id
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

_Built with Python & Automation by [Aya](https://www.google.com/search?q=https://github.com/aya-zaa)._

```

```
