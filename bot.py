import asyncio
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

import httpx
from google import genai
from supabase import create_client, Client
from telegram import ReactionTypeEmoji, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# --- Конфиг ---
TELEGRAM_BOT_TOKEN = (
    os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("BOT_TOKEN") or ""
)
if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError(
        "Не задан TELEGRAM_BOT_TOKEN (или BOT_TOKEN) в Environment Variables Render."
    )

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")
PORT = int(os.environ.get("PORT", "10000"))

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
gemini_client = genai.Client(api_key=GEMINI_API_KEY)


# --- HTTP health-check для Render ---
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):
        return


def start_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


# --- Профили пользователей ---
def get_profile(telegram_id: int) -> str | None:
    res = (
        supabase.table("user_profiles")
        .select("display_name")
        .eq("telegram_id", telegram_id)
        .limit(1)
        .execute()
    )
    if res.data:
        return res.data[0].get("display_name")
    return None


def set_profile(telegram_id: int, display_name: str) -> str:
    clean = re.sub(r"\s+", " ", display_name).strip()[:40]
    supabase.table("user_profiles").upsert(
        {"telegram_id": telegram_id, "display_name": clean}
    ).execute()
    return clean


async def send_love_reaction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    for emoji in ("❤", "🥰"):
        try:
            await context.bot.set_message_reaction(
                chat_id=update.effective_chat.id,
                message_id=update.message.message_id,
                reaction=[ReactionTypeEmoji(emoji=emoji)],
            )
            return
        except Exception:
            continue


# --- TMDB ---
async def fetch_tmdb_media(query: str, prefer_tv: bool = False) -> dict:
    if not TMDB_API_KEY:
        return {}
    endpoints = ["tv", "movie"] if prefer_tv else ["movie", "tv"]
    async with httpx.AsyncClient(timeout=12) as client:
        for media_type in endpoints:
            r = await client.get(
                f"https://api.themoviedb.org/3/search/{media_type}",
                params={"api_key": TMDB_API_KEY, "query": query, "language": "ru-RU"},
            )
            if r.status_code != 200:
                continue
            results = r.json().get("results") or []
            if not results:
                continue
            top = results[0]
            item_id = top["id"]
            det = await client.get(
                f"https://api.themoviedb.org/3/{media_type}/{item_id}",
                params={"api_key": TMDB_API_KEY, "language": "ru-RU"},
            )
            details = det.json() if det.status_code == 200 else top

            poster = details.get("poster_path") or top.get("poster_path")
            image_url = f"https://image.tmdb.org/t/p/w500{poster}" if poster else None
            date_str = details.get("release_date") or details.get("first_air_date") or ""
            year = int(date_str[:4]) if re.match(r"^\d{4}", date_str) else None
            rating = round(float(details.get("vote_average") or 0), 1) or None

            runtime_info = None
            seasons_count = None
            episodes_count = None
            if media_type == "movie":
                mins = details.get("runtime")
                if mins:
                    h, m = divmod(int(mins), 60)
                    runtime_info = f"{h} ч {m} мин" if h else f"{m} мин"
            else:
                seasons_count = details.get("number_of_seasons")
                episodes_count = details.get("number_of_episodes")
                ep_run = details.get("episode_run_time") or []
                if ep_run:
                    runtime_info = f"~{ep_run[0]} мин/сер."
                elif seasons_count:
                    runtime_info = f"{seasons_count} сез."

            genres = [g.get("name", "").lower() for g in (details.get("genres") or [])]
            origin = details.get("origin_country") or []
            is_anime = "анимация" in genres or (
                "animation" in genres and ("JP" in origin or "anime" in query.lower())
            )

            return {
                "title": details.get("title") or details.get("name") or query,
                "media_type": "anime" if is_anime else media_type,
                "year": year,
                "rating": rating,
                "overview": details.get("overview") or None,
                "image_url": image_url,
                "runtime_info": runtime_info,
                "seasons_count": seasons_count,
                "episodes_count": episodes_count,
            }
    return {}


# --- Извлечение ссылки/запроса Temu ---
def extract_temu_data(text: str) -> tuple[str | None, str | None]:
    urls = re.findall(r"https?://\S+", text)
    temu_url = next((u for u in urls if "temu." in u.lower()), None)
    search_query = None
    if temu_url:
        parsed = urlparse(temu_url)
        qs = parse_qs(parsed.query)
        if "search_key" in qs and qs["search_key"]:
            search_query = qs["search_key"][0]
    return temu_url, search_query


# --- Классификация через Gemini ---
async def classify_message(text: str) -> dict:
    prompt = (
        "Распознай заметку пользователя для трекера пары. Верни строго JSON без markdown:\n"
        '{"category":"movies|places|wishlist|ideas",'
        '"title":"...",'
        '"query":"очищенное название для поиска фильма/сериала/товара",'
        '"prefer_tv":false,'
        '"notes":"краткая заметка"}\n'
        f"Текст: {text}"
    )
    resp = gemini_client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
    )
    raw = (resp.text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {
        "category": "ideas",
        "title": text[:80],
        "query": text,
        "prefer_tv": False,
        "notes": text,
    }


# --- Команды ---
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    existing = get_profile(user.id)
    context.user_data["awaiting_name"] = True
    if existing:
        await update.message.reply_text(
            f"Привет! Сейчас в трекере ты записан как **{existing}**.\n"
            "Напиши новое имя одним сообщением, чтобы обновить (или отправь /skip, чтобы оставить как есть).",
            parse_mode="Markdown",
        )
        return
    await update.message.reply_text(
        "Привет! Добро пожаловать в наш уголок ✨\n"
        "Напиши своё имя одним сообщением — так тебя будут подписывать в записях и оценках."
    )


async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["awaiting_name"] = False
    existing = get_profile(update.effective_user.id)
    pending = context.user_data.pop("pending_text", None)
    if existing:
        await update.message.reply_text(f"Оставил имя: {existing}")
        if pending:
            await _save_item_from_text(update, pending, existing)
    else:
        await update.message.reply_text("Хорошо, имя можно задать позже через /name Имя.")


async def cmd_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    arg_name = " ".join(context.args).strip()
    if not arg_name:
        context.user_data["awaiting_name"] = True
        await update.message.reply_text("Напиши новое имя сообщением.")
        return
    saved = set_profile(user.id, arg_name)
    context.user_data["awaiting_name"] = False
    await send_love_reaction(update, context)
    await update.message.reply_text(f"Готово, теперь в трекере ты: {saved} ❤️")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    text = (update.message.text or "").strip()
    if not text:
        return

    if context.user_data.get("awaiting_name"):
        saved = set_profile(user.id, text)
        context.user_data["awaiting_name"] = False
        await send_love_reaction(update, context)
        pending = context.user_data.pop("pending_text", None)
        await update.message.reply_text(f"Супер, теперь ты {saved} ❤️")
        if pending:
            await _save_item_from_text(update, pending, saved)
        return

    display_name = get_profile(user.id)
    if not display_name:
        context.user_data["awaiting_name"] = True
        context.user_data["pending_text"] = text
        await update.message.reply_text(
            "Сначала задай своё имя — напиши его одним сообщением, и я сразу сохраню твою заметку."
        )
        return

    await _save_item_from_text(update, text, display_name)


async def _save_item_from_text(update: Update, text: str, display_name: str):
    temu_url, temu_query = extract_temu_data(text)
    parsed = await classify_message(text)
    category = (
        parsed.get("category")
        if parsed.get("category") in {"movies", "places", "wishlist", "ideas"}
        else "ideas"
    )
    title = (parsed.get("title") or temu_query or text)[:120]
    query = (parsed.get("query") or title).strip()
    prefer_tv = bool(parsed.get("prefer_tv")) or bool(
        re.search(r"\b(сериал|аниме|сезон|серии)\b", text, re.I)
    )
    notes = parsed.get("notes") or (None if category == "movies" else text)

    payload = {
        "category": category,
        "title": title,
        "notes": notes,
        "added_by": display_name,
        "external_url": temu_url,
        "search_query": temu_query or (query if category == "wishlist" else None),
        "is_done": False,
        "is_watching": False,
        "reviews": {},
    }

    if category == "movies":
        tmdb = await fetch_tmdb_media(query, prefer_tv=prefer_tv)
        if tmdb:
            payload.update(tmdb)

    res = supabase.table("items").insert(payload).execute()
    if res.data:
        saved_title = res.data[0].get("title") or title
        await update.message.reply_text(
            f"Добавил в «{category}»: {saved_title} (от: {display_name})"
        )
    else:
        await update.message.reply_text("Не удалось сохранить запись в базу.")


def main():
    start_health_server()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("skip", cmd_skip))
    app.add_handler(CommandHandler("name", cmd_name))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
