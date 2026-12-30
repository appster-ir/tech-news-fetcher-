import os
import re
import time
import feedparser
import requests
from bs4 import BeautifulSoup

WORKER_URL = os.environ["WORKER_URL"].strip().rstrip("/")
INGEST_SECRET = os.environ["INGEST_SECRET"].strip()
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()

# حداکثر تعداد پیش‌نویس در هر بار اجرا
MAX_DRAFTS_PER_RUN = 4

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
}

# 1. سایت‌های معتبر خبری (RSS)
RSS_FEEDS = [
    {"name": "The Decoder (AI)", "url": "https://the-decoder.com/feed/"},
    {"name": "TechCrunch AI", "url": "https://techcrunch.com/category/artificial-intelligence/feed/"},
    {"name": "GSMArena", "url": "https://www.gsmarena.com/rss-news-reviews.php3"},
    {"name": "9to5Mac", "url": "https://9to5mac.com/feed/"},
    {"name": "Android Authority", "url": "https://www.androidauthority.com/feed/"},
    {"name": "Tom's Hardware", "url": "https://www.tomshardware.com/feeds/all"},
    {"name": "VideoCardz", "url": "https://videocardz.com/rss-feed"},
    {"name": "The Verge", "url": "https://www.theverge.com/rss/index.xml"},
]

# 2. کانال‌های یوتیوب
YOUTUBE_CHANNELS = [
    {"name": "TechLinked (YouTube)", "channel_id": "UCeeFfhMcJa1kjtfZAGskOCA"},
    {"name": "MKBHD (YouTube)", "channel_id": "UCBJycsmduvYEL83R_U4JriQ"},
    {"name": "Dave2D (YouTube)", "channel_id": "UCVYamHliCI9rw1tHR1xbkfw"},
    {"name": "Mrwhosetheboss (YouTube)", "channel_id": "UCMiJRAwDNSNzuYeN2uWa0pA"},
]

# 3. کانال‌های عمومی تلگرام (آیدی بدون @ را اینجا اضافه کنید)
TELEGRAM_CHANNELS = [
    "durov",
]


def get_candidate_models():
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    resp = requests.get(url, timeout=20)
    resp.raise_for_status()
    models = resp.json().get("models", [])

    blocked_words = (
        "image", "tts", "audio", "embedding", "robotics",
        "computer-use", "deep-research", "veo", "lyria",
        "transcribe", "nano-banana",
    )
    valid = []
    for m in models:
        name = m.get("name", "").replace("models/", "")
        methods = m.get("supportedGenerationMethods", [])
        if "generateContent" in methods and "gemini" in name:
            if not any(w in name.lower() for w in blocked_words):
                valid.append(name)

    # اولویت با مدل سریع و کم‌ترافیک flash-lite و بعد بقیه مدل‌های flash
    preferred = [
        "gemini-flash-lite-latest",
        "gemini-flash-latest",
        "gemini-omni-1.2-flash",
        "gemini-omni-1.1-flash",
    ]
    ordered = [m for m in preferred if m in valid]
    for m in sorted(valid, reverse=True):
        if m not in ordered and "flash" in m:
            ordered.append(m)
    for m in sorted(valid, reverse=True):
        if m not in ordered:
            ordered.append(m)

    print("Candidate Gemini models:", ordered[:6])
    if not ordered:
        raise RuntimeError("No active Gemini text model found.")
    return ordered[:4]


def clean_html(raw_html):
    text = raw_html or ""
    if "<" not in text:
        return text.strip()
    return BeautifulSoup(text, "html.parser").get_text(" ", strip=True)


def extract_rss_image(entry, article_url):
    if "media_content" in entry and entry.media_content:
        url = entry.media_content[0].get("url")
        if url:
            return url
    if "media_thumbnail" in entry and entry.media_thumbnail:
        url = entry.media_thumbnail[0].get("url")
        if url:
            return url
    for enc in entry.get("enclosures", []):
        if enc.get("type", "").startswith("image") and enc.get("href"):
            return enc["href"]

    try:
        resp = requests.get(article_url, headers=HEADERS, timeout=10)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            og = soup.find("meta", property="og:image")
            if og and og.get("content"):
                return og["content"]
            tw = soup.find("meta", attrs={"name": "twitter:image"})
            if tw and tw.get("content"):
                return tw["content"]
    except Exception as e:
        print(f"Image fetch skipped for {article_url}: {e}")
    return ""


def fetch_rss_items(feed_info, limit=3):
    items = []
    try:
        feed = feedparser.parse(feed_info["url"])
        for entry in feed.entries[:limit]:
            link = entry.get("link", "").strip()
            title = entry.get("title", "").strip()
            summary = clean_html(entry.get("summary") or entry.get("description", ""))
            if not link or not title:
                continue
            items.append({
                "source_type": "rss",
                "source_name": feed_info["name"],
                "source_url": link,
                "title": title,
                "summary": summary,
                "entry": entry,
                "media_type": "none",
                "media_url": "",
            })
    except Exception as e:
        print(f"RSS error ({feed_info['name']}): {e}")
    return items


def fetch_youtube_items(ch_info, limit=2):
    items = []
    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={ch_info['channel_id']}"
    try:
        feed = feedparser.parse(rss_url)
        for entry in feed.entries[:limit]:
            link = entry.get("link", "").strip()
            title = entry.get("title", "").strip()
            video_id = entry.get("yt_videoid", "").strip()
            summary = clean_html(entry.get("summary", ""))
            if not link or not title:
                continue

            thumb = ""
            if video_id:
                maxres = f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
                hq = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                try:
                    r = requests.head(maxres, timeout=5)
                    thumb = maxres if r.status_code == 200 else hq
                except Exception:
                    thumb = hq

            items.append({
                "source_type": "youtube",
                "source_name": ch_info["name"],
                "source_url": link,
                "title": title,
                "summary": f"{summary}\nلینک ویدیو: {link}",
                "media_type": "photo" if thumb else "none",
                "media_url": thumb,
            })
    except Exception as e:
        print(f"YouTube error ({ch_info['name']}): {e}")
    return items


def fetch_telegram_items(username, limit=3):
    items = []
    username = username.lstrip("@").strip()
    if not username:
        return items

    url = f"https://t.me/s/{username}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return items

        soup = BeautifulSoup(resp.text, "html.parser")
        wraps = soup.select(".tgme_widget_message_wrap")

        for wrap in reversed(wraps[-8:]):
            if len(items) >= limit:
                break

            date_a = wrap.select_one("a.tgme_widget_message_date")
            text_div = wrap.select_one(".tgme_widget_message_text")
            if not date_a or not text_div:
                continue

            msg_url = date_a.get("href", "").strip()
            text = text_div.get_text("\n", strip=True)
            if not msg_url or len(text) < 40:
                continue

            media_type = "none"
            media_url = ""

            video_tag = wrap.select_one("video[src]")
            photo_a = wrap.select_one("a.tgme_widget_message_photo_wrap")
            if video_tag and video_tag.get("src"):
                media_type = "video"
                media_url = video_tag["src"]
            elif photo_a and photo_a.get("style"):
                m = re.search(r"url\(['\"]?(.*?)['\"]?\)", photo_a["style"])
                if m:
                    media_type = "photo"
                    media_url = m.group(1)

            first_line = text.split("\n")[0][:120]
            items.append({
                "source_type": "telegram",
                "source_name": f"Telegram @{username}",
                "source_url": msg_url,
                "title": first_line,
                "summary": text,
                "media_type": media_type,
                "media_url": media_url,
            })
    except Exception as e:
        print(f"Telegram scrape error (@{username}): {e}")
    return items


def get_existing_urls(urls):
    existing = set()
    for i in range(0, len(urls), 40):
        chunk = urls[i : i + 40]
        resp = requests.post(
            f"{WORKER_URL}/check-urls",
            headers={"X-Secret-Key": INGEST_SECRET},
            json={"urls": chunk},
            timeout=20,
        )
        resp.raise_for_status()
        existing.update(resp.json().get("existing", []))
    return existing


def translate_with_gemini(item, active_models):
    extra_hint = ""
    if item["source_type"] == "youtube":
        extra_hint = f"در انتهای متن قبل از هشتگ‌ها، لینک ویدیوی یوتیوب را به شکل <a href=\"{item['source_url']}\">مشاهده ویدیو در یوتیوب</a> اضافه کن."

    prompt = f"""تو سردبیر حرفه‌ای یک کانال تلگرامی فارسی در حوزه تکنولوژی، هوش مصنوعی، موبایل، لپ‌تاپ و سخت‌افزار هستی.
مطلب زیر را از منبع {item['source_name']} به فارسی بسیار روان، طبیعی و جذاب بازنویسی کن (ترجمه خشک و ماشینی نباشد).

قوانین خروجی:
1. خط اول: یک تیتر کوتاه و جذاب داخل تگ <b>تیتر</b> همراه با یک ایموجی مرتبط.
2. بدنه: ۲ پاراگراف کوتاه یا بولت‌پوینت دقیق و کاربردی (کل خروجی حتماً زیر 780 کاراکتر باشد تا در کپشن عکس/ویدیو جا شود).
3. فقط از تگ‌های HTML مجاز تلگرام یعنی <b>، <i> و <a> استفاده کن. از علامت‌های مارک‌داون (** یا # برای تیتر) اصلاً استفاده نکن.
4. {extra_hint}
5. در خط آخر ۳ هشتگ مرتبط فارسی یا انگلیسی بگذار و هیچ متن اضافه‌ای بیرون از قالب پست ننویس.

عنوان اصلی: {item['title']}
متن/خلاصه اصلی: {item['summary'][:1600]}
"""

    last_err = None
    for model_name in list(active_models):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
        try:
            resp = requests.post(
                url,
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.65},
                },
                timeout=45,
            )
            if resp.status_code == 429:
                print(f"Model {model_name} hit quota (429), switching to next model...")
                if model_name in active_models:
                    active_models.remove(model_name)
                last_err = f"429 on {model_name}"
                continue
            if resp.status_code in (500, 502, 503, 504):
                print(f"Model {model_name} busy ({resp.status_code}), trying next model...")
                last_err = f"{resp.status_code} on {model_name}"
                continue
            if not resp.ok:
                print(f"Gemini API error ({resp.status_code}) on {model_name}: {resp.text[:250]}")
                last_err = f"{resp.status_code} on {model_name}"
                continue

            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            text = re.sub(r"\*\*(.*?)\*\*", r"<b>\1</b>", text)
            print(f"Translated successfully with {model_name}")
            return text
        except requests.exceptions.Timeout:
            print(f"Timeout on {model_name}, trying next model...")
            last_err = f"Timeout on {model_name}"
        except Exception as e:
            print(f"Error on {model_name}: {e}")
            last_err = str(e)

    raise RuntimeError(f"All models failed: {last_err}")


def send_draft_to_worker(item, caption):
    payload = {
        "source_url": item["source_url"],
        "source_name": item["source_name"],
        "original_title": item["title"],
        "original_summary": item["summary"][:2000],
        "caption": caption,
        "media_type": item["media_type"],
        "media_url": item["media_url"],
    }
    resp = requests.post(
        f"{WORKER_URL}/ingest",
        headers={"X-Secret-Key": INGEST_SECRET},
        json=payload,
        timeout=25,
    )
    resp.raise_for_status()
    return resp.json()


def interleave_buckets(buckets):
    result = []
    max_len = max((len(b) for b in buckets), default=0)
    for i in range(max_len):
        for b in buckets:
            if i < len(b):
                result.append(b[i])
    return result


def main():
    active_models = get_candidate_models()

    buckets = []
    for f in RSS_FEEDS:
        buckets.append(fetch_rss_items(f, limit=3))
    for yt in YOUTUBE_CHANNELS:
        buckets.append(fetch_youtube_items(yt, limit=2))
    for tg in TELEGRAM_CHANNELS:
        buckets.append(fetch_telegram_items(tg, limit=3))

    candidates = interleave_buckets(buckets)
    if not candidates:
        print("No items fetched from sources.")
        return

    all_urls = list({c["source_url"] for c in candidates})
    existing_urls = get_existing_urls(all_urls)
    fresh_items = [c for c in candidates if c["source_url"] not in existing_urls]

    print(f"Fetched {len(candidates)} items, {len(fresh_items)} are new.")

    sent = 0
    consecutive_errors = 0

    for item in fresh_items:
        if sent >= MAX_DRAFTS_PER_RUN:
            break
        if not active_models or consecutive_errors >= 4:
            print("Stopping early due to API limits/errors.")
            break

        try:
            if item["source_type"] == "rss":
                img = extract_rss_image(item["entry"], item["source_url"])
                if img:
                    item["media_type"] = "photo"
                    item["media_url"] = img

            print(f"Translating [{item['source_name']}]: {item['title'][:60]}...")
            caption = translate_with_gemini(item, active_models)
            res = send_draft_to_worker(item, caption)
            if res.get("ok") and not res.get("skipped"):
                sent += 1
                consecutive_errors = 0
                print(f"Draft #{res.get('id')} sent to admin PV! ({sent}/{MAX_DRAFTS_PER_RUN})")
                time.sleep(5)
        except Exception as e:
            consecutive_errors += 1
            print(f"Error handling {item['source_url']}: {e}")

    print(f"Run finished. Total drafts sent: {sent}")


if __name__ == "__main__":
    main()
