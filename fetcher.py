import os
import re
import time
import feedparser
import requests
from bs4 import BeautifulSoup

WORKER_URL = os.environ["WORKER_URL"].strip().rstrip("/")
INGEST_SECRET = os.environ["INGEST_SECRET"].strip()
DEFAULT_GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()

MAX_DRAFTS_PER_CHANNEL = 3
MAX_TOTAL_DRAFTS = 8

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
}

STOP_WORDS = {
    "the", "and", "for", "with", "that", "this", "from", "your", "have", "will", "about",
    "into", "over", "after", "more", "than", "says", "said", "could", "would", "just",
    "new", "how", "why", "what", "when", "where", "are", "was", "were", "has", "its", "can",
}

MODEL_CACHE = {}


def load_channels_config():
    resp = requests.get(
        f"{WORKER_URL}/fetcher-config",
        headers={"X-Secret-Key": INGEST_SECRET},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("channels", [])


def title_keywords(title):
    words = re.findall(r"[a-zA-Z0-9\u0600-\u06FF]{3,}", (title or "").lower())
    return {w for w in words if w not in STOP_WORDS}


def is_similar_topic(new_title, seen_keyword_sets):
    kw = title_keywords(new_title)
    if len(kw) < 3:
        return False
    for prev in seen_keyword_sets:
        if not prev:
            continue
        inter = len(kw & prev)
        union = len(kw | prev)
        if union > 0 and (inter / union) >= 0.42:
            return True
    return False


def get_candidate_models(api_key):
    if api_key in MODEL_CACHE:
        return list(MODEL_CACHE[api_key])

    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
    resp = requests.get(url, timeout=20)
    resp.raise_for_status()
    models = resp.json().get("models", [])

    blocked = ("image", "tts", "audio", "embedding", "robotics", "computer-use", "deep-research", "veo", "lyria", "transcribe", "nano-banana")
    valid = []
    for m in models:
        name = m.get("name", "").replace("models/", "")
        if "generateContent" in m.get("supportedGenerationMethods", []) and "gemini" in name:
            if not any(w in name.lower() for w in blocked):
                valid.append(name)

    preferred = ["gemini-flash-lite-latest", "gemini-flash-latest", "gemini-omni-1.2-flash", "gemini-omni-1.1-flash"]
    ordered = [m for m in preferred if m in valid]
    for m in sorted(valid, reverse=True):
        if m not in ordered and "flash" in m:
            ordered.append(m)
    for m in sorted(valid, reverse=True):
        if m not in ordered:
            ordered.append(m)

    MODEL_CACHE[api_key] = ordered[:4]
    return list(MODEL_CACHE[api_key])


def clean_html(raw_html):
    text = raw_html or ""
    if "<" not in text:
        return text.strip()
    return BeautifulSoup(text, "html.parser").get_text(" ", strip=True)


def sanitize_telegram_html(text):
    text = re.sub(r"\*\*(.*?)\*\*", r"<b>\1</b>", text or "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</?p>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"```html\n?|```", "", text, flags=re.IGNORECASE)
    return text.strip()


def extract_rss_image(entry, article_url):
    if "media_content" in entry and entry.media_content:
        u = entry.media_content[0].get("url")
        if u:
            return u
    if "media_thumbnail" in entry and entry.media_thumbnail:
        u = entry.media_thumbnail[0].get("url")
        if u:
            return u
    for enc in entry.get("enclosures", []):
        if enc.get("type", "").startswith("image") and enc.get("href"):
            return enc["href"]
    try:
        r = requests.get(article_url, headers=HEADERS, timeout=10)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            og = soup.find("meta", property="og:image")
            if og and og.get("content"):
                return og["content"]
            tw = soup.find("meta", attrs={"name": "twitter:image"})
            if tw and tw.get("content"):
                return tw["content"]
    except Exception:
        pass
    return ""


def fetch_rss_items(src, limit=2):
    items = []
    try:
        feed = feedparser.parse(src["url"])
        for entry in feed.entries[:limit]:
            link = entry.get("link", "").strip()
            title = entry.get("title", "").strip()
            summary = clean_html(entry.get("summary") or entry.get("description", ""))
            if link and title:
                items.append({
                    "source_type": "rss", "category": src.get("category", "news"),
                    "source_name": src["name"], "source_url": link, "title": title,
                    "summary": summary, "entry": entry, "media_type": "none", "media_url": "",
                })
    except Exception as e:
        print(f"RSS error ({src['name']}): {e}")
    return items


def fetch_youtube_items(src, limit=2):
    items = []
    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={src['url']}"
    try:
        feed = feedparser.parse(rss_url)
        for entry in feed.entries[:limit]:
            link = entry.get("link", "").strip()
            title = entry.get("title", "").strip()
            vid = entry.get("yt_videoid", "").strip()
            summary = clean_html(entry.get("summary", ""))
            if not link or not title:
                continue
            thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else ""
            items.append({
                "source_type": "youtube", "category": src.get("category", "news"),
                "source_name": src["name"], "source_url": link, "title": title,
                "summary": f"{summary}\nلینک ویدیو: {link}",
                "media_type": "photo" if thumb else "none", "media_url": thumb,
            })
    except Exception as e:
        print(f"YouTube error ({src['name']}): {e}")
    return items


def fetch_telegram_items(src, limit=3):
    items = []
    username = src["url"].lstrip("@").strip()
    if not username:
        return items
    try:
        r = requests.get(f"https://t.me/s/{username}", headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return items
        soup = BeautifulSoup(r.text, "html.parser")
        for wrap in reversed(soup.select(".tgme_widget_message_wrap")[-8:]):
            if len(items) >= limit:
                break
            date_a = wrap.select_one("a.tgme_widget_message_date")
            text_div = wrap.select_one(".tgme_widget_message_text")
            if not date_a or not text_div:
                continue
            msg_url = date_a.get("href", "").strip()
            text = text_div.get_text("\n", strip=True)
            if not msg_url or len(text) < 60:
                continue
            if any(ad in text for ad in ("تبلیغ", "فروش سازمانی", "تخفیف ویژه", "شماره تماس", "سفارش آنلاین")):
                continue
            media_type, media_url = "none", ""
            vtag = wrap.select_one("video[src]")
            pa = wrap.select_one("a.tgme_widget_message_photo_wrap")
            if vtag and vtag.get("src"):
                media_type, media_url = "video", vtag["src"]
            elif pa and pa.get("style"):
                m = re.search(r"url\(['\"]?(.*?)['\"]?\)", pa["style"])
                if m:
                    media_type, media_url = "photo", m.group(1)
            items.append({
                "source_type": "telegram", "category": src.get("category", "news"),
                "source_name": f"Telegram @{username}", "source_url": msg_url,
                "title": text.split("\n")[0][:120], "summary": text,
                "media_type": media_type, "media_url": media_url,
            })
    except Exception as e:
        print(f"Telegram error (@{username}): {e}")
    return items


def get_existing_urls(urls, channel_id):
    existing = set()
    for i in range(0, len(urls), 40):
        resp = requests.post(
            f"{WORKER_URL}/check-urls",
            headers={"X-Secret-Key": INGEST_SECRET},
            json={"urls": urls[i:i+40], "channel_id": channel_id},
            timeout=20,
        )
        resp.raise_for_status()
        existing.update(resp.json().get("existing", []))
    return existing


def translate_with_gemini(item, niche_prompt, api_key, active_models):
    mode_hint = (
        "این یک مطلب آموزشی/ترفند است؛ مراحلش را خیلی کاربردی، شفاف و قابل اجرا بنویس."
        if item.get("category") == "tip"
        else "این یک خبر/مقاله است؛ با لحنی صمیمی، زنده و کاملاً انسانی بازنویسی کن."
    )
    yt_hint = f'قبل از هشتگ‌ها لینک ویدیو را بگذار: <a href="{item["source_url"]}">🎬 تماشای ویدیو در یوتیوب</a>' if item["source_type"] == "youtube" else ""

    prompt = f"""تو ادمین واقعی و خوش‌ذوق یک کانال تلگرامی فارسی با موضوع و لحن زیر هستی:
«{niche_prompt}»

ابتدا ارتباط و جذابیت این مطلب را برای مخاطب همین کانال بسنج:
- اگر تبلیغاتی، بی‌ربط به موضوع کانال، قانون محلی، یا کم‌ارزش است، فقط کلمه SKIP بنویس و هیچ چیز دیگری ننویس.
- در غیر این صورت آن را به فارسی طبیعی، جذاب و انسانی از نو بنویس.
{mode_hint}
قوانین:
1. خط اول: تیتر کنجکاوکننده داخل <b>تیتر</b> با یک ایموجی قوی و مرتبط.
2. بدنه: بولت‌پوینت‌های کوتاه ایموجی‌دار (🔸، 🔹، ✅) و نکته کلیدی داخل <blockquote>...</blockquote>.
3. کل متن حتماً زیر 700 کاراکتر باشد. فقط تگ‌های <b>، <i>، <blockquote> و <a> مجازند (بدون ** یا #).
4. {yt_hint}
5. آیدی هیچ کانالی ننویس؛ در خط آخر ۲ تا ۳ هشتگ مرتبط با موضوع کانال بگذار.

منبع: {item['source_name']}
عنوان: {item['title']}
خلاصه: {item['summary'][:1600]}"""

    last_err = None
    for model_name in list(active_models):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        try:
            resp = requests.post(url, json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.78}}, timeout=45)
            if resp.status_code == 429:
                active_models.remove(model_name)
                last_err = f"429 on {model_name}"
                continue
            if resp.status_code in (500, 502, 503, 504) or not resp.ok:
                last_err = f"{resp.status_code} on {model_name}"
                continue
            return sanitize_telegram_html(resp.json()["candidates"][0]["content"]["parts"][0]["text"])
        except Exception as e:
            last_err = str(e)
    raise RuntimeError(f"All models failed: {last_err}")


def send_draft_to_worker(item, caption, channel_id):
    resp = requests.post(
        f"{WORKER_URL}/ingest",
        headers={"X-Secret-Key": INGEST_SECRET},
        json={
            "channel_id": channel_id,
            "source_url": item["source_url"], "source_name": item["source_name"],
            "original_title": item["title"], "original_summary": item["summary"][:2000],
            "caption": caption, "media_type": item["media_type"], "media_url": item["media_url"],
        },
        timeout=25,
    )
    resp.raise_for_status()
    return resp.json()


def interleave_buckets(buckets):
    out = []
    mx = max((len(b) for b in buckets), default=0)
    for i in range(mx):
        for b in buckets:
            if i < len(b):
                out.append(b[i])
    return out


def main():
    channels = load_channels_config()
    print(f"Loaded {len(channels)} active channels with sources.")
    total_sent = 0

    for ch in channels:
        if total_sent >= MAX_TOTAL_DRAFTS:
            break

        chat_id = ch["chat_id"]
        title = ch["title"]
        niche = ch["niche_prompt"]
        api_key = ch.get("gemini_api_key") or DEFAULT_GEMINI_API_KEY
        sources = ch.get("sources", [])
        seen_kw = [title_keywords(t) for t in ch.get("recent_titles", [])]

        print(f"\n=== Processing channel: {title} ({len(sources)} sources) ===")
        try:
            active_models = get_candidate_models(api_key)
        except Exception as e:
            print(f"Failed loading Gemini models for {title}: {e}")
            continue

        buckets = []
        for s in sources:
            if s["type"] == "rss":
                buckets.append(fetch_rss_items(s, limit=2))
            elif s["type"] == "youtube":
                buckets.append(fetch_youtube_items(s, limit=2))
            elif s["type"] == "telegram":
                buckets.append(fetch_telegram_items(s, limit=3))

        candidates = interleave_buckets(buckets)
        if not candidates:
            continue

        existing_urls = get_existing_urls(list({c["source_url"] for c in candidates}), chat_id)
        fresh = [c for c in candidates if c["source_url"] not in existing_urls]
        print(f"[{title}] Candidates: {len(candidates)} | New: {len(fresh)}")

        ch_sent, ch_errors = 0, 0
        for item in fresh:
            if ch_sent >= MAX_DRAFTS_PER_CHANNEL or total_sent >= MAX_TOTAL_DRAFTS:
                break
            if not active_models or ch_errors >= 3:
                break
            if is_similar_topic(item["title"], seen_kw):
                print(f"Skipped duplicate topic: {item['title'][:55]}")
                continue

            try:
                caption = translate_with_gemini(item, niche, api_key, active_models)
                if caption.upper().strip().startswith("SKIP"):
                    print(f"Skipped low-relevance: {item['title'][:55]}")
                    time.sleep(2)
                    continue

                if item["source_type"] == "rss":
                    img = extract_rss_image(item["entry"], item["source_url"])
                    if img:
                        item["media_type"], item["media_url"] = "photo", img

                res = send_draft_to_worker(item, caption, chat_id)
                if res.get("ok") and not res.get("skipped"):
                    ch_sent += 1
                    total_sent += 1
                    ch_errors = 0
                    seen_kw.append(title_keywords(item["title"]))
                    print(f"[{title}] Sent #{res.get('id')} ({res.get('status')}) [{ch_sent}/{MAX_DRAFTS_PER_CHANNEL}]")
                    time.sleep(4)
            except Exception as e:
                ch_errors += 1
                print(f"[{title}] Error ({item['source_url']}): {e}")

    print(f"\nRun finished. Total drafts sent across all channels: {total_sent}")


if __name__ == "__main__":
    main()
