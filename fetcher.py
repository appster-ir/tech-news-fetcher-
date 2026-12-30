import os
import re
import json
import random
import html
import requests
import feedparser
from bs4 import BeautifulSoup

WORKER_URL = os.environ.get("WORKER_URL", "").strip().rstrip("/")
INGEST_SECRET = os.environ.get("INGEST_SECRET", "").strip()
GLOBAL_GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}
API_HEADERS = {
    "X-Secret-Key": INGEST_SECRET,
    "Content-Type": "application/json",
}

DEFAULT_NICHE = (
    "تکنولوژی، هوش مصنوعی، موبایل، لپ‌تاپ، سخت‌افزار و ترفندهای کاربردی دیجیتال "
    "با لحنی صمیمی، زنده، انسانی و جذاب برای مخاطب ایرانی"
)


def clean_html_text(raw: str) -> str:
    if not raw:
        return ""
    soup = BeautifulSoup(raw, "html.parser")
    text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def sanitize_tg_html(text: str) -> str:
    text = re.sub(r"\*\*(.*?)\*\*", r"<b>\1</b>", text or "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</?p>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"```html\n?|```", "", text)
    return text.strip()


def is_similar_title(title: str, recent_titles: list) -> bool:
    def words(s):
        return set(re.findall(r"[a-zA-Z0-9\u0600-\u06FF]{3,}", (s or "").lower()))

    w1 = words(title)
    if len(w1) < 3:
        return False
    for old in recent_titles:
        w2 = words(old)
        if not w2:
            continue
        overlap = len(w1 & w2) / min(len(w1), len(w2))
        if overlap >= 0.6:
            return True
    return False


def extract_page_media(url: str, is_music: bool = False):
    """استخراج تصویر شاخص (og:image) و در صورت موزیک بودن، لینک MP3 صفحه"""
    image_url = ""
    mp3_url = ""
    try:
        r = requests.get(url, headers=HEADERS, timeout=12)
        if r.status_code != 200:
            return image_url, mp3_url
        page = r.text
        soup = BeautifulSoup(page, "html.parser")
        og_img = soup.find("meta", property="og:image") or soup.find("meta", attrs={"name": "twitter:image"})
        if og_img and og_img.get("content", "").startswith("http"):
            image_url = og_img["content"].strip()

        if is_music:
            mp3s = re.findall(r"https?://[^\s\"'<>]+?\.mp3(?:\?[^\s\"'<>]*)?", page, flags=re.IGNORECASE)
            if mp3s:
                hq = [u for u in mp3s if "320" in u]
                mp3_url = hq[0] if hq else mp3s[0]
    except Exception:
        pass
    return image_url, mp3_url


def fetch_rss_items(src: dict, limit: int = 4) -> list:
    items = []
    try:
        r = requests.get(src["url"], headers=HEADERS, timeout=15)
        feed = feedparser.parse(r.content)
        for entry in feed.entries[:limit]:
            link = (entry.get("link") or "").strip()
            title = clean_html_text(entry.get("title") or "")
            summary = clean_html_text(entry.get("summary") or entry.get("description") or "")
            if not link or not title:
                continue

            img = ""
            if entry.get("media_content"):
                for m in entry.media_content:
                    if m.get("url", "").startswith("http"):
                        img = m["url"]
                        break
            if not img and entry.get("media_thumbnail"):
                img = entry.media_thumbnail[0].get("url", "")
            if not img and entry.get("links"):
                for lk in entry.links:
                    if str(lk.get("type", "")).startswith("image/"):
                        img = lk.get("href", "")
                        break

            items.append({
                "url": link,
                "title": title,
                "summary": summary[:1600],
                "source_name": src["name"],
                "category": src.get("category", "news"),
                "image": img,
            })
    except Exception as e:
        print(f"[RSS ERR] {src['name']}: {e}")
    return items


def fetch_youtube_items(src: dict, limit: int = 3) -> list:
    items = []
    ch_id = src["url"].strip()
    feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={ch_id}"
    try:
        r = requests.get(feed_url, headers=HEADERS, timeout=15)
        feed = feedparser.parse(r.content)
        for entry in feed.entries[:limit]:
            link = (entry.get("link") or "").strip()
            title = clean_html_text(entry.get("title") or "")
            summary = clean_html_text(entry.get("summary") or "")
            vid = entry.get("yt_videoid", "")
            img = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else ""
            if not link or not title:
                continue
            items.append({
                "url": link,
                "title": title,
                "summary": f"ویدیوی جدید از {src['name']}: {title}\n{summary[:1000]}",
                "source_name": f"YouTube • {src['name']}",
                "category": src.get("category", "news"),
                "image": img,
            })
    except Exception as e:
        print(f"[YT ERR] {src['name']}: {e}")
    return items


def fetch_telegram_items(src: dict, limit: int = 4) -> list:
    items = []
    username = src["url"].strip().lstrip("@")
    url = f"https://t.me/s/{username}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return items
        soup = BeautifulSoup(r.text, "html.parser")
        wraps = soup.select(".tgme_widget_message_wrap")[-limit:]
        for w in reversed(wraps):
            msg_el = w.select_one(".tgme_widget_message")
            txt_el = w.select_one(".tgme_widget_message_text")
            if not msg_el or not txt_el:
                continue
            post_path = msg_el.get("data-post", "")
            if not post_path:
                continue
            post_url = f"https://t.me/{post_path}"
            text = txt_el.get_text("\n", strip=True)
            if len(text) < 40:
                continue
            first_line = text.split("\n")[0][:120]
            img = ""
            photo_el = w.select_one(".tgme_widget_message_photo_wrap")
            if photo_el and photo_el.get("style"):
                m = re.search(r"url\(['\"]?(https?://[^'\")]+)['\"]?\)", photo_el["style"])
                if m:
                    img = m.group(1)
            items.append({
                "url": post_url,
                "title": first_line,
                "summary": text[:1600],
                "source_name": f"Telegram • {src['name']}",
                "category": src.get("category", "news"),
                "image": img,
            })
    except Exception as e:
        print(f"[TG ERR] {src['name']}: {e}")
    return items


def call_gemini(prompt: str, api_key: str, temperature: float = 0.8) -> str:
    key = (api_key or "").strip() or GLOBAL_GEMINI_KEY
    if not key:
        raise RuntimeError("GEMINI_API_KEY تنظیم نشده است")

    models = ["gemini-flash-lite-latest", "gemini-flash-latest"]
    last_err = "Gemini error"
    for model in models:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        resp = requests.post(
            endpoint,
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": temperature},
            },
            timeout=30,
        )
        data = resp.json()
        if resp.status_code == 200:
            cands = data.get("candidates") or []
            if cands:
                parts = cands[0].get("content", {}).get("parts", [])
                if parts and parts[0].get("text"):
                    return sanitize_tg_html(parts[0]["text"])
        last_err = data.get("error", {}).get("message", f"HTTP {resp.status_code}")
    raise RuntimeError(last_err)


def build_caption(item: dict, channel: dict):
    ch_type = channel.get("ch_type", "news")
    niche = channel.get("niche_prompt") or DEFAULT_NICHE
    api_key = channel.get("gemini_api_key") or GLOBAL_GEMINI_KEY

    if ch_type == "music":
        prompt = f"""تو ادمین حرفه‌ای یک کانال موزیک تلگرام با سبک «{niche}» هستی.
اطلاعات آهنگ جدید:
عنوان: {item['title']}
توضیح: {item['summary'][:600]}

خروجی را فقط به صورت یک JSON معتبر برگردان:
{{"artist":"English Artist Name","title":"English Song Name","caption":"کپشن کوتاه و شیک فارسی زیر 350 کاراکتر با HTML تلگرام (<b>، <i>، <blockquote>) و ۲ هشتگ، بدون آیدی کانال"}}"""
        try:
            raw = call_gemini(prompt, api_key, 0.7)
            m = re.search(r"\{[\s\S]*\}", raw)
            if m:
                parsed = json.loads(m.group(0))
                return (
                    sanitize_tg_html(parsed.get("caption", "")),
                    parsed.get("artist", "").strip(),
                    parsed.get("title", "").strip(),
                    True,
                )
        except Exception as e:
            print(f"[AI MUSIC FALLBACK] {e}")
        fallback = f"🎵 <b>{html.escape(item['title'])}</b>\n\n{html.escape(item['summary'][:250])}"
        return fallback, "", item["title"][:60], False

    style_hint = "معرفی سینمایی جذاب بدون اسپویل" if ch_type == "movie" else "خبر یا ترفند کوتاه، صمیمی و انسانی"
    prompt = f"""تو ادمین واقعی و خوش‌ذوق یک کانال تلگرامی فارسی با موضوع و لحن زیر هستی:
«{niche}»

مطلب زیر را به شکل یک {style_hint} بنویس:
- خط اول: تیتر کنجکاوکننده داخل <b>...</b> با یک ایموجی مرتبط.
- بدنه: نکات کلیدی کوتاه و خواندنی + جمع‌بندی مهم داخل <blockquote>...</blockquote>.
- زیر 700 کاراکتر، فقط تگ‌های <b>، <i>، <blockquote> و <a>، بدون آیدی کانال و در پایان ۳ هشتگ فارسی.

عنوان منبع: {item['title']}
متن منبع: {item['summary'][:1400]}"""

    try:
        cap = call_gemini(prompt, api_key, 0.85)
        return cap, "", "", True
    except Exception as e:
        print(f"[AI FALLBACK] {e}")
        fallback = f"<b>{html.escape(item['title'])}</b>\n\n{html.escape(item['summary'][:450])}"
        return fallback, "", "", False


def check_existing_urls(urls: list, channel_id: str) -> set:
    if not urls:
        return set()
    try:
        r = requests.post(
            f"{WORKER_URL}/check-urls",
            headers=API_HEADERS,
            json={"urls": urls, "channel_id": channel_id},
            timeout=20,
        )
        if r.status_code == 200:
            return set(r.json().get("existing", []))
    except Exception as e:
        print(f"[CHECK-URLS ERR] {e}")
    return set()


def send_to_ingest(payload: dict) -> bool:
    try:
        r = requests.post(
            f"{WORKER_URL}/ingest",
            headers=API_HEADERS,
            json=payload,
            timeout=30,
        )
        data = r.json()
        if r.status_code == 200 and data.get("ok"):
            if data.get("skipped"):
                print(f"  [SKIPPED] {payload.get('original_title', '')[:60]}")
                return False
            print(f"  [OK] #{data.get('id')} -> {data.get('channel')} ({data.get('status')})")
            return True
        print(f"  [INGEST ERR] {r.status_code}: {data}")
    except Exception as e:
        print(f"  [INGEST EXC] {e}")
    return False


def main():
    if not WORKER_URL or not INGEST_SECRET:
        raise SystemExit("WORKER_URL یا INGEST_SECRET در GitHub Secrets تنظیم نشده است.")

    # پارامتر force=1 ضروری است چون کلودفلر قبل از بیدار کردن گیت‌هاب زمان آخرین اجرا را ثبت کرده است
    cfg_resp = requests.get(f"{WORKER_URL}/fetcher-config?force=1", headers=API_HEADERS, timeout=25)
    if cfg_resp.status_code != 200:
        raise SystemExit(f"خطا در دریافت تنظیمات از کلودفلر: {cfg_resp.status_code} - {cfg_resp.text}")

    cfg = cfg_resp.json()
    if cfg.get("skip"):
        print(f"Skipped by worker: {cfg.get('reason')}")
        return

    max_per_channel = max(1, int(cfg.get("max_drafts_per_channel", 1)))
    channels = cfg.get("channels", [])
    print(f"Loaded {len(channels)} active channel(s) | max_drafts_per_channel={max_per_channel}")

    for ch in channels:
        ch_id = ch["chat_id"]
        ch_type = ch.get("ch_type", "news")
        sources = list(ch.get("sources", []))
        recent_titles = list(ch.get("recent_titles", []))
        if not sources:
            continue

        # چرخش تصادفی منابع تا هر بار فقط از یک سایت تکراری خبر نیاورد
        random.shuffle(sources)
        print(f"\n=== Channel: {ch['title']} ({ch_id}) [{ch_type}] | {len(sources)} sources ===")

        candidates = []
        for src in sources:
            stype = src.get("type", "rss")
            if stype == "rss":
                candidates.extend(fetch_rss_items(src, limit=3))
            elif stype == "youtube":
                candidates.extend(fetch_youtube_items(src, limit=2))
            elif stype == "telegram":
                candidates.extend(fetch_telegram_items(src, limit=3))
            if len(candidates) >= max_per_channel * 8:
                break

        if not candidates:
            print("  No items fetched.")
            continue

        existing = check_existing_urls([c["url"] for c in candidates], ch_id)
        sent_count = 0

        for item in candidates:
            if sent_count >= max_per_channel:
                break
            if item["url"] in existing:
                continue
            if is_similar_title(item["title"], recent_titles):
                continue

            img_url = item.get("image", "")
            mp3_url = ""
            if not img_url or ch_type == "music":
                page_img, page_mp3 = extract_page_media(item["url"], is_music=(ch_type == "music"))
                if not img_url:
                    img_url = page_img
                mp3_url = page_mp3

            caption, artist, track_title, used_ai = build_caption(item, ch)
            src_label = item["source_name"] if used_ai else f"{item['source_name']} (⚠️ بدون AI)"

            media_type = "none"
            media_url = ""
            cover_media_url = ""

            if ch_type == "music" and mp3_url:
                media_type = "audio"
                media_url = mp3_url
                cover_media_url = img_url
            elif img_url:
                media_type = "photo"
                media_url = img_url

            payload = {
                "channel_id": ch_id,
                "source_url": item["url"],
                "source_name": src_label,
                "original_title": item["title"],
                "original_summary": item["summary"],
                "caption": caption,
                "media_type": media_type,
                "media_url": media_url,
                "cover_media_url": cover_media_url,
                "audio_artist": artist,
                "audio_title": track_title,
            }

            if send_to_ingest(payload):
                sent_count += 1
                recent_titles.append(item["title"])
                existing.add(item["url"])

        print(f"=== Done {ch['title']}: {sent_count}/{max_per_channel} sent ===")


if __name__ == "__main__":
    main()
