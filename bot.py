import asyncio
import json
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import requests
from google import genai
from google.genai import types
from supabase import create_client
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

TG_TOKEN = os.environ["TG_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TMDB_API_KEY = os.environ["TMDB_API_KEY"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_KEY"]

gemini_client = genai.Client(api_key=GEMINI_API_KEY)
sb = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)

SHOP_DOMAINS = (
    "temu.com",
    "wildberries.ru",
    "wb.ru",
    "ozon.ru",
    "aliexpress.",
)

SYSTEM_PROMPT = """
Ты сортировщик личного трекера пары. Проанализируй сообщение и верни ТОЛЬКО валидный JSON без markdown-обёртки:
{
  "category": "movies" | "places" | "wishlist" | "ideas",
  "media_type": "movie" | "tv" | "anime" | "",
  "title": "короткое название",
  "notes": "краткая заметка, цена, трилогия или важные детали",
  "search_query": "короткий запрос для поиска товара на Temu (если wishlist)",
  "is_movie_or_series": true или false,
  "is_watching": true или false
}
Правила:
- movies: фильмы, сериалы, аниме.
- media_type: если аниме — "anime", если сериал — "tv", если фильм — "movie", иначе "".
- places: места, кафе, прогулки, идеи досуга.
- wishlist: товары, одежда, подарки, ссылки и скрины с Temu/WB/Ozon/AliExpress.
- ideas: мысли, рецепты, заметки.
- НЕ включай длинные URL в JSON.
"""


class PingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def run_health_server():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), PingHandler).serve_forever()


def extract_url_and_temu_image(text: str) -> tuple[str, str]:
    match = re.search(r"https?://\S+", text)
    if not match:
        return "", ""

    found_url = match.group(0).rstrip(".,);]")
    image_url = ""
    try:
        qs = parse_qs(urlparse(found_url).query)
        raw_img = unquote((qs.get("top_gallery_url") or [""])[0])
        if raw_img.startswith("https://img.kwcdn.com/"):
            image_url = raw_img
    except Exception:
        pass

    return found_url, image_url


def format_runtime(minutes: int | None) -> str:
    if not minutes or minutes <= 0:
        return ""
    hours, mins = divmod(int(minutes), 60)
    if hours and mins:
        return f"{hours} ч {mins} мин"
    if hours:
        return f"{hours} ч"
    return f"{mins} мин"


def fetch_tmdb_details(title: str, preferred_type: str = "") -> dict:
    empty = {
        "poster": "",
        "year": "",
        "rating": "",
        "overview": "",
        "runtime_info": "",
        "seasons_count": None,
        "episodes_count": None,
        "episode_runtime": "",
        "resolved_type": preferred_type or "movie",
    }
    try:
        r = requests.get(
            "https://api.themoviedb.org/3/search/multi",
            params={"api_key": TMDB_API_KEY, "query": title, "language": "ru-RU"},
            timeout=10,
        )
        results = r.json().get("results") or []
        chosen = None
        for item in results:
            mtype = item.get("media_type")
            if mtype in ("movie", "tv"):
                if preferred_type == "tv" and mtype != "tv":
                    continue
                if preferred_type == "movie" and mtype != "movie":
                    continue
                chosen = item
                break
        if not chosen:
            for item in results:
                if item.get("media_type") in ("movie", "tv"):
                    chosen = item
                    break
        if not chosen:
            return empty

        mtype = chosen.get("media_type")
        media_id = chosen.get("id")
        detail = requests.get(
            f"https://api.themoviedb.org/3/{mtype}/{media_id}",
            params={"api_key": TMDB_API_KEY, "language": "ru-RU"},
            timeout=10,
        ).json()

        poster_path = detail.get("poster_path") or chosen.get("poster_path") or ""
        poster = f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else ""
        date_str = detail.get("release_date") or detail.get("first_air_date") or ""
        year = date_str[:4]
        vote = detail.get("vote_average") or chosen.get("vote_average")
        rating = f"{vote:.1f}" if isinstance(vote, (int, float)) and vote > 0 else ""
        overview = (detail.get("overview") or chosen.get("overview") or "").strip()

        runtime_info = ""
        seasons_count = None
        episodes_count = None
        episode_runtime = ""

        if mtype == "movie":
            runtime_info = format_runtime(detail.get("runtime"))
        else:
            seasons_count = detail.get("number_of_seasons")
            episodes_count = detail.get("number_of_episodes")
            ep_times = detail.get("episode_run_time") or []
            avg_ep = ep_times[0] if ep_times else None
            episode_runtime = format_runtime(avg_ep)
            parts = []
            if seasons_count:
                parts.append(f"{seasons_count} с.")
            if episodes_count:
                parts.append(f"{episodes_count} сер.")
            if episode_runtime:
                parts.append(f"~{episode_runtime}/сер.")
            runtime_info = " · ".join(parts)

        resolved_type = "anime" if preferred_type == "anime" else mtype
        return {
            "poster": poster,
            "year": year,
            "rating": rating,
            "overview": overview,
            "runtime_info": runtime_info,
            "seasons_count": seasons_count,
            "episodes_count": episodes_count,
            "episode_runtime": episode_runtime,
            "resolved_type": resolved_type,
        }
    except Exception:
        return empty


def classify_with_gemini(text: str, image_bytes: bytes | None, found_url: str) -> dict:
    clean_text = text
    if found_url:
        decoded_slug = unquote(urlparse(found_url).path).replace("-", " ").replace("/", " ")
        clean_text = re.sub(r"https?://\S+", f" [ССЫЛКА: {urlparse(found_url).netloc} {decoded_slug[:180]}] ", text)

    contents = [SYSTEM_PROMPT]
    if image_bytes:
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))
    if clean_text.strip():
        contents.append(f"Сообщение пользователя: {clean_text.strip()}")

    is_shop_link = any(d in found_url.lower() for d in SHOP_DOMAINS) if found_url else False

    try:
        resp = gemini_client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=contents,
        )
        raw = (resp.text or "").strip()
        raw = re.sub(r"^```json\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        parsed = json.loads(raw)
    except Exception:
        parsed = {
            "category": "wishlist" if is_shop_link else "ideas",
            "media_type": "",
            "title": (clean_text or "Новый товар" if is_shop_link else "Скриншот")[:100],
            "notes": "",
            "search_query": "",
            "is_movie_or_series": False,
            "is_watching": False,
        }

    if is_shop_link:
        parsed["category"] = "wishlist"
        parsed["is_movie_or_series"] = False

    return parsed


def upload_screenshot(image_bytes: bytes) -> str:
    path = f"{uuid.uuid4()}.jpg"
    sb.storage.from_("screenshots").upload(
        path,
        image_bytes,
        file_options={"content-type": "image/jpeg"},
    )
    return sb.storage.from_("screenshots").get_public_url(path)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Кидай сюда текст, ссылку или скрин — я сам разложу по вкладкам на сайте:\n"
        "• Кино / Сериалы / Аниме (подтяну постер, описание, хронометраж и сезоны)\n"
        "• Куда сходить / Досуг\n"
        "• Вишлист / Подарки\n"
        "• Идеи и мысли"
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return

    text = msg.caption or msg.text or ""
    found_url, temu_img_url = extract_url_and_temu_image(text)

    image_bytes = None
    image_url = temu_img_url

    if msg.photo:
        tg_file = await msg.photo[-1].get_file()
        image_bytes = bytes(await tg_file.download_as_bytearray())
        image_url = upload_screenshot(image_bytes)

    parsed = classify_with_gemini(text, image_bytes, found_url)
    category = parsed.get("category", "ideas")
    if category not in ("movies", "places", "wishlist", "ideas"):
        category = "ideas"

    title = (parsed.get("title") or text or "Без названия")[:140]
    notes = (parsed.get("notes") or "")[:600]
    search_query = (parsed.get("search_query") or title).strip()
    is_watching = bool(parsed.get("is_watching"))
    preferred_type = (parsed.get("media_type") or "").strip()

    year, rating, overview, runtime_info, episode_runtime = "", "", "", "", ""
    seasons_count, episodes_count = None, None
    media_type = preferred_type

    if category == "movies" or parsed.get("is_movie_or_series"):
        info = fetch_tmdb_details(title, preferred_type=preferred_type)
        if info["poster"]:
            image_url = info["poster"]
        year = info["year"]
        rating = info["rating"]
        overview = info["overview"]
        runtime_info = info["runtime_info"]
        seasons_count = info["seasons_count"]
        episodes_count = info["episodes_count"]
        episode_runtime = info["episode_runtime"]
        media_type = info["resolved_type"]

    user_name = msg.from_user.first_name if msg.from_user else "partner"

    sb.table("items").insert({
        "category": category,
        "media_type": media_type,
        "title": title,
        "notes": notes,
        "overview": overview,
        "runtime_info": runtime_info,
        "seasons_count": seasons_count,
        "episodes_count": episodes_count,
        "episode_runtime": episode_runtime,
        "image_url": image_url,
        "external_url": found_url,
        "search_query": search_query,
        "rating": rating,
        "year": year,
        "added_by": user_name,
        "is_watching": is_watching,
        "progress_text": "",
        "is_done": False,
    }).execute()

    labels = {
        "movies": "Кино / Сериалы / Аниме",
        "places": "Куда сходить / Досуг",
        "wishlist": "Вишлист / Подарки",
        "ideas": "Идеи и мысли",
    }
    await msg.reply_text(f"Добавил в «{labels[category]}»: {title}")


def main():
    threading.Thread(target=run_health_server, daemon=True).start()
    asyncio.set_event_loop(asyncio.new_event_loop())

    app = Application.builder().token(TG_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, handle_message))
    app.run_polling()


if __name__ == "__main__":
    main()
