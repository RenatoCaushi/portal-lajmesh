# Konfidenciale News – Automated Django News Portal

An Albanian-language news portal built with Django. Editors can publish articles by hand, and an autopilot publishes new articles every 10–15 minutes without anyone at the keyboard.

**Live site:** https://konfidenciale.onrender.com

![Konfidenciale News homepage](docs/homepage.jpg)

## Features

### News portal
- **Articles** with categories (Politikë, Aktualitet, Rajon, Bota, Sport, Lifestyle, Opinion), tags and SEO-friendly slugs
- **Homepage slider** with the latest top stories, plus a paginated "Lajmet e Fundit" (latest news) list
- **Search** across titles and article text, and filtering by category or tag
- **"Më të lexuarat"** (most read): the top 5 articles of the last 7 days, ranked by view count
- **Breaking news bar** ("Lajm i fundit"), managed from the admin
- **Latest YouTube videos**, pulled automatically from the channel's feed
- **Comments** on articles, which staff can delete
- **Premium articles** behind a simple paywall for logged-in users, with sign-up and login
- **Advertising banners** managed from the admin
- **Rich text editor** (CKEditor 5), with automatic embeds for Instagram and Facebook links
- **Photo library**: upload a photo once and reuse it across articles
- **Social sharing**: Open Graph tags with images automatically resized to 1200×630 for Facebook, plus a `sitemap.xml` for search engines

### News autopilot
Every 10–15 minutes the site can publish new stories on its own:

1. It reads the RSS feeds of 16 Albanian and Kosovo news sites.
2. It picks a few new stories from different sources and skips duplicates and stories it has already covered.
3. **Google Gemini** rewrites each story in Albanian with a new title and new wording, keeping the meaning and facts unchanged. Gemini also picks the category.
4. Gemini checks the candidate photos and rejects any with a logo, watermark or text overlay. Only large landscape photos (at least 1000 px wide) are used. If none qualifies, the site uses a freely licensed photo from Wikimedia Commons, credited to its author.
5. The article is published with its photo and category, just like a hand-written one. The original source is stored only in the admin, where it also prevents duplicates.

The autopilot is triggered by an external scheduler (cron-job.org) that calls a token-protected URL. Each run makes at most a few Gemini requests, so it fits within Gemini's free tier.

## Tech stack

| Area | Technology |
|---|---|
| Backend | Python, Django 6.1 |
| Database | PostgreSQL (Neon) in production, SQLite locally |
| Frontend | Django templates, Bootstrap 5, Bootstrap Icons |
| Editor | CKEditor 5 (`django-ckeditor-5`) |
| Media storage | Cloudinary (`django-cloudinary-storage`) |
| Static files | WhiteNoise |
| AI | Google Gemini API (via `requests`), with image input for photo checks |
| Feeds | `feedparser` (news RSS), YouTube channel feed |
| Images | Pillow |
| Hosting | Render (Gunicorn), with cron-job.org as the scheduler |

## Running it locally

Requires Python 3.12 or newer.

```bash
git clone https://github.com/RenatoCaushi/portal-lajmesh.git
cd portal-lajmesh
python -m venv venv
venv\Scripts\activate          # Windows  (macOS/Linux: source venv/bin/activate)
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Then open http://127.0.0.1:8000 for the site and http://127.0.0.1:8000/admin/ for the admin.

> **Careful:** if a `.env` file sets `DATABASE_URL`, the local server connects to that database. If it points at production, everything you do locally changes the live site. Leave `DATABASE_URL` unset to use the local SQLite database.

## Configuration

Settings are read from environment variables: on Render under **Environment**, locally from a `.env` file. Never commit real values.

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Django secret key |
| `RENDER` | Set automatically by Render; turns off debug mode |
| `DATABASE_URL` | PostgreSQL connection string. Without it, the site uses SQLite. |
| `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` | Photo storage |
| `GEMINI_API_KEY` | Google Gemini key for the autopilot (free at aistudio.google.com) |
| `SYNC_TOKEN` | Secret token required by the autopilot trigger URL |
| `GEMINI_MODEL` | *Optional.* Gemini model, default `gemini-flash-lite-latest` |
| `GEMINI_RPD` | *Optional.* Daily Gemini request limit. If not set, the autopilot learns it from Google's quota error (starts at `500`). |
| `AUTOPILOT_MAX_ORE` | *Optional.* Maximum articles per hour, default `10` |
| `AUTOPILOT` | *Optional.* Set to `0` to turn the autopilot off |

To schedule the autopilot, have a scheduler such as cron-job.org call this URL every 10–15 minutes:

```
https://<your-site>/lajme-automatike/rifresko/?token=<SYNC_TOKEN>
```

## Project structure

```
portal_lajmesh/          Django project: settings, URLs, WSGI
lajmet/                  The news app
  models.py              Article, Category, Tag, Media, Comment, Video, Ad, Breaking news
  views.py               Homepage, article page, tags, sign-up/login, sitemap, autopilot trigger
  lajme_automatike.py    The news autopilot (RSS → Gemini → published article)
  youtube.py             Latest videos from the YouTube channel
  templates/             HTML templates
docs/                    README images
```

## Author

**Renato Çaushi**, DTI Full Stack Python Software Developer program, 2026
