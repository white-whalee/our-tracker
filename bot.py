import asyncio
import json
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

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

SYSTEM_PROMPT = """
Ты сортировщик личного трекера пары. Проанализируй сообщение (текст, ссылку, скриншот) и верни ТОЛЬКО валидный JSON без markdown-обёртки:
{
  "category": "movies" | "places" | "wishlist" | "ideas",
  "title": "короткое название",
  "notes": "краткое описание, цена или важные детали",
  "external_url": "ссылка из сообщения, если есть, иначе пустая строка",
  "search_query": "запрос для поиска товара на Temu (если wishlist и нет прямой ссылки)",
  "is_movie_or_series": true или false
}
Правила:
- movies: фильмы, сериалы, аниме.
- places: места, кафе, прогулки, идеи досуга.
- wishlist: товары, одежда, подарки, скрины с Temu/WB/Ozon.
- ideas: мысли, рецепты, заметки.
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


def fetch_tmdb_poster(title: str) -> tuple[str, str, str]:
    try:
        r = requests.get(
            "https://api.themoviedb.org/3/search/multi",
            params={"api_key": TMDB_API_KEY, "query": title, "language": "ru-RU"},
            timeout=10,
        )
        results = r.json().get("results") or []
        for item in results:
            if item.get("media_type") in ("movie", "tv") and item.get("poster_path"):
                poster = "https://image.tmdb.org/t/p/w500" + item["poster_path"]
                date_str = item.get("release_date") or item.get("first_air_date") or ""
                year = date_str[:4]
                vote = item.get("vote_average")
                rating = f"{vote:.1f}" if isinstance(vote, (int, float)) and vote > 0 else ""
                return poster, year, rating
    except Exception:
        pass
    return "", "", ""


def classify_with_gemini(text: str, image_bytes: bytes | None) -> dict:
    contents = [SYSTEM_PROMPT]
    if image_bytes:
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))
    if text:
        contents.append(f"Сообщение пользователя: {text}")

    resp = gemini_client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=contents,
    )
    raw = (resp.text or "").strip()
    raw = re.sub(r"^```json\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
    try:
        return json.loads(raw)
    except Exception:
        return {
            "category": "ideas",
            "title": (text or "Скриншот")[:80],
            "notes": raw[:300],
            "external_url": "",
            "search_query": "",
            "is_movie_or_series": False,
        }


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
        "• Кино / Сериалы / Аниме (подтяну постер)\n"
        "• Куда сходить / Досуг\n"
        "• Вишлист / Подарки (сохраню ссылку или сделаю поиск на Temu)\n"
        "• Идеи и мысли"
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return

    text = msg.caption or msg.text or ""
    image_bytes = None
    image_url = ""

    if msg.photo:
        tg_file = await msg.photo[-1].get_file()
        image_bytes = bytes(await tg_file.download_as_bytearray())
        image_url = upload_screenshot(image_bytes)

    parsed = classify_with_gemini(text, image_bytes)
    category = parsed.get("category", "ideas")
    if category not in ("movies", "places", "wishlist", "ideas"):
        category = "ideas"

    title = (parsed.get("title") or text or "Без названия")[:140]
    notes = (parsed.get("notes") or "")[:600]
    external_url = (parsed.get("external_url") or "").strip()
    search_query = (parsed.get("search_query") or title).strip()

    year, rating = "", ""
    if category == "movies" or parsed.get("is_movie_or_series"):
        poster, year, rating = fetch_tmdb_poster(title)
        if poster:
            image_url = poster

    user_name = msg.from_user.first_name if msg.from_user else "partner"

    sb.table("items").insert({
        "category": category,
        "title": title,
        "notes": notes,
        "image_url": image_url,
        "external_url": external_url,
        "search_query": search_query,
        "rating": rating,
        "year": year,
        "added_by": user_name,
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
