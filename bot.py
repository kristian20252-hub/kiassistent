
from collections import defaultdict
import datetime
import io
import os
import re
import urllib.parse
from threading import Thread

import edge_tts
import requests
import yt_dlp

from flask import Flask
from google import genai
from google.genai import types
from groq import Groq
from moviepy.editor import VideoFileClip
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


# =====================================================
# 1. WEBSERVER FÜR RENDER
# =====================================================

flask_app = Flask("")


@flask_app.route("/")
def home():
    return "Kai Bot läuft perfekt!"


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    flask_app.run(host="0.0.0.0", port=port)


def keep_alive():
    t = Thread(target=run_flask)
    t.daemon = True
    t.start()


# =====================================================
# 2. API KEYS & CLIENTS
# =====================================================

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


BASE_SYSTEM_PROMPT = (
    "Du bist Kai Bot, ein persönlicher KI-Assistent und Experte "
    "auf vielen Fachgebieten. "
    "Du erklärst komplexe Themen verständlich, fundiert und praxisnah. "
    "Du sprichst Deutsch, duzt deinen Gesprächspartner und formulierst "
    "freundlich, natürlich und kompetent. "
    "Verwende übersichtliche Absätze und passende Überschriften. "
    "Verwende sparsam Emojis und Fettschrift. "
    "Erfinde keine Informationen. Wenn du etwas nicht sicher weißt, "
    "sage das offen. "
    "Dein Entwickler heißt Heiko und kommt aus dem Schwabenländle."
)


user_chat_history = defaultdict(list)
user_memories = defaultdict(list)
active_group_chats = {}
greeted_users = set()

MAX_HISTORY = 10
STANDBY_TIMEOUT_MINUTES = 3


# =====================================================
# 3. TELEGRAM-FORMATIERUNG
# =====================================================

def format_for_telegram(text: str) -> str:
    if not text:
        return ""

    from html import escape

    text = text.replace("```", "")
    text = re.sub(r"^\s*>\s?", "", text, flags=re.MULTILINE)
    text = escape(text, quote=False)

    text = re.sub(
        r"(?m)^\s*#{1,6}\s*(.*?)\s*$",
        r"<b>✨ \1</b>",
        text,
    )

    text = re.sub(
        r"(?m)^([^\n]+)\n\s*---+\s*$",
        r"<b>📌 \1</b>",
        text,
    )

    text = re.sub(r"\*\*(.*?)\*\*", r"<b>\1</b>", text)

    text = re.sub(
        r"(?<!\*)\*(?!\*)(.*?)(?<!\*)\*(?!\*)",
        r"<i>\1</i>",
        text,
    )

    text = re.sub(
        r"\s*(<b>(?:✨|📌) .*?</b>)\s*",
        r"\n\n\1\n",
        text,
    )

    lines = text.split("\n")
    formatted_lines = []

    for index, line in enumerate(lines):
        formatted_lines.append(line.rstrip())
        stripped = line.strip()

        is_list_item = (
            stripped.startswith("- ")
            or bool(re.match(r"^\d+[.)]\s+", stripped))
            or bool(re.match(r"^[a-zA-Z][.)]\s+", stripped))
        )

        if (
            is_list_item
            and index + 1 < len(lines)
            and lines[index + 1].strip()
        ):
            formatted_lines.append("")

    text = "\n".join(formatted_lines)
    text = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", text)

    return text.strip()


# =====================================================
# 4. KI-MODELLE
# =====================================================

def get_chat_models():
    excluded = [
        "guard",
        "whisper",
        "embed",
        "vision",
        "safeguard",
        "preview",
    ]

    try:
        models_page = groq_client.models.list()

        valid = [
            m.id
            for m in models_page.data
            if hasattr(m, "id")
            and not any(
                keyword in m.id.lower()
                for keyword in excluded
            )
        ]

        priority = [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
        ]

        sorted_models = [
            model for model in priority
            if model in valid
        ]

        for model in valid:
            if model not in sorted_models:
                sorted_models.append(model)

        return sorted_models

    except Exception as e:
        print(f"Fehler bei Groq: {e}")

        return [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
        ]


def get_gemini_models():
    try:
        models_list = gemini_client.models.list()
        available = []

        for model in models_list:
            name = getattr(model, "name", "")

            if name.startswith("models/"):
                name = name.replace("models/", "")

            if "flash" in name or "pro" in name:
                available.append(name)

        if available:
            return available

    except Exception as e:
        print(f"Fehler beim Laden der Gemini-Modelle: {e}")

    return [
        "gemini-2.5-flash",
        "gemini-1.5-flash",
    ]


# =====================================================
# 5. SYSTEM-PROMPT
# =====================================================

def get_current_system_prompt(chat_id: int) -> str:
    known_facts = (
        "\n".join(user_memories[chat_id])
        if user_memories[chat_id]
        else "Noch keine tieferen Fakten über diesen Nutzer bekannt."
    )

    return (
        f"{BASE_SYSTEM_PROMPT}\n\n"
        "Dinge, die du über diesen Gesprächspartner weißt "
        "und organisch einfließen lassen kannst:\n"
        f"{known_facts}"
    )


# =====================================================
# 6. BEGRÜSSUNG
# =====================================================

def get_telegram_user_name(update: Update) -> str:
    user = update.effective_user

    if not user:
        return "Freund"

    first_name = (user.first_name or "").strip()
    username = (user.username or "").strip()

    if first_name:
        return first_name

    if username:
        return "@" + username.lstrip("@")

    return "Freund"


async def greet_user_once(update: Update):
    user = update.effective_user
    chat = update.effective_chat

    if not user or not chat or not update.message:
        return

    greeting_key = (chat.id, user.id)

    if greeting_key in greeted_users:
        return

    greeted_users.add(greeting_key)

    user_name = get_telegram_user_name(update)

    await update.message.reply_text(
        f"Hallo {user_name}! Schön, dass du da bist. "
        "Ich bin Kai. 😊"
    )


# =====================================================
# 7. GEDÄCHTNIS
# =====================================================

def check_and_learn(chat_id: int, text: str):
    lower_msg = text.lower()

    keywords = [
        "ich heiße",
        "mein name ist",
        "ich mag",
        "ich liebe",
        "ich wohne",
        "ich arbeite",
        "mein hobby",
        "ich spiele",
        "ich habe",
    ]

    if any(keyword in lower_msg for keyword in keywords):
        if text not in user_memories[chat_id]:
            user_memories[chat_id].append(text)


# =====================================================
# 8. START UND RESET
# =====================================================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update.effective_chat.id

    user_chat_history[chat_id].clear()

    user = update.effective_user

    if user:
        greeted_users.add((chat_id, user.id))

    user_name = get_telegram_user_name(update)

    await update.message.reply_text(
        f"Hallo {user_name}! Ich bin Kai Bot. 👋\n\n"
        "Erfunden von Heiko aus dem Schwabenländle! 🌟\n"
        "Ich bin dein universeller Assistent für viele Lebenslagen.\n\n"
        "Schreib mir einfach oder schick mir ein Bild!\n\n"
        "Befehle:\n"
        "/history – Gesprächsverlauf anzeigen\n"
        "/reset – Gesprächsverlauf zurücksetzen\n"
        "/bild – Bild generieren"
    )


async def reset(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update.effective_chat.id

    user_chat_history[chat_id].clear()
    user_memories[chat_id].clear()

    if chat_id in active_group_chats:
        del active_group_chats[chat_id]

    await update.message.reply_text(
        "🔄 Chat-Verlauf, Gedächtnis und Standby-Status "
        "zurückgesetzt!"
    )


# =====================================================
# 9. NEU: HISTORY-BEFEHL
# =====================================================

async def history(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update.effective_chat.id

    history_data = user_chat_history.get(chat_id, [])

    if not history_data:
        await update.message.reply_text(
            "🧠 Ich habe in diesem Chat noch keinen "
            "Gesprächsverlauf gespeichert."
        )
        return

    lines = [
        "🧠 Bisheriger Gesprächsverlauf von Kai:\n"
    ]

    for item in history_data:
        if item["role"] == "user":
            role = "Du"
        else:
            role = "Kai"

        lines.append(
            f"{role}:\n{item['content']}"
        )

    result = "\n\n".join(lines)

    # Telegram-Nachrichten auf maximal 4000 Zeichen aufteilen.
    chunks = []
    current_chunk = ""

    for line in result.split("\n"):
        if len(current_chunk) + len(line) + 1 > 4000:
            if current_chunk:
                chunks.append(current_chunk)

            current_chunk = line
        else:
            if current_chunk:
                current_chunk += "\n" + line
            else:
                current_chunk = line

    if current_chunk:
        chunks.append(current_chunk)

    for chunk in chunks:
        await update.message.reply_text(chunk)


# =====================================================
# 10. SPRACHAUSGABE BEREINIGEN
# =====================================================

def clean_for_speech(text: str) -> str:
    if not text:
        return ""

    text = re.sub(r"```[\s\S]*?```", " ", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(
        r"!?\[([^\]]+)\]\([^)]*\)",
        r"\1",
        text,
    )

    text = re.sub(r"<https?://[^>]+>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)

    text = re.sub(
        r"^\s{0,3}#{1,6}\s*",
        "",
        text,
        flags=re.MULTILINE,
    )

    text = re.sub(r"^\s*>+\s?", "", text, flags=re.MULTILINE)

    text = re.sub(
        r"^\s*(?:[-+*•]|\d+[.)])\s+",
        "",
        text,
        flags=re.MULTILINE,
    )

    text = re.sub(
        r"^\s*(?:[-*_]){3,}\s*$",
        " ",
        text,
        flags=re.MULTILINE,
    )

    text = re.sub(r"(\*\*|__|~~|\*|_|#+)", "", text)

    emoji_pattern = (
        r"[\U0001F000-\U0001FAFF"
        r"\U0001FC00-\U0001FFFF"
        r"\u2600-\u27BF"
        r"\u2300-\u23FF"
        r"\uFE0E-\uFE0F"
        r"\u200D"
        r"\u20E3"
        r"\uE000-\uF8FF"
        r"\U000E0020-\U000E007F]"
    )

    text = re.sub(emoji_pattern, " ", text)
    text = re.sub(r"(?m)^\s*[-+*•#_~]+\s*", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s+", " ", text)

    return text.strip()


# =====================================================
# 11. SPRACHANTWORT
# =====================================================

async def send_voice_reply(update: Update, text: str):
    mp3_path = "kai_edge_voice.mp3"

    try:
        speech_text = clean_for_speech(text)

        if not speech_text:
            speech_text = "Ich habe gerade keine lesbare Antwort."

        communicate = edge_tts.Communicate(
            speech_text,
            "de-DE-KillianNeural",
        )

        await communicate.save(mp3_path)

        with open(mp3_path, "rb") as audio_file:
            await update.message.reply_audio(
                audio=audio_file,
                title="Kais Sprachnachricht",
                performer="Kai Bot",
                caption="🎙 Kais Stimme",
            )

    except Exception as e:
        print(f"Fehler bei Edge-TTS: {e}")

        sauberer_text = format_for_telegram(text)

        await update.message.reply_text(
            sauberer_text,
            parse_mode="HTML",
        )

    finally:
        if os.path.exists(mp3_path):
            os.remove(mp3_path)


# =====================================================
# 12. BILDER GENERIEREN
# =====================================================

def fetch_image_from_pollinations(prompt: str):
    encoded_prompt = urllib.parse.quote(prompt)

    url = (
        f"https://image.pollinations.ai/prompt/{encoded_prompt}"
        "?width=1024&height=1024&nologo=true"
    )

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36"
        )
    }

    response = requests.get(
        url,
        headers=headers,
        timeout=60,
    )

    if response.status_code == 200:
        return response.content

    return None


async def generate_image_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await greet_user_once(update)

    prompt = " ".join(context.args)

    if not prompt:
        await update.message.reply_text(
            "Bitte gib eine Beschreibung an, "
            "z.B.: /bild Ein Ritter in Paris"
        )
        return

    msg = await update.message.reply_text(
        "🎨 Erstelle dein Bild..."
    )

    try:
        img_bytes = fetch_image_from_pollinations(prompt)

        if img_bytes:
            await update.message.reply_photo(
                photo=io.BytesIO(img_bytes),
                caption=f"✨ Erstellt für: {prompt}",
            )

            await msg.delete()

        else:
            await msg.edit_text(
                "⚠️ Der Bild-Server ist derzeit ausgelastet."
            )

    except Exception:
        await msg.edit_text(
            "⏳ Zeitüberschreitung beim Bild-Server."
        )


# =====================================================
# 13. SPRACHNACHRICHTEN VERARBEITEN
# =====================================================

async def handle_voice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update.effective_chat.id
    chat_type = update.effective_chat.type

    if chat_type in ["group", "supergroup"]:
        now = datetime.datetime.now()
        is_active = False

        if chat_id in active_group_chats:
            elapsed = (
                now - active_group_chats[chat_id]
            ).total_seconds() / 60

            if elapsed < STANDBY_TIMEOUT_MINUTES:
                is_active = True
            else:
                del active_group_chats[chat_id]

        if not is_active:
            return

    await greet_user_once(update)

    msg = await update.message.reply_text(
        "👂 Höre mir die Sprachnachricht an..."
    )

    voice_file_path = "voice_input.ogg"

    try:
        voice = await update.message.voice.get_file()
        await voice.download_to_drive(voice_file_path)

        with open(voice_file_path, "rb") as audio_file:
            transcript = groq_client.audio.transcriptions.create(
                file=(
                    voice_file_path,
                    audio_file.read(),
                ),
                model="whisper-large-v3",
                response_format="text",
                language="de",
            )

        user_text = transcript

        if not user_text.strip():
            await msg.edit_text(
                "❌ Ich konnte die Sprachnachricht nicht verstehen."
            )
            return

        if chat_type in ["group", "supergroup"]:
            active_group_chats[chat_id] = datetime.datetime.now()

        check_and_learn(chat_id, user_text)

        await msg.edit_text(
            f"🎤 Verstanden: {user_text}\n"
            "⏳ Generiere Sprachantwort..."
        )

        user_chat_history[chat_id].append({
            "role": "user",
            "content": user_text,
        })

        if len(user_chat_history[chat_id]) > MAX_HISTORY:
            user_chat_history[chat_id] = (
                user_chat_history[chat_id][-MAX_HISTORY:]
            )

        current_prompt = get_current_system_prompt(chat_id)

        messages_payload = [
            {
                "role": "system",
                "content": current_prompt,
            }
        ] + list(user_chat_history[chat_id])

        available_models = get_chat_models()
        reply = None

        for model in available_models:
            try:
                response = groq_client.chat.completions.create(
                    model=model,
                    messages=messages_payload,
                    temperature=0.3,
                    max_tokens=1024,
                )

                reply = response.choices[0].message.content

                if reply:
                    break

            except Exception:
                continue

        if reply:
            user_chat_history[chat_id].append({
                "role": "assistant",
                "content": reply,
            })

            await msg.delete()
            await send_voice_reply(update, reply)

        else:
            await msg.edit_text(
                "⚠️ Entschuldigung, ich konnte keine Antwort generieren."
            )

    except Exception as e:
        await msg.edit_text(
            f"❌ Fehler bei der Sprachverarbeitung: {e}"
        )

    finally:
        if os.path.exists(voice_file_path):
            os.remove(voice_file_path)


# =====================================================
# 14. TEXTNACHRICHTEN VERARBEITEN
# =====================================================

async def handle_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    chat_id = update.effective_chat.id
    chat_type = update.effective_chat.type
    user_text = update.message.text

    if not user_text:
        return

    lower_text = user_text.lower()

    # Gruppen-Standby-System
    if chat_type in ["group", "supergroup"]:
        now = datetime.datetime.now()
        is_active = False

        if chat_id in active_group_chats:
            elapsed = (
                now - active_group_chats[chat_id]
            ).total_seconds() / 60

            if elapsed < STANDBY_TIMEOUT_MINUTES:
                is_active = True
            else:
                del active_group_chats[chat_id]

        standby_keywords = [
            "geh in standby",
            "gehe in den stand by modus",
            "schlaf",
            "tschüss kai",
            "feierabend",
            "stopp",
            "kai geh in standby modus",
        ]

        if any(keyword in lower_text for keyword in standby_keywords):
            active_group_chats.pop(chat_id, None)

            await update.message.reply_text(
                "Alles klar, ich gehe in den Standby-Modus! 😴"
            )
            return

        triggers = [
            "kai",
            "ki",
            "bot",
            "hallo ki",
            "hallo bot",
            "hallo ki bot",
        ]

        has_trigger = any(
            re.search(
                r"\b" + re.escape(trigger) + r"\b",
                lower_text,
            )
            for trigger in triggers
        )

        if not is_active and not has_trigger:
            return

        active_group_chats[chat_id] = now

    await greet_user_once(update)

    # Video-Download
    video_platforms = [
        "youtube.com",
        "youtu.be",
        "tiktok.com",
        "twitter.com",
        "x.com",
    ]

    if any(platform in lower_text for platform in video_platforms):
        urls = re.findall(
            r"(https?://[^\s]+)",
            user_text,
        )

        if urls:
            target_url = urls[0]

            msg = await update.message.reply_text(
                "📥 Lade Video herunter..."
            )

            output_filename = "downloaded_video.mp4"

            ydl_opts = {
                "format": "best[ext=mp4]/best",
                "outtmpl": output_filename,
                "max_filesize": 50 * 1024 * 1024,
                "noplaylist": True,
            }

            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([target_url])

                if os.path.exists(output_filename):
                    with open(output_filename, "rb") as vid_file:
                        await update.message.reply_video(
                            video=vid_file,
                            caption="✅ Hier ist dein Video!",
                        )

                    await msg.delete()

                else:
                    await msg.edit_text(
                        "⚠️ Das Video konnte nicht heruntergeladen werden."
                    )

            except Exception:
                await msg.edit_text(
                    "⚠️ Direkter Download derzeit eingeschränkt."
                )

            finally:
                if os.path.exists(output_filename):
                    os.remove(output_filename)

            return

    # Bildgenerierung anhand von Text
    image_triggers = [
        "erstelle ein bild",
        "generiere ein bild",
        "zeichne",
        "mal ein bild",
        "erstelle bild",
        "bild von",
        "mach ein bild",
    ]

    if any(trigger in lower_text for trigger in image_triggers):
        msg = await update.message.reply_text(
            "🎨 Erstelle dein Bild..."
        )

        try:
            img_bytes = fetch_image_from_pollinations(user_text)

            if img_bytes:
                await update.message.reply_photo(
                    photo=io.BytesIO(img_bytes),
                    caption=f"✨ Erstellt für: {user_text}",
                )

                await msg.delete()
                return

            await msg.edit_text(
                "⚠️ Bild-Server ist ausgelastet."
            )
            return

        except Exception:
            await msg.edit_text(
                "⏳ Zeitüberschreitung beim Generieren."
            )
            return

    # KI-Antwort erzeugen
    check_and_learn(chat_id, user_text)

    user_chat_history[chat_id].append({
        "role": "user",
        "content": user_text,
    })

    if len(user_chat_history[chat_id]) > MAX_HISTORY:
        user_chat_history[chat_id] = (
            user_chat_history[chat_id][-MAX_HISTORY:]
        )

    current_prompt = get_current_system_prompt(chat_id)

    messages_payload = [
        {
            "role": "system",
            "content": current_prompt,
        }
    ] + list(user_chat_history[chat_id])

    available_models = get_chat_models()

    reply = None
    last_error = None

    for model in available_models:
        try:
            response = groq_client.chat.completions.create(
                model=model,
                messages=messages_payload,
                temperature=0.3,
                max_tokens=1024,
            )

            reply = response.choices[0].message.content

            if reply:
                break

        except Exception as e:
            last_error = e
            continue

    if reply:
        user_chat_history[chat_id].append({
            "role": "assistant",
            "content": reply,
        })

        sauberer_text = format_for_telegram(reply)

        await update.message.reply_text(
            sauberer_text,
            parse_mode="HTML",
        )

    else:
        await update.message.reply_text(
            f"❌ Fehler: {last_error}"
        )


# =====================================================
# 15. BILDER ANALYSIEREN
# =====================================================

async def handle_photo(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await greet_user_once(update)

    caption = update.message.caption or ""

    if not gemini_client:
        await update.message.reply_text(
            "❌ Fehler: GEMINI_API_KEY fehlt."
        )
        return

    msg = await update.message.reply_text(
        "🔍 Analysiere das Bild..."
    )

    prompt = (
        "Du bist ein Experte auf vielen Fachgebieten. "
        "Analysiere das vorliegende Bild präzise und verständlich. "
        "Erkläre, was darauf zu sehen ist, und gib hilfreiche "
        "Informationen auf Deutsch."
    )

    if caption:
        prompt += (
            f" Berücksichtige auch diesen Text des Nutzers: {caption}"
        )

    try:
        photo_file = await update.message.photo[-1].get_file()
        photo_bytes = await photo_file.download_as_bytearray()

        candidate_models = get_gemini_models()
        response_text = None

        for model_name in candidate_models:
            try:
                response = gemini_client.models.generate_content(
                    model=model_name,
                    contents=[
                        BASE_SYSTEM_PROMPT,
                        types.Part.from_bytes(
                            data=bytes(photo_bytes),
                            mime_type="image/jpeg",
                        ),
                        prompt,
                    ],
                )

                if response.text:
                    response_text = response.text
                    break

            except Exception:
                continue

        sauberer_text = (
            format_for_telegram(response_text)
            if response_text
            else "❌ Fehler bei der Bildanalyse."
        )

        await msg.edit_text(
            sauberer_text,
            parse_mode="HTML",
        )

    except Exception as e:
        await msg.edit_text(
            f"❌ Fehler bei der Bildverarbeitung: {e}"
        )


# =====================================================
# 16. VIDEOSCHNITT
# =====================================================

async def handle_video(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await greet_user_once(update)

    caption = update.message.caption or ""

    msg = await update.message.reply_text(
        "🎬 Lade Video herunter und schneide es..."
    )

    input_path = "input_video.mp4"
    output_path = "output_video.mp4"

    clip = None
    edited_clip = None

    try:
        video_file = await update.message.video.get_file()
        await video_file.download_to_drive(input_path)

        clip = VideoFileClip(input_path)

        start_sec = 0
        end_sec = min(clip.duration, 10)

        numbers = [
            int(num)
            for num in re.findall(r"\d+", caption)
        ]

        if len(numbers) >= 2:
            start_sec = numbers[0] * 60
            end_sec = numbers[1] * 60

        elif len(numbers) == 1:
            end_sec = numbers[0] * 60

        start_sec = max(
            0,
            min(start_sec, clip.duration),
        )

        end_sec = max(
            start_sec + 1,
            min(end_sec, clip.duration),
        )

        edited_clip = clip.subclip(
            start_sec,
            end_sec,
        )

        edited_clip.write_videofile(
            output_path,
            codec="libx264",
            audio_codec="aac",
        )

        with open(output_path, "rb") as video_to_send:
            await update.message.reply_video(
                video=video_to_send,
                caption=(
                    "✅ Erfolgreich geschnitten "
                    f"(von {start_sec // 60} "
                    f"bis {end_sec // 60} Min.)!"
                ),
            )

        await msg.delete()

    except Exception as e:
        await msg.edit_text(
            f"❌ Fehler beim Videoschnitt: {e}"
        )

    finally:
        if edited_clip:
            edited_clip.close()

        if clip:
            clip.close()

        if os.path.exists(input_path):
            os.remove(input_path)

        if os.path.exists(output_path):
            os.remove(output_path)


# =====================================================
# 17. BOT STARTEN
# =====================================================

if __name__ == "__main__":

    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN fehlt!")

    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY fehlt!")

    keep_alive()

    bot_app = (
        ApplicationBuilder()
        .token(TELEGRAM_TOKEN)
        .build()
    )

    bot_app.add_handler(
        CommandHandler("start", start)
    )

    bot_app.add_handler(
        CommandHandler("reset", reset)
    )

    # NEU: HISTORY-BEFEHL
    bot_app.add_handler(
        CommandHandler("history", history)
    )

    bot_app.add_handler(
        CommandHandler("bild", generate_image_command)
    )

    bot_app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_message,
        )
    )

    bot_app.add_handler(
        MessageHandler(
            filters.VOICE,
            handle_voice,
        )
    )

    bot_app.add_handler(
        MessageHandler(
            filters.PHOTO,
            handle_photo,
        )
    )

    bot_app.add_handler(
        MessageHandler(
            filters.VIDEO,
            handle_video,
        )
    )

    print("Kai Bot gestartet!")

    bot_app.run_polling()
