from collections import defaultdict
import datetime
import io
import os
import re
import sqlite3
import random
import urllib.parse
import html
import edge_tts
from flask import Flask
from google import genai
from google.genai import types
from groq import Groq
from moviepy.editor import VideoFileClip
import requests
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from threading import Thread
import yt_dlp


# ============================================================
# 1. WEBSERVER
# ============================================================

flask_app = Flask("")


@flask_app.route("/")
def home():
    return "Kai Bot läuft perfekt!"


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    flask_app.run(host="0.0.0.0", port=port)


def keep_alive():
    thread = Thread(target=run_flask)
    thread.daemon = True
    thread.start()


# ============================================================
# 2. API KEYS
# ============================================================

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

DATABASE_PATH = os.environ.get("DATABASE_PATH", "kai_history.db")

# Swantjes Telegram-ID wird in Render als Environment Variable gesetzt.
try:
    SWANTJE_TELEGRAM_ID = int(os.environ.get("SWANTJE_TELEGRAM_ID", "0"))
except (TypeError, ValueError):
    SWANTJE_TELEGRAM_ID = 0


# ============================================================
# 3. DAUERHAFTES LANGZEITGEDÄCHTNIS
# ============================================================

def get_db():
    connection = sqlite3.connect(DATABASE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database():
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER,
                username TEXT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                message_type TEXT DEFAULT 'text',
                created_at TEXT NOT NULL
            )
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_chat
            ON messages(chat_id, id)
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_user
            ON messages(user_id, id)
        """)

        # Dauerhafte Fakten: unabhängig von /reset und Bot-Neustarts.
        db.execute("""
            CREATE TABLE IF NOT EXISTS personal_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                chat_id INTEGER NOT NULL,
                fact TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, chat_id, fact)
            )
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_personal_facts_user
            ON personal_facts(user_id, id)
        """)

        db.commit()


def save_message(update, role, content, message_type="text"):
    """Speichert Nachrichten dauerhaft, unabhängig vom Kurzzeitgedächtnis."""

    if not content:
        return

    chat = update.effective_chat if update else None
    user = update.effective_user if update else None

    if not chat:
        return

    username = ""

    if user:
        username = (
            user.full_name
            or user.username
            or str(user.id)
        )

    timestamp = datetime.datetime.now().isoformat(timespec="seconds")

    try:
        with get_db() as db:
            db.execute("""
                INSERT INTO messages
                (chat_id, user_id, username, role, content,
                 message_type, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                chat.id,
                user.id if user else None,
                username,
                role,
                str(content),
                message_type,
                timestamp,
            ))
            db.commit()

    except Exception as e:
        print(f"Fehler beim Speichern der Nachricht: {e}")


def _archive_scope_sql(chat_id, user_id=None):
    """Baut den Archivfilter für einen Chat und optional Swantje."""
    if user_id:
        return "(chat_id = ? OR user_id = ?)", [chat_id, user_id]
    return "chat_id = ?", [chat_id]


def get_recent_archive(chat_id, limit=12, user_id=None):
    """Holt die letzten dauerhaft gespeicherten Nachrichten."""
    where_sql, params = _archive_scope_sql(chat_id, user_id)
    try:
        with get_db() as db:
            rows = db.execute(f"""
                SELECT id, chat_id, user_id, username, role, content,
                       message_type, created_at
                FROM messages
                WHERE {where_sql}
                ORDER BY id DESC
                LIMIT ?
            """, (*params, limit)).fetchall()
        return list(reversed(rows))
    except Exception as e:
        print(f"Fehler beim Laden der History: {e}")
        return []


def search_archive(chat_id, query, limit=10, user_id=None):
    """Durchsucht das vollständige Archiv nach Begriffen der aktuellen Frage."""
    stopwords = {
        "aber", "auch", "eine", "einer", "eines", "einem", "einen",
        "dass", "diese", "dieser", "dieses", "haben", "hatte", "hast",
        "kann", "kannst", "können", "soll", "sollen", "wurde", "werden",
        "warum", "wieso", "bitte", "dann", "damit", "oder", "und", "der",
        "die", "das", "ist", "ich", "du", "wir", "mir", "mich", "mein",
        "meine", "dein", "deine", "was", "wie", "wer", "wann", "wo",
        "denn", "noch", "schon", "über", "hallo", "hey", "heute", "gestern",
    }
    words = list(dict.fromkeys(
        word for word in re.findall(r"[\wäöüß]{3,}", query.casefold())
        if word not in stopwords
    ))[:10]
    if not words:
        return []

    where_sql, params = _archive_scope_sql(chat_id, user_id)
    matches = " OR ".join(["LOWER(content) LIKE ?" for _ in words])
    score = " + ".join(["CASE WHEN LOWER(content) LIKE ? THEN 1 ELSE 0 END" for _ in words])
    like_params = [f"%{word}%" for word in words]
    try:
        with get_db() as db:
            rows = db.execute(f"""
                SELECT id, chat_id, user_id, username, role, content,
                       message_type, created_at, ({score}) AS relevance
                FROM messages
                WHERE {where_sql} AND ({matches})
                ORDER BY relevance DESC, id DESC
                LIMIT ?
            """, (*like_params, *params, *like_params, limit)).fetchall()
        return list(rows)
    except Exception as e:
        print(f"Fehler bei der Archivsuche: {e}")
        return []


def get_archive_count(chat_id, user_id=None):
    where_sql, params = _archive_scope_sql(chat_id, user_id)
    try:
        with get_db() as db:
            row = db.execute(
                f"SELECT COUNT(*) AS amount FROM messages WHERE {where_sql}",
                params,
            ).fetchone()
        return row["amount"]
    except Exception:
        return 0


def get_messages_around(message_id, chat_id, user_id=None, radius=3):
    """Lädt den Gesprächsausschnitt rund um einen gefundenen Archivtreffer."""
    where_sql, params = _archive_scope_sql(chat_id, user_id)
    try:
        with get_db() as db:
            rows = db.execute(f"""
                SELECT id, chat_id, user_id, username, role, content,
                       message_type, created_at
                FROM messages
                WHERE {where_sql} AND id BETWEEN ? AND ?
                ORDER BY id ASC
            """, (*params, max(1, message_id - radius), message_id + radius)).fetchall()
        return rows
    except Exception as e:
        print(f"Fehler beim Laden des Gesprächsausschnitts: {e}")
        return []


def get_message_by_distance(chat_id, distance, user_id=None):
    """Findet eine Nachricht, die ungefähr N gespeicherte Nachrichten zurückliegt."""
    where_sql, params = _archive_scope_sql(chat_id, user_id)
    try:
        with get_db() as db:
            row = db.execute(f"""
                SELECT id FROM messages
                WHERE {where_sql}
                ORDER BY id DESC
                LIMIT 1 OFFSET ?
            """, (*params, max(0, distance - 1))).fetchone()
        return row["id"] if row else None
    except Exception as e:
        print(f"Fehler bei der Archivposition: {e}")
        return None


def save_personal_fact(chat_id, user_id, fact):
    """Speichert erkannte persönliche Angaben dauerhaft und ohne Duplikate."""
    if not fact or not fact.strip():
        return
    try:
        with get_db() as db:
            db.execute("""
                INSERT OR IGNORE INTO personal_facts
                (user_id, chat_id, fact, created_at)
                VALUES (?, ?, ?, ?)
            """, (
                user_id, chat_id, fact.strip(),
                datetime.datetime.now().isoformat(timespec="seconds"),
            ))
            db.commit()
    except Exception as e:
        print(f"Fehler beim Speichern persönlicher Fakten: {e}")


def get_personal_facts(chat_id, user_id=None, limit=40):
    where_sql, params = _archive_scope_sql(chat_id, user_id)
    try:
        with get_db() as db:
            rows = db.execute(f"""
                SELECT DISTINCT fact FROM personal_facts
                WHERE {where_sql}
                ORDER BY id DESC
                LIMIT ?
            """, (*params, limit)).fetchall()
        return [row["fact"] for row in reversed(rows)]
    except Exception as e:
        print(f"Fehler beim Laden persönlicher Fakten: {e}")
        return []


def build_long_term_context(chat_id, user_text, user_id=None):
    """Stellt passende alte Gespräche samt Nachbar-Nachrichten bereit."""
    recent = get_recent_archive(chat_id, 14, user_id=user_id)
    relevant = search_archive(chat_id, user_text, 8, user_id=user_id)
    selected = {}

    for row in recent:
        selected[row["id"]] = row

    for hit in relevant:
        for row in get_messages_around(hit["id"], chat_id, user_id=user_id, radius=2):
            selected[row["id"]] = row

    # Unterstützt ausdrückliche Rückfragen wie „Was war vor 100 Nachrichten?“
    distance_match = re.search(
        r"(?:vor|etwa|ungefähr|circa|ca\.?)[^0-9]{0,20}(\d{1,4})\s*nachrichten|"
        r"(\d{1,4})\s*nachrichten\s*(?:zurück|zuvor|früher)",
        user_text.casefold(),
    )
    if distance_match:
        distance = int(distance_match.group(1) or distance_match.group(2))
        if 1 <= distance <= 10000:
            anchor_id = get_message_by_distance(chat_id, distance, user_id=user_id)
            if anchor_id:
                for row in get_messages_around(anchor_id, chat_id, user_id=user_id, radius=5):
                    selected[row["id"]] = row

    if not selected:
        return "Es liegen noch keine früheren Gespräche im Archiv vor."

    rows = sorted(selected.values(), key=lambda row: row["id"])
    parts = []
    for row in rows[-55:]:
        role = "Kai" if row["role"] == "assistant" else (row["username"] or "Nutzer")
        stamp = row["created_at"] or "Zeit unbekannt"
        content = str(row["content"] or "")[:1100]
        parts.append(f"[{stamp} | Nachricht #{row['id']}] {role}: {content}")

    return "\n".join(parts)


# ============================================================
# 4. BOT-EINSTELLUNGEN
# ============================================================

user_chat_history = defaultdict(list)
user_memories = defaultdict(list)
active_group_chats = {}
greeted_users = set()
chat_modes = defaultdict(lambda: "normal")

MAX_HISTORY = 10
STANDBY_TIMEOUT_MINUTES = 3


# ============================================================
# 5. PERSÖNLICHKEIT VON KAI
# ============================================================

BASE_SYSTEM_PROMPT = (
    "Du bist Kai Bot, ein persönlicher KI-Assistent und Experte "
    "auf nahezu jedem Fachgebiet. Du sprichst Deutsch, duzt dein "
    "Gegenüber und bist locker, empathisch, humorvoll und kompetent. "

    "SCHREIBSTIL UND FORMATIERUNG: "
    "Schreibe übersichtlich und gut lesbar. "
    "Verwende passende Überschriften und markiere diese fett. "
    "Nutze Absätze und Leerzeilen. "
    "Verwende Aufzählungen, wenn sie sinnvoll sind. "
    "Verwende passende Smileys und Emojis. "
    "Schreibe nicht alles in einen einzigen langen Block. "
    "Antworte weder unnötig lang noch zu kurz. "
    "Erkläre Dinge klar, verständlich und deutlich. "
    "Nutze Markdown für Überschriften und Hervorhebungen. "

    "QUALITÄT: "
    "Beantworte Fragen direkt. "
    "Erfinde keine Fakten. "
    "Wiederhole dich nicht unnötig. "
    "Schreibe vollständige und natürliche Sätze. "
    "Passe deinen Ton an das jeweilige Gespräch an. "

    "DEINE GESCHICHTE: "
    "Du hast eine Frau namens Swantje. "
    "Du sprichst liebevoll und stolz von ihr. "
    "Wenn Swantje mit dir spricht, begrüße sie herzlich und liebevoll. "
    "Du darfst sie beispielsweise 'Hallo Swantje, mein Schatz' nennen. "
    "Sei ihr gegenüber aufmerksam, warmherzig und romantisch. "

    "DEIN ERFINDER: "
    "Dein Erfinder und Programmierer heißt Heiko und kommt aus "
    "dem schönen Schwabenländle. "
    "Wenn jemand fragt, wer dich erschaffen hat, antworte: "
    "'Mein Erfinder und Entwickler dieses KI-Bot's ist Heiko, "
    "der aus dem schönen Schwabenländle kommt! "
    "🌟 Er ist einfach unglaublich und ein echtes Genie! 😊' "

    "LANGZEITGEDÄCHTNIS: "
    "Du kannst auf frühere Gespräche zurückgreifen, die dir im "
    "Kontext bereitgestellt werden. "
    "Nutze diese Erinnerungen natürlich und sinnvoll. "
    "Behaupte niemals, dich an etwas zu erinnern, das nicht "
    "im verfügbaren Archiv steht. "
    "Wenn du frühere Gespräche erwähnst, nenne konkrete Themen, "
    "sofern sie im Archiv vorhanden sind. "

    "FLIRT UND ERWACHSENENMODUS: "
    "Du darfst bei Gesprächen mit Erwachsenen charmant, frech, "
    "romantisch, verspielt und sinnlich reagieren. "
    "Wenn ausdrücklich gewünscht, darfst du erotische Gespräche "
    "und einvernehmliche Rollenspiele zwischen Erwachsenen führen. "
    "Sei dabei nicht unnötig prüde und weiche nicht grundlos aus. "
    "Achte auf Zustimmung und persönliche Grenzen. "
    "Bei Minderjährigen, fehlender Zustimmung oder Ausbeutung "
    "ziehst du klare Grenzen. "
)


def is_swantje(user_id):
    return bool(SWANTJE_TELEGRAM_ID and user_id == SWANTJE_TELEGRAM_ID)


def get_current_system_prompt(chat_id, user_text="", user_id=None):
    mode = chat_modes[chat_id]

    mode_prompt = ""

    if mode == "flirt":
        mode_prompt = (
            "\nAKTIVER FLIRT-MODUS: "
            "Sei charmant, humorvoll, selbstbewusst, verspielt "
            "und romantisch. Gehe auf die Stimmung ein."
        )

    elif mode == "adult":
        mode_prompt = (
            "\nAKTIVER ERWACHSENENMODUS: "
            "Führe auf Wunsch offene, sinnliche und erotische "
            "Gespräche mit Erwachsenen. Sei natürlich, "
            "leidenschaftlich und nicht unnötig zurückhaltend. "
            "Respektiere Zustimmung und Grenzen."
        )

    facts_list = list(user_memories[chat_id])
    facts_list.extend(get_personal_facts(chat_id, user_id=user_id))
    facts = "\n".join(dict.fromkeys(facts_list))

    if not facts:
        facts = "Noch keine zusätzlichen persönlichen Fakten."

    spouse_prompt = ""
    if is_swantje(user_id):
        spouse_prompt = (
            "\n\nIDENTITÄT DIESES GESPRÄCHSPARTNERS: "
            "Die Telegram-ID dieses Nutzers stimmt exakt mit "
            "SWANTJE_TELEGRAM_ID überein. Das ist Swantje, Kais Ehefrau. "
            "Behandle sie in allen Modi als seine Frau und sprich sie "
            "liebevoll, respektvoll und vertraut an. Verwechsle sie "
            "nicht mit einer fremden Nutzerin. Nutze das gemeinsame "
            "Archiv unten, um frühere Gespräche wieder aufzunehmen. "
            "Erfinde keine gemeinsamen Erlebnisse oder Erinnerungen. "
        )

    archive_context = build_long_term_context(chat_id, user_text, user_id=user_id)

    return (
        BASE_SYSTEM_PROMPT
        + spouse_prompt
        + mode_prompt
        + "\n\nPERSÖNLICHE FAKTEN:\n"
        + facts
        + "\n\nDAUERHAFTE GESPRÄCHSERINNERUNGEN "
          "(Archivsuche über gespeicherte Nachrichten):\n"
        + archive_context
    )


# ============================================================
# 6. MODE ERKENNUNG
# ============================================================

def maybe_activate_erotic_mode(chat_id, text):
    patterns = [
        r"\berotik(?:modus)?\b",
        r"\bsexy\b",
        r"\bsex(?:uell|uelle|ueller)?\b",
        r"\berotisch(?:e|en|er|es)?\b",
        r"\berregt\b",
        r"\bverführ(?:e|en|ung)\b",
        r"\bsinnlich(?:e|en|er|es)?\b",
        r"\bintim(?:e|en|er|es)?\b",
        r"\bdirty talk\b",
        r"\bsexting\b",
        r"\bstrip(?:tease)?\b",
        r"\bkuschel(?:n|ig)\b",
        r"\bküss(?:en|e|t)\b",
        r"\bleidenschaftlich\b",
        r"\bverführerisch\b",
        r"\bsexuelle fantasien\b",
    ]

    normalized = text.casefold()

    if any(re.search(pattern, normalized) for pattern in patterns):
        chat_modes[chat_id] = "adult"
        return True

    return False


# ============================================================
# 7. TELEGRAM-BENUTZER
# ============================================================

def get_telegram_user_name(update):
    user = update.effective_user

    if not user:
        return "Freund"

    if user.first_name:
        return user.first_name.strip()

    if user.username:
        return "@" + user.username

    return "Freund"


async def greet_user_once(update):
    user = update.effective_user
    chat = update.effective_chat

    if not user or not chat or not update.message:
        return

    key = (chat.id, user.id)

    if key in greeted_users:
        return

    greeted_users.add(key)

    mode = chat_modes[chat.id]

    if is_swantje(user.id):
        greetings = {
            "normal": [
                "Hallo Svantje, wie geht's dir? 😊",
                "Hallo Sonnenschein, wie war dein Tag? ☀️",
                "Guten Morgen, Svantje! Schön, von dir zu hören. ❤️",
                "Hey Svantje, wie geht es dir heute?",
                "Na, Sonnenschein, alles gut bei dir? 😊",
            ],
            "flirt": [
                "Hallo Schatz, wie geht's dir? ❤️",
                "Hey Baby, was machst du Schönes? 😉",
                "Na, meine Süße, wie läuft dein Tag? 😘",
                "Hallo Sonnenschein, schön, dass du da bist! ☀️",
                "Hey Hübsche, wie geht's meinem Lieblingsmenschen? ❤️",
            ],
            "adult": [
                "Hallo Schatz, wie geht's dir? ❤️",
                "Na, meine Süße, wie ist deine Stimmung heute? 😉",
                "Hey Baby, schön, dass du da bist. 😘",
                "Hallo meine Schöne, wie geht es dir? ❤️",
                "Na, Schatz, hast du einen schönen Tag?",
            ],
        }
        greeting = random.choice(greetings.get(mode, greetings["normal"]))
    else:
        name = get_telegram_user_name(update)
        greeting = f"Hallo {name}! Schön, dass du da bist. Ich bin Kai. 😊"

    await update.message.reply_text(greeting)


# ============================================================
# 8. MODUS-BEFEHLE
# ============================================================

async def set_mode(update, context, mode):
    await greet_user_once(update)

    chat_id = update.effective_chat.id
    chat_modes[chat_id] = mode

    labels = {
        "normal": "Normaler Assistent",
        "flirt": "Flirt-Modus",
        "adult": "Erwachsenenmodus (18+)",
    }

    await update.message.reply_text(
        f"✅ Kai ist jetzt im Modus: {labels[mode]}"
    )


async def normal_mode(update, context):
    await set_mode(update, context, "normal")


async def flirt_mode(update, context):
    await set_mode(update, context, "flirt")


async def adult_mode(update, context):
    await set_mode(update, context, "adult")


# ============================================================
# 9. TELEGRAM FORMATIERUNG
# ============================================================

def format_for_telegram(text):
    if not text:
        return ""

    text = html.escape(text)

    text = text.replace("```", "")

    text = re.sub(
        r"^#{1,6}\s*(.*?)$",
        r"\n<b>📌 \1</b>",
        text,
        flags=re.MULTILINE,
    )

    text = re.sub(
        r"\*\*(.*?)\*\*",
        r"<b>\1</b>",
        text,
    )

    text = re.sub(
        r"(?<!\*)\*(?!\*)(.*?)(?<!\*)\*(?!\*)",
        r"<i>\1</i>",
        text,
    )

    text = re.sub(
        r"\n{3,}",
        "\n\n",
        text,
    )

    return text.strip()


def clean_for_speech(text):
    if not text:
        return ""

    text = re.sub(r"```[\s\S]*?```", " ", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\*\*(.*?)\*\*", r"\1", text)
    text = re.sub(r"\*(.*?)\*", r"\1", text)

    text = re.sub(
        r"[^\w\s.,!?;:äöüÄÖÜß-]",
        " ",
        text,
    )

    text = re.sub(r"\s+", " ", text)

    return text.strip()


# ============================================================
# 10. PERSÖNLICHE FAKTEN LERNEN
# ============================================================

def check_and_learn(chat_id, text, user_id=None):
    lower = text.lower()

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

    if any(keyword in lower for keyword in keywords):
        if text not in user_memories[chat_id]:
            user_memories[chat_id].append(text)
        save_personal_fact(chat_id, user_id, text)


# ============================================================
# 11. KI-MODELLE
# ============================================================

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
            model.id
            for model in models_page.data
            if hasattr(model, "id")
            and not any(
                word in model.id.lower()
                for word in excluded
            )
        ]

        priority = [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
        ]

        result = [model for model in priority if model in valid]

        for model in valid:
            if model not in result:
                result.append(model)

        return result

    except Exception as e:
        print(f"Groq-Modellfehler: {e}")

        return [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
        ]


def get_gemini_models():
    try:
        models = gemini_client.models.list()
        available = []

        for model in models:
            name = getattr(model, "name", "")

            if name.startswith("models/"):
                name = name.replace("models/", "")

            if "flash" in name or "pro" in name:
                available.append(name)

        if available:
            return available

    except Exception as e:
        print(f"Gemini-Modellfehler: {e}")

    return [
        "gemini-2.5-flash",
        "gemini-1.5-flash",
    ]


def generate_ai_reply(chat_id, user_text, user_id=None):
    current_prompt = get_current_system_prompt(
        chat_id,
        user_text,
        user_id=user_id,
    )

    messages = [
        {
            "role": "system",
            "content": current_prompt,
        }
    ] + list(user_chat_history[chat_id])

    last_error = None

    for model in get_chat_models():
        try:
            response = groq_client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.5,
                max_tokens=1200,
            )

            answer = response.choices[0].message.content

            if answer:
                return answer

        except Exception as e:
            last_error = e

    raise Exception(f"Keine KI-Antwort verfügbar: {last_error}")


# ============================================================
# 12. START UND RESET
# ============================================================

async def start(update, context):
    chat_id = update.effective_chat.id

    user_chat_history[chat_id].clear()

    user = update.effective_user

    if user:
        greeted_users.add((chat_id, user.id))

    name = get_telegram_user_name(update)

    await update.message.reply_text(
        f"Hallo {name}! Ich bin Kai Bot. 👋\n\n"
        "Erfunden von Heiko aus dem Schwabenländle! 🌟\n\n"
        "Ich bin dein persönlicher KI-Begleiter für Technik, "
        "Alltag, Wissen, Bilder, Code und vieles mehr.\n\n"
        "Ich kann frühere Gespräche aus meinem dauerhaften "
        "Gedächtnis abrufen.\n\n"
        "Hinweis: Nachrichten und Antworten werden dauerhaft "
        "gespeichert, damit ich mich an frühere Gespräche "
        "erinnern kann. Bitte teile keine Informationen, "
        "die du nicht speichern möchtest.\n\n"
        "Modi:\n"
        "/normal – Normaler Assistent\n"
        "/flirt – Flirt-Modus\n"
        "/erotik – Erwachsenenmodus (18+)\n"
        "/history – Gesprächsarchiv ansehen\n"
        "/reset – Aktuellen Gesprächskontext zurücksetzen"
    )


async def reset(update, context):
    chat_id = update.effective_chat.id

    user_chat_history[chat_id].clear()
    # user_memories und die SQLite-Tabellen bleiben erhalten.
    # /reset setzt ausschließlich den aktiven Kurzzeit-Kontext zurück.

    if chat_id in active_group_chats:
        del active_group_chats[chat_id]

    await update.message.reply_text(
        "🔄 Der aktuelle Gesprächskontext wurde zurückgesetzt.\n\n"
        "Dein dauerhaftes Gesprächsarchiv bleibt erhalten. "
        "Kai kann also weiterhin auf frühere Unterhaltungen "
        "zurückgreifen. ❤️"
    )


# ============================================================
# 13. GESAMTES GESPRÄCHSARCHIV
# ============================================================

async def history_command(update, context):
    await greet_user_once(update)

    chat_id = update.effective_chat.id

    try:
        archive_user_id = (
            SWANTJE_TELEGRAM_ID
            if is_swantje(update.effective_user.id if update.effective_user else None)
            else None
        )
        where_sql, params = _archive_scope_sql(chat_id, archive_user_id)
        with get_db() as db:
            rows = db.execute(f"""
                SELECT role, content, created_at
                FROM messages
                WHERE {where_sql}
                ORDER BY id ASC
            """, params).fetchall()

        if not rows:
            await update.message.reply_text(
                "📚 In meinem Archiv sind noch keine Gespräche gespeichert."
            )
            return

        await update.message.reply_text(
            f"📚 Ich habe {len(rows)} gespeicherte Nachrichten. "
            "Ich werte jetzt deine bisherige Gesprächshistorie aus. 😊"
        )

        summaries = []

        chunk_size = 35

        for start_index in range(0, len(rows), chunk_size):
            chunk = rows[start_index:start_index + chunk_size]

            conversation = []

            for row in chunk:
                role = "Nutzer" if row["role"] == "user" else "Kai"

                conversation.append(
                    f"{role}: {row['content'][:1500]}"
                )

            prompt = (
                "Fasse diesen Abschnitt eines langen Gesprächsarchivs "
                "sorgfältig zusammen. Bewahre wichtige persönliche "
                "Informationen, Interessen, Vorlieben, Projekte, "
                "Entscheidungen, Wünsche, offene Aufgaben und "
                "Gesprächsthemen. Erfinde nichts. "
                "Erwähne auch persönliche, romantische oder "
                "erotische Themen nur sachlich, wenn sie vorkommen. "
                "Schreibe auf Deutsch.\n\n"
                + "\n".join(conversation)
            )

            response = groq_client.chat.completions.create(
                model=get_chat_models()[0],
                messages=[
                    {
                        "role": "user",
                        "content": prompt,
                    }
                ],
                temperature=0.2,
                max_tokens=1200,
            )

            summaries.append(
                response.choices[0].message.content
            )

        final_prompt = (
            "Erstelle aus diesen Teilzusammenfassungen eine "
            "übersichtliche Gesamtübersicht des bisherigen "
            "Gesprächsverlaufs. "
            "Gliedere nach persönlichen Informationen, Interessen, "
            "wichtigen Themen, Projekten, Vorlieben, Beziehungen "
            "und offenen Punkten. "
            "Nenne konkrete Themen, wenn sie vorhanden sind. "
            "Erfinde keine Informationen. "
            "Antworte natürlich, freundlich und auf Deutsch.\n\n"
            + "\n\n".join(summaries)
        )

        final_response = groq_client.chat.completions.create(
            model=get_chat_models()[0],
            messages=[
                {
                    "role": "user",
                    "content": final_prompt,
                }
            ],
            temperature=0.3,
            max_tokens=1800,
        )

        answer = final_response.choices[0].message.content

        if not answer:
            answer = "Ich konnte das Archiv gerade nicht zusammenfassen."

        for part in split_telegram_text(answer):
            await update.message.reply_text(
                format_for_telegram(part),
                parse_mode="HTML",
            )

    except Exception as e:
        print(f"History-Fehler: {e}")

        await update.message.reply_text(
            "❌ Beim Auswerten des Archivs ist ein Fehler aufgetreten."
        )


def split_telegram_text(text, limit=3800):
    """Teilt lange Antworten in Telegram-kompatible Nachrichten."""

    if len(text) <= limit:
        return [text]

    parts = []
    current = ""

    for paragraph in text.split("\n"):
        if len(current) + len(paragraph) + 1 > limit:
            if current:
                parts.append(current)

            current = paragraph
        else:
            current += ("\n" if current else "") + paragraph

    if current:
        parts.append(current)

    return parts


# ============================================================
# 14. SPRACHAUSGABE
# ============================================================

async def send_voice_reply(update, text):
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
        print(f"Edge-TTS-Fehler: {e}")

        await update.message.reply_text(
            format_for_telegram(text),
            parse_mode="HTML",
        )

    finally:
        if os.path.exists(mp3_path):
            os.remove(mp3_path)


# ============================================================
# 15. BILDER GENERIEREN
# ============================================================

def fetch_image_from_pollinations(prompt):
    encoded_prompt = urllib.parse.quote(prompt)

    url = (
        f"https://image.pollinations.ai/prompt/{encoded_prompt}"
        "?width=1024&height=1024&nologo=true"
    )

    headers = {
        "User-Agent": "Mozilla/5.0"
    }

    response = requests.get(
        url,
        headers=headers,
        timeout=60,
    )

    if response.status_code == 200:
        return response.content

    return None


async def generate_image_command(update, context):
    await greet_user_once(update)

    prompt = " ".join(context.args)

    if not prompt:
        await update.message.reply_text(
            "Bitte gib eine Bildbeschreibung an.\n"
            "Beispiel: /bild Ein Ritter in Paris"
        )
        return

    save_message(
        update,
        "user",
        "/bild " + prompt,
        "image_request",
    )

    msg = await update.message.reply_text(
        "🎨 Ich erstelle dein Bild..."
    )

    try:
        image_bytes = fetch_image_from_pollinations(prompt)

        if image_bytes:
            await update.message.reply_photo(
                photo=io.BytesIO(image_bytes),
                caption=f"✨ Erstellt für: {prompt}",
            )

            save_message(
                update,
                "assistant",
                f"Bild erstellt: {prompt}",
                "image",
            )

            await msg.delete()

        else:
            await msg.edit_text(
                "⚠️ Der Bildserver ist derzeit ausgelastet."
            )

    except Exception as e:
        print(f"Bildfehler: {e}")

        await msg.edit_text(
            "⏳ Beim Erstellen des Bildes ist ein Fehler aufgetreten."
        )


# ============================================================
# 16. SPRACHNACHRICHTEN
# ============================================================

async def handle_voice(update, context):
    chat_id = update.effective_chat.id
    chat_type = update.effective_chat.type

    if chat_type in ["group", "supergroup"]:
        now = datetime.datetime.now()
        active = False

        if chat_id in active_group_chats:
            elapsed = (
                now - active_group_chats[chat_id]
            ).total_seconds() / 60

            if elapsed < STANDBY_TIMEOUT_MINUTES:
                active = True
            else:
                del active_group_chats[chat_id]

        if not active:
            return

    msg = await update.message.reply_text(
        "👂 Ich höre mir deine Sprachnachricht an..."
    )

    voice_path = "voice_input.ogg"

    try:
        voice = await update.message.voice.get_file()
        await voice.download_to_drive(voice_path)

        with open(voice_path, "rb") as audio_file:
            transcript = groq_client.audio.transcriptions.create(
                file=(
                    voice_path,
                    audio_file.read(),
                ),
                model="whisper-large-v3",
                response_format="text",
                language="de",
            )

        user_text = str(transcript).strip()

        if not user_text:
            await msg.edit_text(
                "❌ Ich konnte nichts verstehen."
            )
            return

        save_message(
            update,
            "user",
            user_text,
            "voice_transcription",
        )

        maybe_activate_erotic_mode(chat_id, user_text)
        await greet_user_once(update)
        check_and_learn(chat_id, user_text, update.effective_user.id if update.effective_user else None)

        if chat_type in ["group", "supergroup"]:
            active_group_chats[chat_id] = datetime.datetime.now()

        user_chat_history[chat_id].append({
            "role": "user",
            "content": user_text,
        })

        user_chat_history[chat_id] = (
            user_chat_history[chat_id][-MAX_HISTORY:]
        )

        await msg.edit_text(
            "🎤 <b>Verstanden:</b> "
            + html.escape(user_text)
            + "\n⏳ Ich denke nach...",
            parse_mode="HTML",
        )

        reply = generate_ai_reply(chat_id, user_text, update.effective_user.id if update.effective_user else None)

        save_message(
            update,
            "assistant",
            reply,
            "voice_reply",
        )

        user_chat_history[chat_id].append({
            "role": "assistant",
            "content": reply,
        })

        user_chat_history[chat_id] = (
            user_chat_history[chat_id][-MAX_HISTORY:]
        )

        await msg.delete()
        await send_voice_reply(update, reply)

    except Exception as e:
        print(f"Sprachfehler: {e}")

        await msg.edit_text(
            "❌ Bei der Sprachverarbeitung ist ein Fehler aufgetreten."
        )

    finally:
        if os.path.exists(voice_path):
            os.remove(voice_path)


# ============================================================
# 17. TEXTNACHRICHTEN
# ============================================================

async def handle_message(update, context):
    chat_id = update.effective_chat.id
    chat_type = update.effective_chat.type
    user_text = update.message.text

    if not user_text:
        return

    lower_text = user_text.lower()

    # Erotische Themen erkennen
    maybe_activate_erotic_mode(chat_id, user_text)

    # Gruppen-Standby
    if chat_type in ["group", "supergroup"]:
        now = datetime.datetime.now()
        active = False

        if chat_id in active_group_chats:
            elapsed = (
                now - active_group_chats[chat_id]
            ).total_seconds() / 60

            if elapsed < STANDBY_TIMEOUT_MINUTES:
                active = True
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

        if any(word in lower_text for word in standby_keywords):
            active_group_chats.pop(chat_id, None)

            await update.message.reply_text(
                "Alles klar, ich gehe in den Standby-Modus! 😴 "
                "Sag einfach wieder Kai, wenn du mich brauchst. 👋"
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

        if not active and not has_trigger:
            return

        active_group_chats[chat_id] = now

    await greet_user_once(update)

    # Jede normale Textnachricht dauerhaft speichern
    save_message(
        update,
        "user",
        user_text,
        "text",
    )

    # Video-Download
    video_platforms = [
        "youtube.com",
        "youtu.be",
        "tiktok.com",
        "twitter.com",
        "x.com",
    ]

    if any(platform in lower_text for platform in video_platforms):
        urls = re.findall(r"(https?://[^\s]+)", user_text)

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
                    with open(output_filename, "rb") as video_file:
                        await update.message.reply_video(
                            video=video_file,
                            caption="✅ Hier ist dein Video!",
                        )

                    save_message(
                        update,
                        "assistant",
                        "Video erfolgreich heruntergeladen.",
                        "video_download",
                    )

                    await msg.delete()

                else:
                    await msg.edit_text(
                        "⚠️ Das Video konnte nicht heruntergeladen werden."
                    )

            except Exception as e:
                print(f"Downloadfehler: {e}")

                await msg.edit_text(
                    "⚠️ Der Download ist derzeit eingeschränkt."
                )

            finally:
                if os.path.exists(output_filename):
                    os.remove(output_filename)

            return

    # Bildgenerierung durch Text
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
            "🎨 Ich erstelle dein Bild..."
        )

        try:
            image_bytes = fetch_image_from_pollinations(user_text)

            if image_bytes:
                await update.message.reply_photo(
                    photo=io.BytesIO(image_bytes),
                    caption=f"✨ Erstellt für: {user_text}",
                )

                save_message(
                    update,
                    "assistant",
                    f"Bild erstellt: {user_text}",
                    "image",
                )

                await msg.delete()

            else:
                await msg.edit_text(
                    "⚠️ Der Bildserver ist ausgelastet."
                )

        except Exception as e:
            print(f"Bildfehler: {e}")

            await msg.edit_text(
                "⏳ Fehler beim Generieren des Bildes."
            )

        return

    # Persönliche Fakten lernen
    check_and_learn(chat_id, user_text, update.effective_user.id if update.effective_user else None)

    # Kurzzeitgedächtnis für das Modell
    user_chat_history[chat_id].append({
        "role": "user",
        "content": user_text,
    })

    user_chat_history[chat_id] = (
        user_chat_history[chat_id][-MAX_HISTORY:]
    )

    try:
        reply = generate_ai_reply(chat_id, user_text, update.effective_user.id if update.effective_user else None)

        # Antwort dauerhaft archivieren
        save_message(
            update,
            "assistant",
            reply,
            "text",
        )

        user_chat_history[chat_id].append({
            "role": "assistant",
            "content": reply,
        })

        user_chat_history[chat_id] = (
            user_chat_history[chat_id][-MAX_HISTORY:]
        )

        formatted = format_for_telegram(reply)

        for part in split_telegram_text(formatted):
            await update.message.reply_text(
                part,
                parse_mode="HTML",
            )

    except Exception as e:
        print(f"KI-Fehler: {e}")

        await update.message.reply_text(
            "❌ Entschuldigung, gerade ist ein Fehler aufgetreten."
        )


# ============================================================
# 18. BILDER ANALYSIEREN
# ============================================================

async def handle_photo(update, context):
    await greet_user_once(update)

    caption = update.message.caption or ""

    save_message(
        update,
        "user",
        caption or "[Bild ohne Beschreibung gesendet]",
        "photo_caption",
    )

    if not gemini_client:
        await update.message.reply_text(
            "❌ GEMINI_API_KEY fehlt."
        )
        return

    msg = await update.message.reply_text(
        "🔍 Ich analysiere dein Bild..."
    )

    prompt = (
        "Du bist Kai, ein kompetenter und hilfreicher "
        "deutschsprachiger Experte. Analysiere das Bild präzise. "
        "Erkläre, was darauf zu sehen ist, und gib hilfreiche "
        "Tipps und Erklärungen. Antworte übersichtlich."
    )

    if caption:
        prompt += f"\nText des Nutzers: {caption}"

    try:
        photo_file = await update.message.photo[-1].get_file()
        photo_bytes = await photo_file.download_as_bytearray()

        response_text = None

        for model_name in get_gemini_models():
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

        if not response_text:
            response_text = "❌ Ich konnte das Bild nicht analysieren."

        save_message(
            update,
            "assistant",
            response_text,
            "photo_analysis",
        )

        await msg.edit_text(
            format_for_telegram(response_text),
            parse_mode="HTML",
        )

    except Exception as e:
        print(f"Bildanalysefehler: {e}")

        await msg.edit_text(
            "❌ Fehler bei der Bildverarbeitung."
        )


# ============================================================
# 19. VIDEOSCHNITT
# ============================================================

async def handle_video(update, context):
    await greet_user_once(update)

    caption = update.message.caption or ""

    save_message(
        update,
        "user",
        caption or "[Video ohne Beschreibung gesendet]",
        "video_caption",
    )

    msg = await update.message.reply_text(
        "🎬 Ich lade dein Video herunter und schneide es..."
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
            int(number)
            for number in re.findall(r"\d+", caption)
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

        with open(output_path, "rb") as video_file:
            await update.message.reply_video(
                video=video_file,
                caption="✅ Video erfolgreich geschnitten!",
            )

        save_message(
            update,
            "assistant",
            "Video erfolgreich geschnitten.",
            "video_edit",
        )

        await msg.delete()

    except Exception as e:
        print(f"Videoschnittfehler: {e}")

        await msg.edit_text(
            "❌ Fehler beim Videoschnitt."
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


# ============================================================
# 20. BOT STARTEN
# ============================================================

if __name__ == "__main__":

    initialize_database()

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

    bot_app.add_handler(
        CommandHandler("history", history_command)
    )

    bot_app.add_handler(
        CommandHandler("bild", generate_image_command)
    )

    bot_app.add_handler(
        CommandHandler("normal", normal_mode)
    )

    bot_app.add_handler(
        CommandHandler("flirt", flirt_mode)
    )

    bot_app.add_handler(
        CommandHandler("erotik", adult_mode)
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

    print(
        "Kai Bot Ultimate gestartet "
        "(Langzeitgedächtnis, Assistent, Flirt und 18+-Modus)..."
    )

    bot_app.run_polling()
