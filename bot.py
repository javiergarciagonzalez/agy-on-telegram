#!/usr/bin/env python3
# ==============================================================================
# agy-on-telegram - Lightweight Telegram Gateway for AGY (Antigravity CLI)
# ==============================================================================
import os
import sys
import re
import io
import html
import time
import json
import uuid
import wave
import shlex
import socket
import signal
import shutil
import logging
import getpass
import tempfile
import mimetypes
import subprocess
import threading
import queue
from typing import Dict, List, Optional, Tuple
import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("agy-bot")

# --- Configuration ---
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_USERS_RAW = os.getenv("ALLOWED_USER_IDS", "").strip()
ALLOWED_USERS = [u.strip() for u in ALLOWED_USERS_RAW.split(",") if u.strip()]

WORKSPACE_DIR = os.getenv("WORKSPACE_DIR", os.path.expanduser("~")).strip()

# Path resolution with cross-platform support (Linux + macOS / Homebrew)
def find_agy_binary() -> str:
    env_bin = os.getenv("AGY_BIN", "").strip()
    if env_bin:
        return env_bin
    which_bin = shutil.which("agy")
    if which_bin:
        return which_bin
    candidates = [
        os.path.expanduser("~/.local/bin/agy"),
        "/opt/homebrew/bin/agy",  # macOS Apple Silicon
        "/usr/local/bin/agy",     # macOS Intel / Linux
    ]
    for c in candidates:
        if os.path.exists(c) and os.access(c, os.X_OK):
            return c
    return os.path.expanduser("~/.local/bin/agy")

AGY_BIN = find_agy_binary()
WHISPER_ENDPOINT = os.getenv("WHISPER_ENDPOINT", "http://127.0.0.1:8765/transcribe").strip()
WYOMING_TTS_HOST = os.getenv("WYOMING_TTS_HOST", "127.0.0.1").strip()
WYOMING_TTS_PORT = int(os.getenv("WYOMING_TTS_PORT", "10200").strip() or "10200")
PROJECTS_LIST_RAW = os.getenv("PROJECTS_LIST", "").strip()
MACROS_FILE = os.getenv(
    "MACROS_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "macros.json"),
).strip()

DEFAULT_IMAGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images")
IMAGE_DIR = os.getenv("IMAGE_DIR", DEFAULT_IMAGE_DIR).strip()
os.makedirs(IMAGE_DIR, exist_ok=True)

DEFAULT_FILES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "files")
FILES_DIR = os.getenv("FILES_DIR", DEFAULT_FILES_DIR).strip()
os.makedirs(FILES_DIR, exist_ok=True)

if not TOKEN:
    logger.error("TELEGRAM_BOT_TOKEN is not set. Please configure it in your environment or .env file.")
    sys.exit(1)

BASE_URL = f"https://api.telegram.org/bot{TOKEN}"
FILE_BASE_URL = f"https://api.telegram.org/file/bot{TOKEN}"
RUNNING = True

# In-memory storage for pending audio task confirmations
# {task_id: {"text": str, "chat_id": int, "created_at": float}}
pending_audio_tasks = {}

# In-memory storage for currently running AGY tasks
# {task_id: {"task_id": str, "chat_id": int, "status_msg_id": Optional[int], "user_msg_id": Optional[int],
#            "prompt": str, "model_label": str, "created_at": float,
#            "cancel_event": threading.Event, "proc": Optional[subprocess.Popen]}}
active_tasks = {}
_active_tasks_lock = threading.Lock()

# In-memory buffer for Telegram media groups (albums) so multiple images sent
# in one message are grouped into a single AGY conversation.
MEDIA_GROUP_DEBOUNCE_SECONDS = 1.2
pending_media_groups: Dict[Tuple[int, str], dict] = {}
_media_groups_lock = threading.Lock()


def build_stop_keyboard(task_id: str) -> dict:
    """Build an inline keyboard with a Stop button for a running AGY task."""
    return {
        "inline_keyboard": [
            [{"text": "🛑 Detener", "callback_data": f"stop:{task_id}"}]
        ]
    }


def register_active_task(
    task_id: str,
    chat_id: int,
    prompt: str,
    model_label: str = "",
    status_msg_id: Optional[int] = None,
    user_msg_id: Optional[int] = None,
) -> dict:
    """Register a running AGY task so it can be cancelled via button or /stop."""
    task = {
        "task_id": task_id,
        "chat_id": chat_id,
        "status_msg_id": status_msg_id,
        "user_msg_id": user_msg_id,
        "prompt": prompt,
        "model_label": model_label,
        "created_at": time.time(),
        "cancel_event": threading.Event(),
        "proc": None,
    }
    with _active_tasks_lock:
        active_tasks[task_id] = task
    return task


def update_active_task(task_id: str, **kwargs):
    """Update fields on an active task entry."""
    with _active_tasks_lock:
        task = active_tasks.get(task_id)
        if task:
            task.update(kwargs)


def unregister_active_task(task_id: Optional[str]):
    """Remove a finished or cancelled task from the active tasks registry."""
    if not task_id:
        return
    with _active_tasks_lock:
        active_tasks.pop(task_id, None)


def get_active_tasks_for_chat(chat_id: int) -> List[dict]:
    """Return active, non-cancelled tasks belonging to chat_id."""
    with _active_tasks_lock:
        return [
            t for t in active_tasks.values()
            if t.get("chat_id") == chat_id and not t["cancel_event"].is_set()
        ]


def find_active_task_by_message(chat_id: int, message_id: int) -> Optional[dict]:
    """Find an active task matching a status or user message ID."""
    with _active_tasks_lock:
        for t in active_tasks.values():
            if t.get("chat_id") == chat_id and (
                t.get("status_msg_id") == message_id or t.get("user_msg_id") == message_id
            ):
                return t
    return None


def _terminate_process_group(proc: Optional[subprocess.Popen]):
    """Terminate a subprocess and all its child processes cleanly."""
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        return
    except Exception as e:
        logger.warning(f"Error sending SIGTERM to process {proc.pid}: {e}")

    try:
        proc.wait(timeout=2.5)
        return
    except subprocess.TimeoutExpired:
        pass
    except Exception:
        pass

    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    except Exception as e:
        logger.warning(f"Error sending SIGKILL to process {proc.pid}: {e}")


def stop_active_task(task_id: str) -> Tuple[bool, Optional[dict]]:
    """Request cancellation of an active AGY task and terminate its subprocess."""
    with _active_tasks_lock:
        task = active_tasks.get(task_id)
        if not task:
            return False, None
        task["cancel_event"].set()
        proc = task.get("proc")

    if proc is not None:
        threading.Thread(target=_terminate_process_group, args=(proc,), daemon=True).start()
    return True, task


def finish_cancelled_task(chat_id: int, status_msg_id: Optional[int]):
    """Update status message when an AGY task is stopped by the user."""
    if status_msg_id:
        edit_message(
            chat_id,
            status_msg_id,
            "🛑 **Ejecución de AGY detenida por el usuario.**",
            reply_markup={"inline_keyboard": []},
        )

# --- Persistent Model Preferences & Model Registry ---
PREFERENCES_FILE = os.getenv(
    "PREFERENCES_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "preferences.json"),
).strip()

# --- Persistent Message -> AGY Conversation Mapping ---
CONVERSATIONS_FILE = os.getenv(
    "CONVERSATIONS_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "conversations.json"),
).strip()
MAX_CONVERSATION_ENTRIES = 2000
_conversations_lock = threading.Lock()


def _load_conversations_unlocked() -> dict:
    try:
        if os.path.exists(CONVERSATIONS_FILE) and os.path.getsize(CONVERSATIONS_FILE) > 0:
            with open(CONVERSATIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception as e:
        logger.warning(f"Error loading conversations from {CONVERSATIONS_FILE}: {e}")
    return {}


def save_message_conversations(
    chat_id: int,
    message_ids: List[Optional[int]],
    conversation_id: Optional[str],
    preview: Optional[str] = None,
    workspace: Optional[str] = None,
):
    """Persistently map one or more Telegram message IDs to an AGY conversation ID."""
    if not conversation_id or not message_ids:
        return
    valid_ids = [mid for mid in message_ids if mid is not None]
    if not valid_ids:
        return

    clean_preview = None
    if preview:
        clean_preview = " ".join(preview.split())[:80]

    with _conversations_lock:
        data = _load_conversations_unlocked()
        now = time.time()
        for mid in valid_ids:
            entry = {
                "conversation_id": conversation_id,
                "updated_at": now,
            }
            if clean_preview:
                entry["preview"] = clean_preview
            if workspace:
                entry["workspace"] = workspace
            data[f"{chat_id}:{mid}"] = entry

        if len(data) > MAX_CONVERSATION_ENTRIES:
            sorted_items = sorted(
                data.items(),
                key=lambda item: item[1].get("updated_at", 0) if isinstance(item[1], dict) else 0,
                reverse=True,
            )
            data = dict(sorted_items[:MAX_CONVERSATION_ENTRIES])

        try:
            tmp_path = f"{CONVERSATIONS_FILE}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, CONVERSATIONS_FILE)
        except Exception as e:
            logger.warning(f"Error saving conversations to {CONVERSATIONS_FILE}: {e}")


def _extract_transcript_preview(conversation_id: str) -> Optional[str]:
    """Read the first user request from AGY's local transcript log if available."""
    brain_root = os.path.expanduser(os.getenv("AGY_BRAIN_DIR", "~/.gemini/antigravity-cli/brain"))
    transcript_path = os.path.join(brain_root, conversation_id, ".system_generated", "logs", "transcript.jsonl")
    if not os.path.isfile(transcript_path):
        return None
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="ignore") as f:
            for _ in range(15):
                line = f.readline()
                if not line:
                    break
                try:
                    evt = json.loads(line)
                except Exception:
                    continue
                if evt.get("type") == "USER_INPUT" or evt.get("source") == "USER_EXPLICIT":
                    raw = evt.get("content") or ""
                    m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", raw)
                    text = m.group(1) if m else raw
                    # Strip any remaining metadata tags
                    text = re.sub(r"<[A-Z_]+>[\s\S]*?</[A-Z_]+>", "", text).strip()
                    clean = " ".join(text.split())
                    if clean:
                        if "y solicita lo siguiente:" in clean:
                            after = clean.split("y solicita lo siguiente:", 1)[1].strip()
                            clean = f"🖼️ {after}" if after else "🖼️ Imagen/Archivo adjunto"
                        elif clean.startswith("El usuario ha compartido una imagen"):
                            clean = "🖼️ Imagen adjunta"
                        elif clean.startswith("El usuario ha compartido un archivo"):
                            clean = "📎 Archivo adjunto"
                        return clean[:90]
    except Exception:
        pass
    return None


def list_recent_conversations(chat_id: int, limit: int = 8) -> List[dict]:
    """Return the most recent unique AGY conversations for a chat."""
    prefix = f"{chat_id}:"
    with _conversations_lock:
        data = _load_conversations_unlocked()

    by_conv: Dict[str, dict] = {}
    for key, val in data.items():
        if not key.startswith(prefix) or not isinstance(val, dict):
            continue
        cid = val.get("conversation_id")
        if not cid:
            continue
        ts = float(val.get("updated_at", 0) or 0)
        existing = by_conv.get(cid)
        if not existing or ts > existing["updated_at"]:
            by_conv[cid] = {
                "conversation_id": cid,
                "updated_at": ts,
                "preview": val.get("preview") or (existing.get("preview") if existing else None),
                "workspace": val.get("workspace") or (existing.get("workspace") if existing else None),
            }
        elif existing:
            if not existing.get("preview") and val.get("preview"):
                existing["preview"] = val.get("preview")
            if not existing.get("workspace") and val.get("workspace"):
                existing["workspace"] = val.get("workspace")

    sessions = sorted(by_conv.values(), key=lambda x: x["updated_at"], reverse=True)[:limit]
    for s in sessions:
        if not s.get("preview"):
            s["preview"] = _extract_transcript_preview(s["conversation_id"])
    return sessions


def get_conversation_for_message(chat_id: int, message_id: Optional[int]) -> Optional[str]:
    """Look up the AGY conversation ID associated with a given Telegram message ID."""
    if message_id is None:
        return None
    with _conversations_lock:
        data = _load_conversations_unlocked()
        entry = data.get(f"{chat_id}:{message_id}")
        if isinstance(entry, dict):
            return entry.get("conversation_id")
        if isinstance(entry, str):
            return entry
    return None


def get_replied_conversation_id(msg: dict) -> Optional[str]:
    """If msg is a Telegram reply to a tracked message, return its AGY conversation ID."""
    reply_to = msg.get("reply_to_message")
    if not isinstance(reply_to, dict):
        return None
    chat_id = msg.get("chat", {}).get("id")
    replied_msg_id = reply_to.get("message_id")
    if chat_id is None or replied_msg_id is None:
        return None
    return get_conversation_for_message(chat_id, replied_msg_id)

DEFAULT_MODELS = [
    ("gemini-4-argon-medium", "Gemini 4 Argon (Medium)"),
    ("gemini-4-argon-high", "Gemini 4 Argon (High)"),
    ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
    ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
    ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low)"),
    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
    ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"),
]

MODELS_CACHE = {"models": [], "timestamp": 0.0}


def load_preferences() -> dict:
    try:
        if os.path.exists(PREFERENCES_FILE) and os.path.getsize(PREFERENCES_FILE) > 0:
            with open(PREFERENCES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logger.warning(f"Error loading preferences from {PREFERENCES_FILE}: {e}")
    return {}


def save_preferences(prefs: dict):
    try:
        tmp_path = f"{PREFERENCES_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(prefs, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, PREFERENCES_FILE)
    except Exception as e:
        logger.error(f"Error saving preferences to {PREFERENCES_FILE}: {e}")


def get_available_models() -> List[Tuple[str, str]]:
    """Fetch available models from AGY CLI, with caching and fallback."""
    now = time.time()
    if MODELS_CACHE["models"] and (now - MODELS_CACHE["timestamp"] < 3600):
        return MODELS_CACHE["models"]

    try:
        res = subprocess.run(
            [AGY_BIN, "models"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0 and res.stdout.strip():
            models = []
            for line in res.stdout.strip().splitlines():
                parts = line.split("\t", 1)
                if len(parts) == 2:
                    models.append((parts[0].strip(), parts[1].strip()))
                elif len(parts) == 1 and parts[0].strip():
                    models.append((parts[0].strip(), parts[0].strip()))
            if models:
                MODELS_CACHE["models"] = models
                MODELS_CACHE["timestamp"] = now
                return models
    except Exception as e:
        logger.warning(f"Failed to fetch models from AGY CLI: {e}")

    if not MODELS_CACHE["models"]:
        MODELS_CACHE["models"] = DEFAULT_MODELS
        MODELS_CACHE["timestamp"] = now
    return MODELS_CACHE["models"]


def get_current_model(chat_id: Optional[int] = None) -> str:
    """Retrieve persisted model for this chat or global default."""
    prefs = load_preferences()
    if chat_id is not None:
        chat_model = prefs.get("chat_models", {}).get(str(chat_id))
        if chat_model:
            return chat_model
    default_model = prefs.get("default_model")
    if default_model:
        return default_model
    return "gemini-3.8-flash-medium"


def set_current_model(model_id: str, chat_id: Optional[int] = None):
    """Persist chosen model for chat and global default."""
    prefs = load_preferences()
    prefs["default_model"] = model_id
    if chat_id is not None:
        if "chat_models" not in prefs:
            prefs["chat_models"] = {}
        prefs["chat_models"][str(chat_id)] = model_id
    save_preferences(prefs)
    logger.info(f"Model updated to '{model_id}' (chat_id={chat_id})")


def get_model_label(model_id: str) -> str:
    """Return friendly label for a model ID."""
    for m_id, label in get_available_models():
        if m_id == model_id:
            return label
    return model_id


def build_model_selection_message(chat_id: int) -> Tuple[str, dict]:
    """Build message and inline keyboard for model selection."""
    current_model = get_current_model(chat_id)
    models = get_available_models()
    current_label = get_model_label(current_model)

    text = (
        f"🤖 **Selección de Modelo de AGY**\n\n"
        f"• **Modelo actual:** `{current_label}` (`{current_model}`)\n\n"
        f"Toca un modelo de la lista para activarlo. Esta selección se recordará tanto para **nuevos chats** como para **continuaciones** (`/c`):\n"
    )

    keyboard_buttons = []
    for m_id, label in models:
        is_active = (m_id == current_model)
        btn_text = f"✅ {label}" if is_active else label
        keyboard_buttons.append([{"text": btn_text, "callback_data": f"set_model:{m_id}"}])

    keyboard = {"inline_keyboard": keyboard_buttons}
    return text, keyboard


def get_available_projects() -> List[Tuple[str, str]]:
    """Discover available workspace/project directories without hardcoding personal paths."""
    projects: List[Tuple[str, str]] = [(WORKSPACE_DIR, f"🏠 Base ({os.path.basename(WORKSPACE_DIR) or WORKSPACE_DIR})")]
    seen = {os.path.abspath(WORKSPACE_DIR)}

    if PROJECTS_LIST_RAW:
        for raw_p in PROJECTS_LIST_RAW.split(","):
            p = os.path.abspath(os.path.expanduser(raw_p.strip()))
            if p and os.path.isdir(p) and p not in seen:
                seen.add(p)
                projects.append((p, f"📁 {os.path.basename(p)}"))
        return projects

    try:
        entries = sorted(os.listdir(WORKSPACE_DIR), key=str.lower)
        for name in entries:
            if name.startswith("."):
                continue
            full = os.path.abspath(os.path.join(WORKSPACE_DIR, name))
            if full in seen or not os.path.isdir(full):
                continue
            if os.path.isdir(os.path.join(full, ".git")):
                seen.add(full)
                projects.append((full, f"📁 {name}"))
    except Exception as e:
        logger.warning(f"Error discovering projects in {WORKSPACE_DIR}: {e}")

    return projects


def get_current_workspace(chat_id: Optional[int] = None) -> str:
    """Return the active workspace directory for this chat."""
    prefs = load_preferences()
    if chat_id is not None:
        ws = prefs.get("chat_workspaces", {}).get(str(chat_id))
        if ws and os.path.isdir(ws):
            return ws
    return WORKSPACE_DIR


def set_current_workspace(path: str, chat_id: Optional[int] = None):
    """Persist chosen workspace directory for this chat."""
    prefs = load_preferences()
    if chat_id is not None:
        prefs.setdefault("chat_workspaces", {})[str(chat_id)] = path
    else:
        prefs["default_workspace"] = path
    save_preferences(prefs)
    logger.info(f"Workspace updated to '{path}' (chat_id={chat_id})")


def get_workspace_label(path: str) -> str:
    if os.path.abspath(path) == os.path.abspath(WORKSPACE_DIR):
        return f"Base ({os.path.basename(WORKSPACE_DIR) or WORKSPACE_DIR})"
    return os.path.basename(path) or path


def build_project_selection_message(chat_id: int) -> Tuple[str, dict]:
    """Build message and inline keyboard for workspace/project selection."""
    current_ws = os.path.abspath(get_current_workspace(chat_id))
    projects = get_available_projects()
    current_label = get_workspace_label(current_ws)

    text = (
        f"📂 **Selección de Proyecto / Workspace**\n\n"
        f"• **Actual:** `{current_label}`\n"
        f"• **Ruta:** `{current_ws}`\n\n"
        f"Toca un proyecto para que las próximas ejecuciones de AGY arranquen directamente en esa carpeta:"
    )

    keyboard_buttons = []
    for idx, (path, label) in enumerate(projects[:20]):
        is_active = (os.path.abspath(path) == current_ws)
        btn_text = f"✅ {label}" if is_active else label
        keyboard_buttons.append([{"text": btn_text, "callback_data": f"set_project:{idx}"}])

    return text, {"inline_keyboard": keyboard_buttons}


def get_active_conversation(chat_id: int) -> Optional[str]:
    prefs = load_preferences()
    return prefs.get("chat_active_conversations", {}).get(str(chat_id))


def set_active_conversation(chat_id: int, conversation_id: Optional[str]):
    prefs = load_preferences()
    convs = prefs.setdefault("chat_active_conversations", {})
    if conversation_id:
        convs[str(chat_id)] = conversation_id
    else:
        convs.pop(str(chat_id), None)
    save_preferences(prefs)


def get_voice_enabled(chat_id: int) -> bool:
    prefs = load_preferences()
    return bool(prefs.get("chat_voice_replies", {}).get(str(chat_id), False))


def set_voice_enabled(chat_id: int, enabled: bool):
    prefs = load_preferences()
    prefs.setdefault("chat_voice_replies", {})[str(chat_id)] = bool(enabled)
    save_preferences(prefs)


def _format_relative_age(ts: float) -> str:
    if not ts:
        return "?"
    diff = max(0, int(time.time() - ts))
    if diff < 60:
        return f"hace {diff}s"
    if diff < 3600:
        return f"hace {diff // 60}m"
    if diff < 86400:
        return f"hace {diff // 3600}h"
    return f"hace {diff // 86400}d"


def build_sessions_message(chat_id: int) -> Tuple[str, dict]:
    """Build recent sessions list with inline activation buttons."""
    sessions = list_recent_conversations(chat_id, limit=8)
    pinned = get_active_conversation(chat_id)
    if not sessions:
        return (
            "💬 **Sesiones recientes**\n\n"
            "Todavía no hay conversaciones registradas para este chat.",
            {"inline_keyboard": []},
        )

    lines = [
        "💬 **Sesiones recientes**\n"
        "Toca una sesión para fijarla: tus próximos mensajes continuarán ese hilo automáticamente (usa `/new` para volver a chat nuevo):\n"
    ]
    buttons = []
    for idx, s in enumerate(sessions, 1):
        cid = s["conversation_id"]
        age = _format_relative_age(s["updated_at"])
        preview = s.get("preview") or f"Sesión {cid[:8]}"
        if len(preview) > 68:
            preview = preview[:68] + "..."
        ws_tag = f" · `{get_workspace_label(s['workspace'])}`" if s.get("workspace") else ""
        active_mark = "✅ " if cid == pinned else ""
        lines.append(f"{idx}. {active_mark}**{age}**{ws_tag}\n   _{preview}_")
        btn_label = f"{'✅ ' if cid == pinned else ''}#{idx} ({age}): {preview[:28]}"
        buttons.append([{"text": btn_label, "callback_data": f"set_session:{cid}"}])

    if pinned:
        buttons.append([{"text": "🧹 Desfijar sesión activa", "callback_data": "set_session:clear"}])

    return "\n".join(lines), {"inline_keyboard": buttons}


def handle_signal(sig, frame):
    global RUNNING
    logger.info(f"Received signal {sig}, shutting down...")
    RUNNING = False


signal.signal(signal.SIGINT, handle_signal)
signal.signal(signal.SIGTERM, handle_signal)


def _clean_table_cell(cell: str) -> str:
    """Strip inline markdown syntax inside table cells so ASCII column alignment stays accurate."""
    c = cell.strip()
    c = re.sub(r"\[`?([^`\]]+)`?\]\([^)\s]+\)", r"\1", c)
    c = re.sub(r"\*\*(.+?)\*\*", r"\1", c)
    c = re.sub(r"`([^`]+)`", r"\1", c)
    return c


def _format_markdown_table(table_lines: List[str]) -> str:
    """Convert a Markdown pipe table into an aligned monospace <pre> block for Telegram."""
    rows = []
    for line in table_lines:
        stripped = line.strip()
        if re.match(r"^\|[\s:|-]+\|$", stripped):
            continue
        cells = [_clean_table_cell(c) for c in stripped.strip("|").split("|")]
        rows.append(cells)

    if not rows:
        return html.escape("\n".join(table_lines))

    num_cols = max(len(r) for r in rows)
    col_widths = [0] * num_cols
    for r in rows:
        for i, val in enumerate(r):
            col_widths[i] = max(col_widths[i], len(val))

    formatted_lines = []
    for r_idx, r in enumerate(rows):
        padded = [
            (r[i] if i < len(r) else "").ljust(col_widths[i])
            for i in range(num_cols)
        ]
        formatted_lines.append(" │ ".join(padded).rstrip())
        if r_idx == 0 and len(rows) > 1:
            sep = "─┼─".join("─" * w for w in col_widths)
            formatted_lines.append(sep)

    return f"<pre>{html.escape(chr(10).join(formatted_lines))}</pre>"


def markdown_to_telegram_html(text: str) -> str:
    """
    Convert GitHub-Flavored Markdown (as emitted by AGY) into clean Telegram HTML.
    - Strips unsupported file:// links into monospace <code> tags while preserving http(s):// links.
    - Converts headings (#, ##, ###), bold (**), italic (* / _), strikethrough (~~),
      fenced code blocks (```), inline code (`), blockquotes (>), task lists, bullets, and tables.
    """
    if not text:
        return ""

    placeholders: List[str] = []

    def add_placeholder(html_fragment: str) -> str:
        idx = len(placeholders)
        placeholders.append(html_fragment)
        return f"\x00TGPH{idx}END\x00"

    # 1. Extract fenced code blocks: ```lang\n...\n```
    def replace_fenced_code(m: re.Match) -> str:
        lang = (m.group(1) or "").strip()
        code = m.group(2)
        if code.startswith("\n"):
            code = code[1:]
        code = code.rstrip("\n")
        escaped_code = html.escape(code)
        if lang:
            return add_placeholder(
                f'<pre><code class="language-{html.escape(lang, quote=True)}">{escaped_code}</code></pre>'
            )
        return add_placeholder(f"<pre><code>{escaped_code}</code></pre>")

    text = re.sub(r"```([a-zA-Z0-9_+-]*)[ \t]*\n?(.*?)```", replace_fenced_code, text, flags=re.DOTALL)

    # 2. Extract Markdown pipe tables into aligned <pre> blocks
    lines = text.splitlines()
    out_lines: List[str] = []
    i = 0
    while i < len(lines):
        if (
            lines[i].strip().startswith("|")
            and lines[i].strip().endswith("|")
            and i + 1 < len(lines)
            and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1])
        ):
            table_buf = [lines[i], lines[i + 1]]
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                table_buf.append(lines[i])
                i += 1
            out_lines.append(add_placeholder(_format_markdown_table(table_buf)))
        else:
            out_lines.append(lines[i])
            i += 1
    text = "\n".join(out_lines)

    # 3. Extract links wrapping inline code: [`symbol`](url)
    def replace_code_link(m: re.Match) -> str:
        label = m.group(1).strip()
        url = m.group(2).strip()
        if url.startswith(("http://", "https://", "tg://")):
            return add_placeholder(
                f'<a href="{html.escape(url, quote=True)}"><code>{html.escape(label)}</code></a>'
            )
        return add_placeholder(f"<code>{html.escape(label)}</code>")

    text = re.sub(r"\[`([^`\n]+)`\]\(([^)\s]+)\)", replace_code_link, text)

    # 4. Extract inline code spans: `code`
    def replace_inline_code(m: re.Match) -> str:
        return add_placeholder(f"<code>{html.escape(m.group(1))}</code>")

    text = re.sub(r"`([^`\n]+)`", replace_inline_code, text)

    # 5. Extract standard Markdown links: [label](url)
    def replace_standard_link(m: re.Match) -> str:
        label = m.group(1).strip().strip("`")
        url = m.group(2).strip()
        if url.startswith(("http://", "https://", "tg://")):
            return add_placeholder(
                f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>'
            )
        return add_placeholder(f"<code>{html.escape(label)}</code>")

    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", replace_standard_link, text)

    # 6. Escape remaining raw HTML characters
    text = html.escape(text, quote=False)

    # 7. Process line-level elements (blockquotes, headings, lists, horizontal rules)
    raw_lines = text.splitlines()
    processed_lines: List[str] = []
    quote_buffer: List[str] = []

    alert_map = {
        "[!NOTE]": "ℹ️ <b>Nota</b>",
        "[!TIP]": "💡 <b>Consejo</b>",
        "[!IMPORTANT]": "📌 <b>Importante</b>",
        "[!WARNING]": "⚠️ <b>Aviso</b>",
        "[!CAUTION]": "🚨 <b>Precaución</b>",
    }

    def flush_quote():
        if quote_buffer:
            content = "\n".join(quote_buffer).strip()
            processed_lines.append(f"<blockquote>{content}</blockquote>")
            quote_buffer.clear()

    for line in raw_lines:
        q_match = re.match(r"^\s*&gt;\s?(.*)$", line)
        if q_match:
            q_content = q_match.group(1)
            for tag, replacement in alert_map.items():
                if q_content.strip().startswith(tag):
                    rest = q_content.strip()[len(tag):].strip()
                    q_content = f"{replacement}\n{rest}" if rest else replacement
                    break
            quote_buffer.append(q_content)
            continue
        else:
            flush_quote()

        # Horizontal rules
        if re.match(r"^\s*(?:-\s*){3,}$|^\s*(?:\*\s*){3,}$|^\s*(?:_\s*){3,}$", line):
            processed_lines.append("────────────────────")
            continue

        # Headings
        h1 = re.match(r"^#\s+(.+)$", line)
        if h1:
            processed_lines.append(f"\n📌 <b>{h1.group(1).strip('* ')}</b>")
            continue
        h2 = re.match(r"^##\s+(.+)$", line)
        if h2:
            processed_lines.append(f"\n🔹 <b>{h2.group(1).strip('* ')}</b>")
            continue
        h3 = re.match(r"^###\s+(.+)$", line)
        if h3:
            processed_lines.append(f"\n▸ <b>{h3.group(1).strip('* ')}</b>")
            continue
        h4 = re.match(r"^#{4,6}\s+(.+)$", line)
        if h4:
            processed_lines.append(f"• <b>{h4.group(1).strip('* ')}</b>")
            continue

        # Task lists
        task_done = re.match(r"^(\s*)[-*]\s+\[[xX]\]\s+(.+)$", line)
        if task_done:
            indent = "  " * (len(task_done.group(1)) // 2)
            processed_lines.append(f"{indent}✅ {task_done.group(2)}")
            continue
        task_todo = re.match(r"^(\s*)[-*]\s+\[\s\]\s+(.+)$", line)
        if task_todo:
            indent = "  " * (len(task_todo.group(1)) // 2)
            processed_lines.append(f"{indent}⬜ {task_todo.group(2)}")
            continue

        # Unordered bullet lists
        bullet = re.match(r"^(\s*)[-*]\s+(.+)$", line)
        if bullet:
            indent = "  " * (len(bullet.group(1)) // 2)
            processed_lines.append(f"{indent}• {bullet.group(2)}")
            continue

        processed_lines.append(line)

    flush_quote()
    text = "\n".join(processed_lines)

    # 8. Inline formatting: bold, italic, strikethrough
    text = re.sub(r"\*\*\*(.+?)\*\*\*", r"<b><i>\1</i></b>", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<![\w\\])_([^_\n]+?)_(?![\w])", r"<i>\1</i>", text)

    # 9. Restore placeholders
    for idx, fragment in enumerate(placeholders):
        text = text.replace(f"\x00TGPH{idx}END\x00", fragment)

    # Clean excessive blank lines
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def split_text(text: str, max_len: int = 3500) -> List[str]:
    """
    Split Markdown text into chunks that fit within Telegram limits after HTML conversion,
    automatically closing and reopening fenced code blocks across chunk boundaries.
    """
    if len(text) <= max_len:
        return [text]

    chunks: List[str] = []
    lines = text.splitlines(keepends=True)
    current_chunk: List[str] = []
    current_len = 0
    open_fence: Optional[str] = None

    for line in lines:
        if current_len + len(line) > max_len:
            if current_chunk:
                if open_fence is not None:
                    current_chunk.append("\n```")
                chunks.append("".join(current_chunk))
                current_chunk = []
                current_len = 0
                if open_fence is not None:
                    reopen = f"{open_fence}\n"
                    current_chunk.append(reopen)
                    current_len += len(reopen)

            while len(line) > max_len:
                part = line[:max_len]
                if open_fence is not None:
                    chunks.append(f"{open_fence}\n{part}\n```")
                else:
                    chunks.append(part)
                line = line[max_len:]

        fence_match = re.match(r"^\s*(```[a-zA-Z0-9_+-]*)\s*$", line)
        if fence_match:
            if open_fence is None:
                open_fence = fence_match.group(1)
            else:
                open_fence = None

        current_chunk.append(line)
        current_len += len(line)

    if current_chunk:
        if open_fence is not None:
            current_chunk.append("\n```")
        chunks.append("".join(current_chunk))

    return chunks


def tg_request(method: str, data: dict, timeout: int = 35) -> Optional[dict]:
    url = f"{BASE_URL}/{method}"
    try:
        resp = requests.post(url, json=data, timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
        logger.warning(f"Telegram API {method} returned {resp.status_code}: {resp.text}")
        return resp.json()
    except Exception as e:
        logger.error(f"Error calling {method}: {e}")
        return None


def send_chat_action(chat_id: int, action: str = "typing"):
    tg_request("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10)


def send_message(
    chat_id: int,
    text: str,
    reply_to_id: Optional[int] = None,
    reply_markup: Optional[dict] = None,
) -> List[int]:
    """Send message formatted as Telegram HTML, falling back to plain text if parsing fails."""
    chunks = split_text(text)
    sent_ids = []

    for idx, chunk in enumerate(chunks):
        html_chunk = markdown_to_telegram_html(chunk)
        payload = {
            "chat_id": chat_id,
            "text": html_chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_to_id and not sent_ids:
            payload["reply_to_message_id"] = reply_to_id
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup

        res = tg_request("sendMessage", payload)
        if res and res.get("ok"):
            sent_ids.append(res["result"]["message_id"])
        else:
            payload.pop("parse_mode", None)
            payload["text"] = chunk
            res2 = tg_request("sendMessage", payload)
            if res2 and res2.get("ok"):
                sent_ids.append(res2["result"]["message_id"])

    return sent_ids


def edit_message(
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: Optional[dict] = None,
    out_message_ids: Optional[List[int]] = None,
) -> bool:
    """Edit an existing message using Telegram HTML formatting, supporting optional inline keyboards."""
    if out_message_ids is not None:
        out_message_ids.append(message_id)

    chunks = split_text(text)
    first_chunk = chunks[0]
    html_first = markdown_to_telegram_html(first_chunk)

    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": html_first,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    res = tg_request("editMessageText", payload)
    if res and res.get("ok"):
        success = True
    elif res and "message is not modified" in str(res.get("description", "")).lower():
        success = True
    else:
        payload.pop("parse_mode", None)
        payload["text"] = first_chunk
        res2 = tg_request("editMessageText", payload)
        success = bool(
            res2 and (
                res2.get("ok")
                or "message is not modified" in str(res2.get("description", "")).lower()
            )
        )

    if len(chunks) > 1:
        for chunk in chunks[1:]:
            extra_ids = send_message(chat_id, chunk)
            if out_message_ids is not None and extra_ids:
                out_message_ids.extend(extra_ids)

    return success


def delete_message(chat_id: int, message_id: int) -> bool:
    """Delete an existing message in Telegram."""
    res = tg_request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
    return bool(res and res.get("ok"))


def answer_callback_query(callback_query_id: str, text: Optional[str] = None):
    data = {"callback_query_id": callback_query_id}
    if text:
        data["text"] = text
    tg_request("answerCallbackQuery", data, timeout=5)


def download_telegram_file(file_id: str, dest_path: str) -> bool:
    """Download file from Telegram servers."""
    res = tg_request("getFile", {"file_id": file_id})
    if not (res and res.get("ok")):
        logger.error(f"Failed to getFile info for {file_id}: {res}")
        return False
    file_path = res["result"].get("file_path")
    if not file_path:
        return False

    download_url = f"{FILE_BASE_URL}/{file_path}"
    try:
        with requests.get(download_url, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(dest_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
        return True
    except Exception as e:
        logger.error(f"Failed to download file {file_path}: {e}")
        return False


def transcribe_audio_bytes(audio_bytes: bytes) -> Optional[dict]:
    """Send audio bytes to local Whisper HTTP endpoint."""
    try:
        resp = requests.post(
            WHISPER_ENDPOINT,
            data=audio_bytes,
            headers={"Content-Type": "application/octet-stream"},
            timeout=120,
        )
        if resp.status_code == 200:
            return resp.json()
        logger.error(f"Whisper endpoint returned {resp.status_code}: {resp.text}")
        return None
    except Exception as e:
        logger.error(f"Error calling Whisper endpoint {WHISPER_ENDPOINT}: {e}")
        return None


def detect_session_intent(raw_text: str) -> Tuple[Optional[bool], str]:
    """
    Detects if user explicitly specified a NEW session or CONTINUATION in the audio.
    Returns:
        - (False, clean_prompt): Explicitly NEW session requested
        - (True, clean_prompt): Explicitly CONTINUE session requested
        - (None, raw_prompt): Unspecified, prompt user with buttons
    """
    text = raw_text.strip()
    words = text.split()
    first_chunk = " ".join(words[:8]).lower()

    new_kw = [
        "nuevo chat", "nueva conversación", "nueva conversacion",
        "nueva sesión", "nueva sesion", "nueva tarea", "nuevo hilo",
        "sesión limpia", "sesion limpia", "de cero", "desde cero",
        "empezar de cero", "empezando de cero", "new chat", "new session",
        "start from scratch", "fresh session"
    ]

    cont_kw = [
        "continúa con lo anterior", "continua con lo anterior",
        "continúa con", "continua con", "continúa", "continua", "continuar",
        "en el mismo chat", "en la misma sesión", "en la misma sesion",
        "en la misma conversación", "en la misma conversacion",
        "siguiendo con lo anterior", "siguiendo con", "sigue con", "sigue",
        "continue with", "continue session", "keep going"
    ]

    for kw in new_kw:
        if kw in first_chunk:
            pattern = rf"^(.*?){re.escape(kw)}[\s,.:;—-]*(?:y\s+|que\s+|por\s+favor\s*,?\s*|and\s+|please\s*,?\s*)?"
            cleaned = re.sub(pattern, "", text, count=1, flags=re.IGNORECASE).strip()
            if cleaned:
                cleaned = cleaned[0].upper() + cleaned[1:]
            return False, cleaned if cleaned else text

    for kw in cont_kw:
        if kw in first_chunk:
            pattern = rf"^(.*?){re.escape(kw)}[\s,.:;—-]*(?:con\s+lo\s+anterior\s*,?\s*|de\s+antes\s*,?\s*|y\s+|que\s+|por\s+favor\s*,?\s*|with\s+|please\s*,?\s*)?"
            cleaned = re.sub(pattern, "", text, count=1, flags=re.IGNORECASE).strip()
            if cleaned:
                cleaned = cleaned[0].upper() + cleaned[1:]
            return True, cleaned if cleaned else text

    return None, text


def _parse_agy_json_output(raw_stdout: str) -> Tuple[str, Optional[str]]:
    """Parse AGY JSON output into (response_text, conversation_id)."""
    text = raw_stdout.strip()
    if not text:
        return "✅ Tarea completada sin salida de texto.", None
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            conv_id = data.get("conversation_id")
            resp = str(data.get("response") or "").strip()
            return (resp if resp else "✅ Tarea completada sin salida de texto."), conv_id
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    if isinstance(data, dict):
                        conv_id = data.get("conversation_id")
                        resp = str(data.get("response") or "").strip()
                        return (resp if resp else "✅ Tarea completada sin salida de texto."), conv_id
                except json.JSONDecodeError:
                    pass
    return text, None


def _format_elapsed(seconds: float) -> str:
    """Format elapsed seconds into a compact human-readable duration."""
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {rem:02d}s"
    hours, mins = divmod(mins, 60)
    return f"{hours}h {mins:02d}m"


def _sanitize_inline(text: str, max_len: int = 70) -> str:
    """Flatten newlines and strip backticks for safe inline Telegram formatting."""
    clean = " ".join(str(text).replace("`", "'").split())
    if len(clean) > max_len:
        return clean[: max_len - 3] + "..."
    return clean


def _summarize_tool_call(tool_name: str, params: dict) -> str:
    """Return a short, informative summary of a tool invocation."""
    if not isinstance(params, dict):
        return ""
    if params.get("toolSummary"):
        return _sanitize_inline(params["toolSummary"], 65)
    if params.get("CommandLine"):
        return _sanitize_inline(params["CommandLine"], 65)
    if params.get("Path"):
        return _sanitize_inline(os.path.basename(str(params["Path"])) or str(params["Path"]), 55)
    if params.get("Role"):
        return _sanitize_inline(params["Role"], 55)
    if params.get("query"):
        return _sanitize_inline(params["query"], 60)
    if params.get("Action") and params.get("TaskId"):
        return _sanitize_inline(f"{params['Action']} {params['TaskId']}", 55)
    for val in params.values():
        if isinstance(val, str) and val.strip():
            return _sanitize_inline(val, 55)
    return ""


def _read_log_tail(log_path: Optional[str], max_len: int = 110) -> str:
    """Safely read the last non-empty line of a background task log file."""
    if not log_path or not os.path.isfile(log_path):
        return ""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 4096))
            chunk = f.read()
        for line in reversed(chunk.splitlines()):
            stripped = line.strip()
            if stripped:
                return _sanitize_inline(stripped, max_len)
    except Exception:
        pass
    return ""


def _build_live_status_text(
    action_label: str,
    model_label: str,
    started_at: float,
    active_tools: Dict[int, dict],
    background_tasks: Dict[str, dict],
    recent_steps: List[str],
    partial_response: str,
) -> str:
    """Build a concise, Telegram-safe live progress message (<3000 chars)."""
    elapsed = _format_elapsed(time.time() - started_at)
    lines = [f"🧠 **AGY ejecutando** ({action_label} • `{model_label}`) • `{elapsed}`"]

    now = time.time()
    if active_tools:
        lines.append("\n**En curso:**")
        for info in list(active_tools.values())[:4]:
            t_elapsed = _format_elapsed(now - info["started_at"])
            detail = f": `{info['detail']}`" if info.get("detail") else ""
            lines.append(f"⚙️ `{info['name']}`{detail} ({t_elapsed})")

    if background_tasks:
        lines.append("\n**En segundo plano:**")
        for tid, binfo in list(background_tasks.items())[:3]:
            b_elapsed = _format_elapsed(now - binfo["started_at"])
            short_tid = tid.split("/")[-1]
            desc = f" — `{binfo['desc']}`" if binfo.get("desc") else ""
            lines.append(f"⏳ `{short_tid}`{desc} ({b_elapsed})")
            tail = _read_log_tail(binfo.get("log_path"))
            if tail:
                lines.append(f"   └ `{tail}`")

    if recent_steps:
        lines.append("\n**Progreso reciente:**")
        lines.extend(recent_steps[-5:])

    if partial_response.strip():
        preview = partial_response.strip()
        if len(preview) > 450:
            preview = "..." + preview[-450:]
        preview = preview.replace("```", "'''")
        lines.append(f"\n💬 **Borrador:**\n{preview}")

    text = "\n".join(lines)
    if len(text) > 3000:
        text = text[:2995] + "..."
    return text


def run_agy_subprocess(
    prompt: str,
    continue_session: bool,
    chat_id: int,
    status_msg_id: Optional[int] = None,
    max_retries: int = 3,
    model: Optional[str] = None,
    conversation_id: Optional[str] = None,
    task_id: Optional[str] = None,
) -> Tuple[str, Optional[str]]:
    """Run AGY in non-interactive stream-json mode with live status edits and background-task updates."""
    if model is None:
        model = get_current_model(chat_id)
    model_label = get_model_label(model)
    if conversation_id:
        action_label = "Continuar hilo 💬"
    elif continue_session:
        action_label = "Continuar sesión 💬"
    else:
        action_label = "Nuevo chat 🆕"

    cancel_event = None
    if task_id:
        with _active_tasks_lock:
            task = active_tasks.get(task_id)
        if task:
            cancel_event = task["cancel_event"]
    stop_markup = build_stop_keyboard(task_id) if task_id else None

    cmd = [AGY_BIN]
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    elif continue_session:
        cmd.append("-c")
    if model:
        cmd.extend(["--model", model])
    cmd.extend(["-p", prompt, "--output-format", "stream-json", "--dangerously-skip-permissions"])

    active_workspace = get_current_workspace(chat_id)
    logger.info(f"Running AGY command (cwd={active_workspace}): {' '.join(cmd)}")

    env = os.environ.copy()
    env["HOME"] = os.path.expanduser("~")
    env["USER"] = os.environ.get("USER", os.environ.get("USERNAME", getpass.getuser()))
    user_local_bin = os.path.join(env["HOME"], ".local", "bin")
    env["PATH"] = f"{user_local_bin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + env.get("PATH", "")

    stop_heartbeat = threading.Event()

    def heartbeat():
        while not stop_heartbeat.is_set():
            send_chat_action(chat_id, "typing")
            stop_heartbeat.wait(4.0)

    t = threading.Thread(target=heartbeat, daemon=True)
    t.start()

    last_return_code = None
    last_error = ""
    total_attempts = max_retries + 1

    try:
        for attempt in range(1, total_attempts + 1):
            if cancel_event and cancel_event.is_set():
                logger.info(f"AGY task {task_id} cancelled before attempt {attempt}.")
                return "🛑 **Ejecución de AGY detenida por el usuario.**", conversation_id

            logger.info(f"AGY execution attempt {attempt}/{total_attempts}: {' '.join(cmd)}")
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=active_workspace,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    start_new_session=(os.name == "posix"),
                )
                if task_id:
                    update_active_task(task_id, proc=proc)
                if cancel_event and cancel_event.is_set():
                    _terminate_process_group(proc)

                event_q: queue.Queue = queue.Queue()
                stderr_lines: List[str] = []
                raw_stdout_lines: List[str] = []

                def _read_stdout():
                    try:
                        assert proc.stdout is not None
                        for raw_line in proc.stdout:
                            line = raw_line.strip()
                            if not line:
                                continue
                            raw_stdout_lines.append(line)
                            try:
                                event_q.put(("event", json.loads(line)))
                            except json.JSONDecodeError:
                                event_q.put(("raw", line))
                    finally:
                        event_q.put(("eof", None))

                def _read_stderr():
                    try:
                        assert proc.stderr is not None
                        for raw_line in proc.stderr:
                            stderr_lines.append(raw_line)
                    except Exception:
                        pass

                t_out = threading.Thread(target=_read_stdout, daemon=True)
                t_err = threading.Thread(target=_read_stderr, daemon=True)
                t_out.start()
                t_err.start()

                started_at = time.time()
                last_edit_at = started_at
                last_sent_text = ""
                dirty = False
                eof_seen = False

                active_tools: Dict[int, dict] = {}
                background_tasks: Dict[str, dict] = {}
                recent_steps: List[str] = []
                partial_response = ""
                streamed_conv_id = conversation_id
                final_result: Optional[dict] = None

                while not eof_seen:
                    if cancel_event and cancel_event.is_set():
                        _terminate_process_group(proc)
                        break

                    try:
                        kind, payload = event_q.get(timeout=0.5)
                        # Drain any immediately queued events so we batch fast updates
                        events_batch = [(kind, payload)]
                        while True:
                            try:
                                events_batch.append(event_q.get_nowait())
                            except queue.Empty:
                                break
                    except queue.Empty:
                        events_batch = []

                    for ev_kind, ev_payload in events_batch:
                        if ev_kind == "eof":
                            eof_seen = True
                            break
                        if ev_kind != "event" or not isinstance(ev_payload, dict):
                            continue

                        ev_type = ev_payload.get("event")
                        if ev_type == "init":
                            streamed_conv_id = ev_payload.get("conversation_id") or streamed_conv_id
                            dirty = True
                        elif ev_type == "step_update":
                            su = ev_payload.get("step_update") or {}
                            if su.get("conversation_id"):
                                streamed_conv_id = su["conversation_id"]
                            s_idx = su.get("step_index")
                            s_state = su.get("state")
                            s_type = su.get("step_type")

                            if s_type == "tool":
                                t_name = su.get("tool_name") or "tool"
                                t_info = su.get("tool_info") or {}
                                t_params = t_info.get("parameters") or {}
                                summary = _summarize_tool_call(t_name, t_params)

                                if s_state == "ACTIVE" and s_idx is not None:
                                    active_tools[s_idx] = {
                                        "name": t_name,
                                        "detail": summary,
                                        "started_at": time.time(),
                                    }
                                    dirty = True
                                elif s_state == "DONE":
                                    if s_idx is not None:
                                        active_tools.pop(s_idx, None)
                                    dur = su.get("duration_seconds")
                                    dur_str = f" ({dur:.1f}s)" if isinstance(dur, (int, float)) else ""
                                    detail_str = f": `{summary}`" if summary else ""
                                    recent_steps.append(f"✅ `{t_name}`{detail_str}{dur_str}")

                                    out_text = str(t_info.get("output") or "")
                                    # Track background tasks launched by run_command / etc.
                                    bg_match = re.search(r"Tool is running as a background task with task id:\s*(\S+)", out_text)
                                    if bg_match:
                                        bg_id = bg_match.group(1)
                                        log_match = re.search(r"Task logs are available at:\s*file://(\S+)", out_text)
                                        background_tasks[bg_id] = {
                                            "desc": summary or t_name,
                                            "started_at": time.time(),
                                            "log_path": log_match.group(1) if log_match else None,
                                        }
                                    # Detect if manage_task killed a background task
                                    if t_name == "manage_task" and t_params.get("Action") == "kill" and t_params.get("TaskId"):
                                        background_tasks.pop(t_params["TaskId"], None)
                                    dirty = True

                            elif s_type == "agent_response":
                                delta = su.get("text_delta") or ""
                                if delta:
                                    partial_response += delta
                                    dirty = True
                                if s_state == "DONE":
                                    usage = su.get("usage") or {}
                                    think_tok = usage.get("thinking_tokens") or 0
                                    out_tok = usage.get("output_tokens") or 0
                                    if think_tok or out_tok:
                                        # A new model turn means any prior background task wait resolved or progressed
                                        if think_tok and not delta:
                                            recent_steps.append(f"💭 Razonamiento ({think_tok} tok)")
                                        dirty = True
                                    # Prune background tasks whose log files haven't changed or when manage_task/result clears them

                        elif ev_type == "result":
                            final_result = ev_payload.get("result") or {}
                            if final_result.get("conversation_id"):
                                streamed_conv_id = final_result["conversation_id"]
                            background_tasks.clear()
                            active_tools.clear()

                    if status_msg_id and not eof_seen:
                        now = time.time()
                        has_bg_activity = bool(active_tools or background_tasks)
                        min_interval = 1.5 if not last_sent_text else 3.0
                        should_edit_new = dirty and (now - last_edit_at >= min_interval)
                        should_edit_bg = has_bg_activity and (now - last_edit_at >= 60.0)

                        if should_edit_new or should_edit_bg:
                            new_text = _build_live_status_text(
                                action_label=action_label,
                                model_label=model_label,
                                started_at=started_at,
                                active_tools=active_tools,
                                background_tasks=background_tasks,
                                recent_steps=recent_steps,
                                partial_response=partial_response,
                            )
                            if new_text != last_sent_text:
                                try:
                                    edit_message(chat_id, status_msg_id, new_text, reply_markup=stop_markup)
                                    last_sent_text = new_text
                                except Exception as me:
                                    logger.warning(f"Failed to edit live status message: {me}")
                            last_edit_at = now
                            dirty = False

                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)
                proc.wait()
                if task_id:
                    update_active_task(task_id, proc=None)
                last_return_code = proc.returncode

                if cancel_event and cancel_event.is_set():
                    logger.info(f"AGY task {task_id} stopped by user.")
                    return "🛑 **Ejecución de AGY detenida por el usuario.**", streamed_conv_id

                if final_result is not None:
                    res_status = final_result.get("status", "")
                    if last_return_code == 0 and res_status != "ERROR":
                        resp = str(final_result.get("response") or "").strip()
                        return (resp if resp else "✅ Tarea completada sin salida de texto."), streamed_conv_id
                    last_error = str(final_result.get("error") or "").strip() or "".join(stderr_lines).strip()
                elif last_return_code == 0:
                    parsed_text, parsed_conv_id = _parse_agy_json_output("\n".join(raw_stdout_lines))
                    return parsed_text, (parsed_conv_id or streamed_conv_id)
                else:
                    last_error = "".join(stderr_lines).strip() or "\n".join(raw_stdout_lines).strip()

                logger.warning(
                    f"AGY attempt {attempt}/{total_attempts} failed with code {last_return_code}: {last_error[:200]}"
                )
            except Exception as e:
                last_error = str(e)
                last_return_code = -1
                logger.error(
                    f"AGY attempt {attempt}/{total_attempts} exception: {last_error}", exc_info=True
                )

            if cancel_event and cancel_event.is_set():
                logger.info(f"AGY task {task_id} stopped by user.")
                return "🛑 **Ejecución de AGY detenida por el usuario.**", conversation_id

            # If there are attempts left, wait and retry
            if attempt < total_attempts:
                delay = 2 * attempt  # Backoff: 2s, 4s, 6s...
                logger.info(f"Retrying AGY execution in {delay}s (retry {attempt}/{max_retries})...")
                if status_msg_id:
                    err_preview = (last_error[:100] + "...") if len(last_error) > 100 else (last_error or "Fallo no especificado")
                    try:
                        edit_message(
                            chat_id,
                            status_msg_id,
                            f"⚠️ **Fallo temporal en AGY (intento {attempt}/{total_attempts})** [Modelo: `{model_label}`].\n"
                            f"Reintentando en {delay}s ({attempt} de {max_retries} reintentos)...\n\n"
                            f"_Error: {err_preview}_",
                            reply_markup=stop_markup,
                        )
                    except Exception as me:
                        logger.warning(f"Failed to edit status message on retry: {me}")

                if cancel_event:
                    if cancel_event.wait(delay):
                        logger.info(f"AGY task {task_id} cancelled during retry backoff.")
                        return "🛑 **Ejecución de AGY detenida por el usuario.**", conversation_id
                else:
                    time.sleep(delay)

                if status_msg_id:
                    try:
                        edit_message(
                            chat_id,
                            status_msg_id,
                            f"🧠 **AGY ejecutando ({action_label} • {model_label} • reintento {attempt}/{max_retries})...**",
                            reply_markup=stop_markup,
                        )
                    except Exception as me:
                        logger.warning(f"Failed to edit status message on resume: {me}")

        quota_keywords = [
            "RESOURCE_EXHAUSTED", "quota", "rate limit", "token limit",
            "429", "exhausted", "too many requests", "tokens"
        ]
        is_quota_issue = any(k.lower() in last_error.lower() for k in quota_keywords)

        err_msg = f"❌ **Error de ejecución de AGY tras {max_retries} reintentos (código {last_return_code})**:\n```\n{last_error}\n```"
        if is_quota_issue:
            err_msg += (
                f"\n\n🚨 **Parece que se ha agotado la cuota o los tokens del modelo `{model_label}`.**\n"
                f"💡 Usa `/model` para cambiar a otro modelo disponible (como Claude o GPT) y vuelve a intentar con `/c <prompt>`."
            )
        return err_msg, conversation_id
    finally:
        if task_id:
            update_active_task(task_id, proc=None)
        stop_heartbeat.set()
        t.join(timeout=1.0)


def get_uptime_seconds() -> Optional[float]:
    """Retrieve host uptime in seconds across Linux and macOS."""
    if os.path.exists("/proc/uptime"):
        try:
            with open("/proc/uptime") as f:
                return float(f.readline().split()[0])
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            res = subprocess.check_output(["sysctl", "-n", "kern.boottime"], text=True)
            match = re.search(r"sec\s*=\s*(\d+)", res)
            if match:
                boot_sec = int(match.group(1))
                return max(0.0, time.time() - boot_sec)
        except Exception:
            pass
    return None


def get_memory_info() -> Tuple[Optional[float], Optional[float]]:
    """Retrieve memory usage (used_gb, total_gb) across Linux and macOS."""
    if os.path.exists("/proc/meminfo"):
        try:
            mem_info = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        mem_info[parts[0].strip()] = parts[1].strip()
            mem_total_kb = int(mem_info.get("MemTotal", "0 kB").split()[0])
            mem_avail_kb = int(mem_info.get("MemAvailable", "0 kB").split()[0])
            return (mem_total_kb - mem_avail_kb) / (1024 * 1024), mem_total_kb / (1024 * 1024)
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            total_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
            total_gb = total_bytes / (1024 ** 3)
            vm = subprocess.check_output(["vm_stat"], text=True)
            page_size = 4096
            m_page = re.search(r"page size of (\d+) bytes", vm)
            if m_page:
                page_size = int(m_page.group(1))
            free_pages = 0
            m_free = re.search(r"Pages free:\s+(\d+)", vm)
            m_spec = re.search(r"Pages speculative:\s+(\d+)", vm)
            if m_free:
                free_pages += int(m_free.group(1))
            if m_spec:
                free_pages += int(m_spec.group(1))
            avail_bytes = free_pages * page_size
            used_gb = max(0.0, (total_bytes - avail_bytes) / (1024 ** 3))
            return used_gb, total_gb
        except Exception:
            pass
    return None, None


def get_system_status(chat_id: Optional[int] = None) -> str:
    """Returns system status overview across Linux and macOS."""
    try:
        try:
            load1, load5, load15 = os.getloadavg()
            load_str = f"{load1:.2f}, {load5:.2f}, {load15:.2f}"
        except (AttributeError, OSError):
            load_str = "N/A"

        uptime_sec = get_uptime_seconds()
        if uptime_sec is not None:
            days = int(uptime_sec // 86400)
            hours = int((uptime_sec % 86400) // 3600)
            mins = int((uptime_sec % 3600) // 60)
            uptime_str = f"{days}d {hours}h {mins}m"
        else:
            uptime_str = "N/A"

        used_gb, total_gb = get_memory_info()
        if used_gb is not None and total_gb is not None:
            ram_str = f"{used_gb:.1f} GB / {total_gb:.1f} GB used"
        else:
            ram_str = "N/A"

        os_name = "macOS" if sys.platform == "darwin" else ("Linux" if sys.platform.startswith("linux") else sys.platform)
        current_model = get_current_model(chat_id)
        current_label = get_model_label(current_model)
        active_ws = get_current_workspace(chat_id)
        voice_on = get_voice_enabled(chat_id) if chat_id is not None else False

        return (
            f"📊 **System Status ({os_name})**\n"
            f"• **Modelo activo:** `{current_label}` (`{current_model}`)\n"
            f"• **Proyecto activo:** `{get_workspace_label(active_ws)}` (`{active_ws}`)\n"
            f"• **Respuestas en voz (TTS):** {'🔊 Activadas' if voice_on else '🔇 Desactivadas'}\n"
            f"• **Uptime:** {uptime_str}\n"
            f"• **CPU Load:** {load_str}\n"
            f"• **RAM:** {ram_str}\n"
            f"• **AGY Binary:** `{AGY_BIN}`\n"
            f"• **Whisper API:** `{WHISPER_ENDPOINT}`\n"
            f"• **Wyoming TTS:** `{WYOMING_TTS_HOST}:{WYOMING_TTS_PORT}`"
        )
    except Exception as e:
        return f"Error obtaining status: {e}"


def strip_markdown_for_tts(text: str, max_chars: int = 1800) -> str:
    """Clean markdown/code/URLs into natural spoken text for TTS."""
    cleaned = re.sub(r"```[\s\S]*?```", " (bloque de código omitido) ", text)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"[*_~>#|]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rsplit(" ", 1)[0] + "..."
    return cleaned


def synthesize_tts_wav(text: str) -> Optional[bytes]:
    """Synthesize speech WAV bytes via local Wyoming TTS (e.g. Piper)."""
    spoken = strip_markdown_for_tts(text)
    if not spoken:
        return None
    try:
        sock = socket.create_connection((WYOMING_TTS_HOST, WYOMING_TTS_PORT), timeout=15)
    except Exception as e:
        logger.warning(f"Wyoming TTS unavailable at {WYOMING_TTS_HOST}:{WYOMING_TTS_PORT}: {e}")
        return None

    try:
        payload = json.dumps({"text": spoken}).encode("utf-8")
        header = json.dumps({"type": "synthesize", "data_length": len(payload)}).encode("utf-8") + b"\n"
        sock.sendall(header + payload)

        f = sock.makefile("rb")
        pcm = bytearray()
        rate, width, channels = 22050, 2, 1
        while True:
            line = f.readline()
            if not line:
                break
            evt = json.loads(line.decode("utf-8"))
            data_len = evt.get("data_length", 0)
            data = json.loads(f.read(data_len).decode("utf-8")) if data_len else {}
            if evt.get("data"):
                data.update(evt["data"])
            payload_len = evt.get("payload_length", 0)
            p_bytes = f.read(payload_len) if payload_len else b""
            evt_type = evt.get("type")
            if evt_type == "audio-start":
                rate = data.get("rate", 22050)
                width = data.get("width", 2)
                channels = data.get("channels", 1)
            elif evt_type == "audio-chunk":
                pcm.extend(p_bytes)
            elif evt_type == "audio-stop":
                break

        if not pcm:
            return None

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(width)
            wf.setframerate(rate)
            wf.writeframes(bytes(pcm))
        return buf.getvalue()
    except Exception as e:
        logger.warning(f"Error during Wyoming TTS synthesis: {e}")
        return None
    finally:
        sock.close()


def send_tts_audio(chat_id: int, text: str, reply_to_id: Optional[int] = None) -> bool:
    """Generate TTS audio and send it to Telegram as an audio/voice message."""
    send_chat_action(chat_id, "record_voice")
    wav_bytes = synthesize_tts_wav(text)
    if not wav_bytes:
        return False

    try:
        data: dict = {"chat_id": chat_id, "title": "AGY Audio"}
        if reply_to_id is not None:
            data["reply_to_message_id"] = reply_to_id
        files = {"audio": ("agy_reply.wav", wav_bytes, "audio/wav")}
        resp = requests.post(f"{BASE_URL}/sendAudio", data=data, files=files, timeout=30)
        if resp.status_code == 200 and resp.json().get("ok"):
            return True
        logger.warning(f"sendAudio failed: {resp.status_code} {resp.text}")
    except Exception as e:
        logger.warning(f"Error sending TTS audio: {e}")
    return False


def resolve_user_file_path(raw_path: str, chat_id: Optional[int] = None) -> str:
    """Resolve a user-supplied file path relative to the active workspace."""
    expanded = os.path.expanduser(raw_path.strip().strip("\"'`"))
    if os.path.isabs(expanded):
        return os.path.abspath(expanded)
    base_ws = get_current_workspace(chat_id)
    return os.path.abspath(os.path.join(base_ws, expanded))


def send_telegram_file(
    chat_id: int,
    file_path: str,
    caption: Optional[str] = None,
    reply_to_id: Optional[int] = None,
) -> Tuple[bool, str]:
    """Send a local image or document from the host to Telegram."""
    if not os.path.exists(file_path):
        return False, f"⚠️ No existe el archivo: `{file_path}`"
    if not os.path.isfile(file_path):
        return False, f"⚠️ La ruta no es un archivo: `{file_path}`"

    size_mb = os.path.getsize(file_path) / (1024 * 1024)
    if size_mb > 49.5:
        return False, f"⚠️ El archivo pesa {size_mb:.1f} MB y supera el límite de Telegram (50 MB)."

    ext = os.path.splitext(file_path)[1].lower()
    is_photo = ext in {".png", ".jpg", ".jpeg", ".webp"} and size_mb < 9.5
    method = "sendPhoto" if is_photo else "sendDocument"
    field = "photo" if is_photo else "document"
    mime = mimetypes.guess_type(file_path)[0] or "application/octet-stream"

    data: dict = {"chat_id": chat_id}
    if reply_to_id is not None:
        data["reply_to_message_id"] = reply_to_id
    if caption:
        data["caption"] = caption[:1000]

    try:
        send_chat_action(chat_id, "upload_photo" if is_photo else "upload_document")
        with open(file_path, "rb") as f:
            resp = requests.post(
                f"{BASE_URL}/{method}",
                data=data,
                files={field: (os.path.basename(file_path), f, mime)},
                timeout=60,
            )
        if resp.status_code == 200 and resp.json().get("ok"):
            return True, f"✅ Enviado: `{os.path.basename(file_path)}`"
        return False, f"⚠️ Error de Telegram ({resp.status_code}): {resp.text[:200]}"
    except Exception as e:
        return False, f"⚠️ Error enviando archivo: {e}"


DEFAULT_QUICK_MACROS = [
    {"id": "git_status", "label": "📊 Git Status", "cmd": "git status -sb && git log -n 3 --oneline"},
    {"id": "disk_ram", "label": "💾 Disco y RAM", "cmd": "df -h / && echo '---' && free -h"},
    {"id": "docker_ps", "label": "🐳 Contenedores Docker", "cmd": "docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'"},
    {"id": "git_diff", "label": "📝 Git Diff Stat", "cmd": "git diff --stat"},
    {"id": "top_procs", "label": "⚙️ Top Procesos (CPU)", "cmd": "ps -eo pid,comm,%cpu,%mem --sort=-%cpu | head -n 12"},
]


def get_quick_macros() -> List[dict]:
    """Load quick macros from MACROS_FILE if present, otherwise return generic defaults."""
    try:
        if os.path.exists(MACROS_FILE) and os.path.getsize(MACROS_FILE) > 0:
            with open(MACROS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list) and data:
                    return data
    except Exception as e:
        logger.warning(f"Error loading macros from {MACROS_FILE}: {e}")
    return DEFAULT_QUICK_MACROS


def build_quick_macros_message(chat_id: int) -> Tuple[str, dict]:
    macros = get_quick_macros()
    ws_label = get_workspace_label(get_current_workspace(chat_id))
    text = (
        f"⚡ **Atajos rápidos (`/quick`)**\n"
        f"• **Proyecto activo:** `{ws_label}`\n\n"
        f"Pulsa un botón para ejecutar el comando al instante sin gastar tokens:"
    )
    buttons = [
        [{"text": m["label"], "callback_data": f"quick:{m['id']}"}]
        for m in macros if isinstance(m, dict) and m.get("id") and m.get("label")
    ]
    return text, {"inline_keyboard": buttons}


def execute_quick_macro(chat_id: int, macro_id: str) -> str:
    macros = {m["id"]: m for m in get_quick_macros() if isinstance(m, dict) and m.get("id")}
    macro = macros.get(macro_id)
    if not macro:
        return f"⚠️ Atajo `{macro_id}` no encontrado."
    ws = get_current_workspace(chat_id)
    cmd = macro.get("cmd", "")
    try:
        res = subprocess.run(
            ["bash", "-lc", cmd],
            cwd=ws,
            capture_output=True,
            text=True,
            timeout=15,
        )
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        combined = "\n".join(part for part in [out, err] if part).strip() or "(sin salida)"
        if len(combined) > 3200:
            combined = combined[:3200] + "\n... (truncado)"
        return f"⚡ **{macro['label']}** (`{get_workspace_label(ws)}`)\n```\n{combined}\n```"
    except subprocess.TimeoutExpired:
        return f"⏱️ El atajo **{macro['label']}** superó el límite de 15s."
    except Exception as e:
        return f"⚠️ Error ejecutando **{macro['label']}**: {e}"


def deliver_agy_response(
    chat_id: int,
    response: str,
    conversation_id: Optional[str],
    status_msg_id: Optional[int] = None,
    reply_to_id: Optional[int] = None,
    user_msg_id: Optional[int] = None,
    prompt_preview: Optional[str] = None,
):
    """Send or edit the AGY response in Telegram and persist message->conversation mappings."""
    # Extract optional [[SEND_FILE:/path/to/file]] directives from response
    file_tags = re.findall(r"\[\[SEND_FILE:([^\]]+)\]\]", response)
    clean_response = re.sub(r"\[\[SEND_FILE:[^\]]+\]\]", "", response).strip() or response

    buttons: List[List[dict]] = []
    if "agotado la cuota o los tokens" in clean_response or "RESOURCE_EXHAUSTED" in clean_response:
        buttons.append([{"text": "🔄 Cambiar modelo de IA", "callback_data": "open_model_menu"}])

    if len(clean_response) >= 60 and WYOMING_TTS_HOST:
        buttons.append([{"text": "🔊 Escuchar", "callback_data": "tts"}])

    reply_markup = {"inline_keyboard": buttons} if buttons else None

    tracked_ids: List[Optional[int]] = []
    if user_msg_id is not None:
        tracked_ids.append(user_msg_id)

    target_reply_id = reply_to_id if reply_to_id is not None else user_msg_id
    sent_ids = send_message(chat_id, clean_response, reply_to_id=target_reply_id, reply_markup=reply_markup)
    tracked_ids.extend(sent_ids)

    if status_msg_id and sent_ids:
        delete_message(chat_id, status_msg_id)
    elif status_msg_id and not sent_ids:
        out_ids: List[int] = []
        edit_message(chat_id, status_msg_id, clean_response, reply_markup=reply_markup, out_message_ids=out_ids)
        tracked_ids.extend(out_ids)

    if conversation_id:
        save_message_conversations(
            chat_id,
            tracked_ids,
            conversation_id,
            preview=prompt_preview,
            workspace=get_current_workspace(chat_id),
        )

    for raw_file in file_tags:
        resolved = resolve_user_file_path(raw_file, chat_id)
        send_telegram_file(chat_id, resolved, reply_to_id=(sent_ids[0] if sent_ids else target_reply_id))

    if get_voice_enabled(chat_id) and len(clean_response) >= 20:
        send_tts_audio(chat_id, clean_response, reply_to_id=(sent_ids[0] if sent_ids else target_reply_id))


def handle_callback_query(cb: dict):
    cb_id = cb.get("id")
    from_user = cb.get("from", {})
    user_id = str(from_user.get("id"))
    username = from_user.get("username", "unknown")
    data = cb.get("data", "")
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    message_id = message.get("message_id")

    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        logger.warning(f"Unauthorized callback from user_id={user_id} (@{username})")
        answer_callback_query(cb_id, "Acceso no autorizado.")
        return

    if data.startswith("stop:"):
        task_id = data.split(":", 1)[1]
        stopped, _ = stop_active_task(task_id)
        if stopped:
            answer_callback_query(cb_id, "🛑 Deteniendo comando...")
            edit_message(
                chat_id,
                message_id,
                "🛑 **Deteniendo ejecución de AGY...**",
                reply_markup={"inline_keyboard": []},
            )
        else:
            answer_callback_query(cb_id, "ℹ️ Esta tarea ya había finalizado.")
            tg_request(
                "editMessageReplyMarkup",
                {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
            )
        return

    if data == "stop_all":
        tasks = get_active_tasks_for_chat(chat_id)
        if not tasks:
            answer_callback_query(cb_id, "No hay tareas activas.")
            edit_message(
                chat_id,
                message_id,
                "ℹ️ **No hay ningún comando de AGY ejecutándose.**",
                reply_markup={"inline_keyboard": []},
            )
            return
        for t in tasks:
            stop_active_task(t["task_id"])
            if t.get("status_msg_id"):
                edit_message(
                    chat_id,
                    t["status_msg_id"],
                    "🛑 **Deteniendo ejecución de AGY...**",
                    reply_markup={"inline_keyboard": []},
                )
        answer_callback_query(cb_id, f"🛑 Deteniendo {len(tasks)} tarea(s)...")
        edit_message(
            chat_id,
            message_id,
            f"🛑 **Deteniendo {len(tasks)} comando(s) de AGY...**",
            reply_markup={"inline_keyboard": []},
        )
        return

    answer_callback_query(cb_id)

    if data.startswith("cancel:"):
        task_id = data.split(":", 1)[1]
        pending_audio_tasks.pop(task_id, None)
        edit_message(chat_id, message_id, "❌ **Tarea cancelada.**")
        return

    if data == "open_model_menu":
        msg_text, markup = build_model_selection_message(chat_id)
        send_message(chat_id, msg_text, reply_markup=markup)
        return

    if data.startswith("set_model:"):
        model_id = data.split(":", 1)[1]
        current_model = get_current_model(chat_id)
        label = get_model_label(model_id)

        if model_id == current_model:
            answer_callback_query(cb_id, f"El modelo activo ya es: {label}")
            return

        set_current_model(model_id, chat_id)
        answer_callback_query(cb_id, f"Modelo cambiado a: {label}")
        msg_text, markup = build_model_selection_message(chat_id)
        edit_message(chat_id, message_id, msg_text, reply_markup=markup)
        return

    if data.startswith("set_project:"):
        try:
            idx = int(data.split(":", 1)[1])
        except ValueError:
            return
        projects = get_available_projects()
        if idx < 0 or idx >= len(projects):
            send_message(chat_id, "⚠️ Proyecto no encontrado.")
            return
        path, label = projects[idx]
        set_current_workspace(path, chat_id)
        msg_text, markup = build_project_selection_message(chat_id)
        edit_message(chat_id, message_id, msg_text, reply_markup=markup)
        return

    if data.startswith("set_session:"):
        target = data.split(":", 1)[1]
        if target == "clear":
            set_active_conversation(chat_id, None)
        else:
            set_active_conversation(chat_id, target)
        msg_text, markup = build_sessions_message(chat_id)
        edit_message(chat_id, message_id, msg_text, reply_markup=markup)
        return

    if data.startswith("quick:"):
        macro_id = data.split(":", 1)[1]

        def _run_macro():
            out_text = execute_quick_macro(chat_id, macro_id)
            send_message(chat_id, out_text, reply_to_id=message_id)

        threading.Thread(target=_run_macro, daemon=True).start()
        return

    if data == "tts":
        msg_text = (message.get("text") or message.get("caption") or "").strip()
        if not msg_text:
            send_message(chat_id, "⚠️ No hay texto para convertir a audio.", reply_to_id=message_id)
            return

        def _run_tts():
            ok = send_tts_audio(chat_id, msg_text, reply_to_id=message_id)
            if not ok:
                send_message(
                    chat_id,
                    "⚠️ No se pudo generar el audio (verifica que Wyoming TTS esté activo).",
                    reply_to_id=message_id,
                )

        threading.Thread(target=_run_tts, daemon=True).start()
        return

    if data.startswith("cont:") or data.startswith("new:"):
        action, task_id = data.split(":", 1)
        task = pending_audio_tasks.pop(task_id, None)
        if not task:
            edit_message(chat_id, message_id, "⚠️ **Esta tarea ha expirado o ya fue procesada.**")
            return

        continue_session = (action == "cont")
        prompt = task["text"]
        user_msg_id = task.get("user_msg_id")
        model = get_current_model(chat_id)
        model_label = get_model_label(model)
        action_label = "Continuar sesión 💬" if continue_session else "Nueva sesión 🆕"

        run_task_id = str(uuid.uuid4())[:8]
        active_task = register_active_task(
            run_task_id,
            chat_id,
            prompt=prompt,
            model_label=model_label,
            status_msg_id=message_id,
            user_msg_id=user_msg_id,
        )

        edit_message(
            chat_id,
            message_id,
            f"🧠 **AGY ejecutando ({action_label} • {model_label})**...\n\n📝 _{prompt}_",
            reply_markup=build_stop_keyboard(run_task_id),
        )

        def worker():
            try:
                response, conv_id = run_agy_subprocess(
                    prompt,
                    continue_session,
                    chat_id,
                    status_msg_id=message_id,
                    model=model,
                    task_id=run_task_id,
                )
                if active_task["cancel_event"].is_set():
                    finish_cancelled_task(chat_id, message_id)
                    return
                deliver_agy_response(
                    chat_id,
                    response,
                    conv_id,
                    status_msg_id=message_id,
                    user_msg_id=user_msg_id,
                )
            finally:
                unregister_active_task(run_task_id)

        threading.Thread(target=worker, daemon=True).start()


def process_audio_message(msg: dict):
    from_user = msg.get("from", {})
    user_id = str(from_user.get("id"))
    username = from_user.get("username", "unknown")
    chat_id = msg["chat"]["id"]
    msg_id = msg.get("message_id")

    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        logger.warning(f"Unauthorized audio from user_id={user_id} (@{username})")
        return

    file_id = None
    if "voice" in msg:
        file_id = msg["voice"].get("file_id")
    elif "audio" in msg:
        file_id = msg["audio"].get("file_id")
    elif "video_note" in msg:
        file_id = msg["video_note"].get("file_id")
    elif "document" in msg:
        doc = msg["document"]
        mime = doc.get("mime_type", "")
        if mime.startswith("audio/") or mime in ("video/ogg", "application/ogg"):
            file_id = doc.get("file_id")

    if not file_id:
        return

    # Clean old tasks (> 1 hour)
    now = time.time()
    for tid in list(pending_audio_tasks.keys()):
        if now - pending_audio_tasks[tid].get("created_at", 0) > 3600:
            pending_audio_tasks.pop(tid, None)

    sent_status = send_message(chat_id, "🎧 **Transcribiendo nota de voz con Whisper...**", reply_to_id=msg_id)
    status_id = sent_status[0] if sent_status else None

    def worker():
        nonlocal status_id
        with tempfile.NamedTemporaryFile(suffix=".tmp", delete=False) as tmp:
            tmp_path = tmp.name

        try:
            send_chat_action(chat_id, "record_voice")
            if not download_telegram_file(file_id, tmp_path):
                if status_id:
                    edit_message(chat_id, status_id, "❌ Error al descargar el archivo de audio de Telegram.")
                return

            with open(tmp_path, "rb") as f:
                audio_bytes = f.read()

            send_chat_action(chat_id, "typing")
            trans_result = transcribe_audio_bytes(audio_bytes)

            if not trans_result or "text" not in trans_result:
                err_msg = trans_result.get("error") if trans_result else "Servicio Whisper no disponible"
                if status_id:
                    edit_message(chat_id, status_id, f"❌ Error en transcripción Whisper: `{err_msg}`")
                return

            raw_text = trans_result["text"].strip()
            duration = trans_result.get("duration", 0)

            if not raw_text:
                if status_id:
                    edit_message(chat_id, status_id, "🔇 No se ha detectado voz inteligible en el audio.")
                return

            clean_prompt = raw_text
            replied_conv_id = get_replied_conversation_id(msg)

            if replied_conv_id:
                # Replying to a tracked message automatically continues that conversation
                continue_session = True
                target_conv_id = replied_conv_id
                action_label = "Continuar hilo 💬"
            else:
                # Not replying to any tracked message -> Always start a new conversation
                continue_session = False
                target_conv_id = None
                action_label = "Nuevo chat 🆕"

            model = get_current_model(chat_id)
            model_label = get_model_label(model)
            logger.info(
                f"Direct audio execution: {'CONTINUE' if continue_session else 'NEW'} "
                f"(conv_id={target_conv_id}, duration={duration:.1f}s). Prompt: {clean_prompt}"
            )

            initial_status = (
                f"🎙️ **Nota de voz recibida ({action_label} • {model_label})**\n"
                f"📝 _{clean_prompt}_\n\n"
                f"🧠 **AGY ejecutando tarea...**"
            )
            run_task_id = str(uuid.uuid4())[:8]
            stop_markup = build_stop_keyboard(run_task_id)
            if status_id:
                edit_message(chat_id, status_id, initial_status, reply_markup=stop_markup)
            else:
                sent = send_message(chat_id, initial_status, reply_to_id=msg_id, reply_markup=stop_markup)
                status_id = sent[0] if sent else None

            active_task = register_active_task(
                run_task_id,
                chat_id,
                prompt=clean_prompt,
                model_label=model_label,
                status_msg_id=status_id,
                user_msg_id=msg_id,
            )
            try:
                response, conv_id = run_agy_subprocess(
                    clean_prompt,
                    continue_session,
                    chat_id,
                    status_msg_id=status_id,
                    model=model,
                    conversation_id=target_conv_id,
                    task_id=run_task_id,
                )
                if active_task["cancel_event"].is_set():
                    finish_cancelled_task(chat_id, status_id)
                    return
                deliver_agy_response(
                    chat_id,
                    response,
                    conv_id,
                    status_msg_id=status_id,
                    reply_to_id=msg_id,
                    user_msg_id=msg_id,
                )
            finally:
                unregister_active_task(run_task_id)

        except Exception as e:
            logger.error(f"Error processing audio: {e}", exc_info=True)
            if status_id:
                edit_message(chat_id, status_id, f"⚠️ Error inesperado procesando el audio: `{e}`")
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    threading.Thread(target=worker, daemon=True).start()


def cleanup_old_images(directory: str, max_age_days: int = 3):
    """Remove image files older than max_age_days to conserve disk space."""
    try:
        now = time.time()
        for fname in os.listdir(directory):
            fpath = os.path.join(directory, fname)
            if os.path.isfile(fpath) and (now - os.path.getmtime(fpath) > max_age_days * 86400):
                try:
                    os.remove(fpath)
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"Error during image cleanup: {e}")


def parse_caption_routing(caption: str, replied_conv_id: Optional[str]) -> Tuple[bool, Optional[str], str]:
    """Determine session continuation, target conversation ID, and clean prompt from a media caption."""
    if caption in ["/c", "/continue"]:
        return True, replied_conv_id, ""
    if caption.startswith("/c ") or caption.startswith("/continue "):
        return True, replied_conv_id, caption.split(" ", 1)[1].strip()
    if caption.startswith("/c\n") or caption.startswith("/continue\n"):
        return True, replied_conv_id, caption.split("\n", 1)[1].strip()
    if caption == "/new":
        return False, None, ""
    if caption.startswith("/new ") or caption.startswith("/new\n"):
        return False, None, caption[4:].strip()
    if replied_conv_id:
        return True, replied_conv_id, caption
    return False, None, caption


def get_action_label(continue_session: bool, target_conv_id: Optional[str]) -> str:
    """Return a human-readable session routing label."""
    if target_conv_id:
        return "Continuar hilo 💬"
    if continue_session:
        return "Continuar sesión 💬"
    return "Nuevo chat 🆕"


def _flush_media_group(key: Tuple[int, str]):
    """Pop a completed media group and dispatch all its images as a single AGY request."""
    with _media_groups_lock:
        group = pending_media_groups.pop(key, None)
    if not group or not group.get("items"):
        return
    _process_image_batch(
        chat_id=group["chat_id"],
        items=group["items"],
        caption=group["caption"],
        replied_conv_id=group["replied_conv_id"],
    )


def _process_image_batch(
    chat_id: int,
    items: List[dict],
    caption: str,
    replied_conv_id: Optional[str],
):
    """Download one or more images (e.g. from a Telegram album) and run a single AGY conversation."""
    items = sorted(items, key=lambda it: it.get("msg_id") or 0)
    first_msg_id = items[0].get("msg_id")
    all_msg_ids = [it.get("msg_id") for it in items if it.get("msg_id") is not None]
    count = len(items)

    continue_session, target_conv_id, user_prompt = parse_caption_routing(caption, replied_conv_id)

    model = get_current_model(chat_id)
    model_label = get_model_label(model)
    action_label = get_action_label(continue_session, target_conv_id)

    run_task_id = str(uuid.uuid4())[:8]
    stop_markup = build_stop_keyboard(run_task_id)
    downloading_text = (
        f"🖼️ **Descargando imagen ({action_label} • {model_label})...**"
        if count == 1
        else f"🖼️ **Descargando {count} imágenes ({action_label} • {model_label})...**"
    )
    sent_status = send_message(
        chat_id,
        downloading_text,
        reply_to_id=first_msg_id,
        reply_markup=stop_markup,
    )
    status_id = sent_status[0] if sent_status else None
    active_task = register_active_task(
        run_task_id,
        chat_id,
        prompt=user_prompt or ("[Imagen]" if count == 1 else f"[{count} imágenes]"),
        model_label=model_label,
        status_msg_id=status_id,
        user_msg_id=first_msg_id,
    )

    def worker():
        try:
            cleanup_old_images(IMAGE_DIR, max_age_days=3)

            if active_task["cancel_event"].is_set():
                finish_cancelled_task(chat_id, status_id)
                return

            downloaded_paths: List[str] = []
            timestamp = time.strftime("%Y%m%d_%H%M%S")
            send_chat_action(chat_id, "upload_photo")
            for idx, item in enumerate(items, start=1):
                if active_task["cancel_event"].is_set():
                    finish_cancelled_task(chat_id, status_id)
                    return

                img_filename = f"img_{timestamp}_{idx}_{uuid.uuid4().hex[:6]}{item['ext']}"
                dest_path = os.path.join(IMAGE_DIR, img_filename)
                if download_telegram_file(item["file_id"], dest_path):
                    downloaded_paths.append(dest_path)
                else:
                    logger.warning(
                        f"Failed to download image {idx}/{count} (msg_id={item.get('msg_id')})"
                    )

            if not downloaded_paths:
                if status_id:
                    err_msg = (
                        "❌ Error al descargar la imagen de Telegram."
                        if count == 1
                        else "❌ Error al descargar las imágenes de Telegram."
                    )
                    edit_message(
                        chat_id,
                        status_id,
                        err_msg,
                        reply_markup={"inline_keyboard": []},
                    )
                return

            if active_task["cancel_event"].is_set():
                finish_cancelled_task(chat_id, status_id)
                return

            received_count = len(downloaded_paths)
            header = (
                f"🖼️ **Imagen recibida ({action_label} • {model_label})**"
                if received_count == 1
                else f"🖼️ **{received_count} imágenes recibidas ({action_label} • {model_label})**"
            )
            analyze_line = (
                "🧠 **AGY analizando imagen...**"
                if received_count == 1
                else f"🧠 **AGY analizando {received_count} imágenes...**"
            )
            if user_prompt:
                initial_status = f"{header}\n📝 _{user_prompt}_\n\n{analyze_line}"
            else:
                initial_status = f"{header}\n{analyze_line}"

            if status_id:
                edit_message(chat_id, status_id, initial_status, reply_markup=stop_markup)

            if received_count == 1:
                dest_path = downloaded_paths[0]
                if user_prompt:
                    prompt = (
                        f"El usuario ha compartido una imagen adjunta guardada localmente en la ruta: '{dest_path}'.\n"
                        f"Por favor, examínala usando tu herramienta `read_file` y atiende a su petición:\n\n{user_prompt}"
                    )
                else:
                    prompt = (
                        f"El usuario ha compartido una imagen adjunta guardada localmente en la ruta: '{dest_path}'.\n"
                        f"Por favor, examínala detalladamente usando tu herramienta `read_file` y describe su contenido, detecta cualquier texto o datos relevantes y ofrece tu asistencia."
                    )
            else:
                paths_list = "\n".join(f"- '{p}'" for p in downloaded_paths)
                if user_prompt:
                    prompt = (
                        f"El usuario ha compartido {received_count} imágenes adjuntas en un mismo mensaje, guardadas localmente en las rutas:\n"
                        f"{paths_list}\n\n"
                        f"Por favor, examínalas todas usando tu herramienta `read_file` y atiende a su petición:\n\n{user_prompt}"
                    )
                else:
                    prompt = (
                        f"El usuario ha compartido {received_count} imágenes adjuntas en un mismo mensaje, guardadas localmente en las rutas:\n"
                        f"{paths_list}\n\n"
                        f"Por favor, examínalas todas detalladamente usando tu herramienta `read_file`, describe su contenido, detecta cualquier texto o datos relevantes y ofrece tu asistencia."
                    )

            response, conv_id = run_agy_subprocess(
                prompt,
                continue_session,
                chat_id,
                status_msg_id=status_id,
                model=model,
                conversation_id=target_conv_id,
                task_id=run_task_id,
            )
            if active_task["cancel_event"].is_set():
                finish_cancelled_task(chat_id, status_id)
                return
            deliver_agy_response(
                chat_id,
                response,
                conv_id,
                status_msg_id=status_id,
                reply_to_id=first_msg_id,
                user_msg_id=first_msg_id,
            )
            if conv_id and len(all_msg_ids) > 1:
                save_message_conversations(chat_id, all_msg_ids, conv_id)
        finally:
            unregister_active_task(run_task_id)

    threading.Thread(target=worker, daemon=True).start()


def process_image_message(msg: dict):
    from_user = msg.get("from", {})
    user_id = str(from_user.get("id"))
    username = from_user.get("username", "unknown")
    chat_id = msg["chat"]["id"]
    msg_id = msg.get("message_id")

    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        logger.warning(f"Unauthorized image from user_id={user_id} (@{username})")
        return

    file_id = None
    ext = ".jpg"

    if "photo" in msg:
        file_id = msg["photo"][-1].get("file_id")
        ext = ".jpg"
    elif "document" in msg:
        doc = msg["document"]
        mime = doc.get("mime_type", "")
        if mime.startswith("image/"):
            file_id = doc.get("file_id")
            original_name = doc.get("file_name", "")
            orig_ext = os.path.splitext(original_name)[1].lower()
            if orig_ext in [".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"]:
                ext = orig_ext
            elif "png" in mime:
                ext = ".png"
            elif "webp" in mime:
                ext = ".webp"

    if not file_id:
        return

    caption = msg.get("caption", "").strip()
    replied_conv_id = get_replied_conversation_id(msg)
    item = {"file_id": file_id, "ext": ext, "msg_id": msg_id}

    media_group_id = msg.get("media_group_id")
    if media_group_id is not None:
        key = (chat_id, str(media_group_id))
        with _media_groups_lock:
            group = pending_media_groups.get(key)
            if group is None:
                group = {
                    "chat_id": chat_id,
                    "items": [item],
                    "caption": caption,
                    "replied_conv_id": replied_conv_id,
                    "timer": None,
                }
                pending_media_groups[key] = group
            else:
                if group["timer"] is not None:
                    group["timer"].cancel()
                group["items"].append(item)
                if caption and not group["caption"]:
                    group["caption"] = caption
                if replied_conv_id and not group["replied_conv_id"]:
                    group["replied_conv_id"] = replied_conv_id

            timer = threading.Timer(MEDIA_GROUP_DEBOUNCE_SECONDS, _flush_media_group, args=(key,))
            timer.daemon = True
            group["timer"] = timer
            timer.start()
        return

    _process_image_batch(chat_id, [item], caption, replied_conv_id)


def process_file_message(msg: dict):
    """Download a Telegram document/video/animation and pass it to an AGY conversation."""
    from_user = msg.get("from", {})
    user_id = str(from_user.get("id"))
    username = from_user.get("username", "unknown")
    chat_id = msg["chat"]["id"]
    msg_id = msg.get("message_id")

    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        logger.warning(f"Unauthorized file from user_id={user_id} (@{username})")
        return

    media_obj = None
    default_name = "archivo"
    if "document" in msg:
        media_obj = msg["document"]
    elif "video" in msg:
        media_obj = msg["video"]
        default_name = "video.mp4"
    elif "animation" in msg:
        media_obj = msg["animation"]
        default_name = "animation.mp4"

    if not isinstance(media_obj, dict):
        return

    file_id = media_obj.get("file_id")
    if not file_id:
        return

    mime = media_obj.get("mime_type", "")
    file_size = media_obj.get("file_size") or 0
    original_name = media_obj.get("file_name") or default_name

    if not os.path.splitext(original_name)[1] and mime:
        guessed_ext = mimetypes.guess_extension(mime) or ""
        if guessed_ext:
            original_name = f"{original_name}{guessed_ext}"

    if file_size > 20 * 1024 * 1024:
        size_mb = file_size / (1024 * 1024)
        send_message(
            chat_id,
            f"❌ El archivo `{original_name}` ({size_mb:.1f} MB) supera el límite de 20 MB de la API estándar de Telegram.",
            reply_to_id=msg_id,
        )
        return

    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", os.path.basename(original_name)) or "archivo.bin"
    caption = msg.get("caption", "").strip()
    replied_conv_id = get_replied_conversation_id(msg)
    continue_session, target_conv_id, user_prompt = parse_caption_routing(caption, replied_conv_id)

    model = get_current_model(chat_id)
    model_label = get_model_label(model)
    action_label = get_action_label(continue_session, target_conv_id)

    run_task_id = str(uuid.uuid4())[:8]
    stop_markup = build_stop_keyboard(run_task_id)
    sent_status = send_message(
        chat_id,
        f"📎 **Descargando archivo `{original_name}` ({action_label} • {model_label})...**",
        reply_to_id=msg_id,
        reply_markup=stop_markup,
    )
    status_id = sent_status[0] if sent_status else None
    active_task = register_active_task(
        run_task_id,
        chat_id,
        prompt=user_prompt or f"[Archivo: {original_name}]",
        model_label=model_label,
        status_msg_id=status_id,
        user_msg_id=msg_id,
    )

    def worker():
        try:
            cleanup_old_images(FILES_DIR, max_age_days=3)

            if active_task["cancel_event"].is_set():
                finish_cancelled_task(chat_id, status_id)
                return

            timestamp = time.strftime("%Y%m%d_%H%M%S")
            dest_filename = f"{timestamp}_{uuid.uuid4().hex[:6]}_{safe_name}"
            dest_path = os.path.join(FILES_DIR, dest_filename)

            send_chat_action(chat_id, "upload_document")
            if not download_telegram_file(file_id, dest_path):
                if status_id:
                    edit_message(
                        chat_id,
                        status_id,
                        f"❌ Error al descargar el archivo `{original_name}` de Telegram.",
                        reply_markup={"inline_keyboard": []},
                    )
                return

            if active_task["cancel_event"].is_set():
                finish_cancelled_task(chat_id, status_id)
                return

            initial_status = f"📎 **Archivo recibido: `{original_name}` ({action_label} • {model_label})**\n🧠 **AGY analizando archivo...**"
            if user_prompt:
                initial_status = f"📎 **Archivo recibido: `{original_name}` ({action_label} • {model_label})**\n📝 _{user_prompt}_\n\n🧠 **AGY analizando archivo...**"

            if status_id:
                edit_message(chat_id, status_id, initial_status, reply_markup=stop_markup)

            mime_info = mime or "desconocido"
            if user_prompt:
                prompt = (
                    f"El usuario ha enviado un archivo adjunto (`{original_name}`, tipo: {mime_info}) "
                    f"guardado localmente en la ruta: '{dest_path}'.\n"
                    f"Por favor, inspecciónalo (por ejemplo usando tu herramienta `read_file` o herramientas apropiadas) "
                    f"y atiende a su petición:\n\n{user_prompt}"
                )
            else:
                prompt = (
                    f"El usuario ha enviado un archivo adjunto (`{original_name}`, tipo: {mime_info}) "
                    f"guardado localmente en la ruta: '{dest_path}'.\n"
                    f"Por favor, examínalo detalladamente (usando `read_file` o herramientas apropiadas), "
                    f"resume su contenido o estructura principal y ofrece tu asistencia."
                )

            response, conv_id = run_agy_subprocess(
                prompt,
                continue_session,
                chat_id,
                status_msg_id=status_id,
                model=model,
                conversation_id=target_conv_id,
                task_id=run_task_id,
            )
            if active_task["cancel_event"].is_set():
                finish_cancelled_task(chat_id, status_id)
                return
            deliver_agy_response(
                chat_id,
                response,
                conv_id,
                status_msg_id=status_id,
                reply_to_id=msg_id,
                user_msg_id=msg_id,
            )
        finally:
            unregister_active_task(run_task_id)

    threading.Thread(target=worker, daemon=True).start()


def handle_message(msg: dict):
    from_user = msg.get("from", {})
    user_id = str(from_user.get("id"))
    username = from_user.get("username", "unknown")
    chat_id = msg["chat"]["id"]

    # Authorization Check
    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        logger.warning(f"Unauthorized access attempt from user_id={user_id} (@{username})")
        return

    # Check for photo or image document first
    if "photo" in msg:
        process_image_message(msg)
        return

    if "document" in msg:
        doc = msg.get("document", {})
        mime = doc.get("mime_type", "")
        if mime.startswith("image/"):
            process_image_message(msg)
            return

    # Check for audio/voice messages
    if any(k in msg for k in ("voice", "audio", "video_note", "document")):
        doc = msg.get("document", {})
        mime = doc.get("mime_type", "")
        if "voice" in msg or "audio" in msg or "video_note" in msg or mime.startswith("audio/") or mime in ("video/ogg", "application/ogg"):
            process_audio_message(msg)
            return

    # Check for general files (documents, videos, animations)
    if any(k in msg for k in ("document", "video", "animation")):
        process_file_message(msg)
        return

    text = msg.get("text", "").strip()
    if not text:
        return

    logger.info(f"Message from @{username} ({user_id}): {text[:60]}")

    # Strip optional @bot_username suffix on slash commands (e.g. /status@mybot)
    if text.startswith("/"):
        first_line, *rest_lines = text.split("\n", 1)
        parts = first_line.split(" ", 1)
        if "@" in parts[0]:
            parts[0] = parts[0].split("@", 1)[0]
            first_line = " ".join(parts)
            text = first_line + (f"\n{rest_lines[0]}" if rest_lines else "")

    # Built-in commands
    if text in ["/start", "/help"]:
        current_model = get_current_model(chat_id)
        current_label = get_model_label(current_model)
        current_ws = get_workspace_label(get_current_workspace(chat_id))
        voice_on = get_voice_enabled(chat_id)
        welcome = (
            "🤖 **AGY Telegram Assistant**\n\n"
            "Conectado a tu agente Google Antigravity CLI (AGY).\n\n"
            f"• **Modelo actual:** `{current_label}` (`{current_model}`)\n"
            f"• **Proyecto activo:** `{current_ws}`\n"
            f"• **Respuestas en voz:** {'🔊 Activadas' if voice_on else '🔇 Desactivadas'}\n\n"
            "**Instrucciones de uso:**\n"
            "• **Nuevo chat:** Envía cualquier texto, imagen, archivo o nota de voz.\n"
            "• **Responder a un mensaje:** Haz *Responder (Reply)* sobre cualquier respuesta del bot para continuar ese hilo.\n"
            "• `/c <prompt>` : Continuar la última sesión (o la fijada con `/sessions`).\n"
            "• `/project` : Cambiar el proyecto/directorio de trabajo activo.\n"
            "• `/sessions` : Ver y retomar conversaciones recientes.\n"
            "• `/model` : Cambiar el modelo de IA.\n"
            "• `/quick` : Ejecutar atajos rápidos (git, docker, disco, RAM).\n"
            "• `/voice` : Activar/desactivar respuestas automáticas en audio (TTS).\n"
            "• `/send <ruta>` : Descargar un archivo o imagen del servidor al chat.\n"
            "• `/stop` o `/stopall` : Detener ejecuciones en curso.\n"
            "• `/status` : Ver estado del host, proyecto y modelo.\n"
            "• `/restart` : Reiniciar el servicio del bot de forma segura."
        )
        send_message(chat_id, welcome, reply_to_id=msg.get("message_id"))
        return

    if text in ["/stop", "/cancel", "/parar", "/stop all", "/stopall"]:
        reply_to = msg.get("reply_to_message")
        replied_msg_id = reply_to.get("message_id") if isinstance(reply_to, dict) else None

        if text in ["/stop all", "/stopall"]:
            tasks = get_active_tasks_for_chat(chat_id)
            if not tasks:
                send_message(chat_id, "ℹ️ No hay ningún comando de AGY ejecutándose en este momento.", reply_to_id=msg.get("message_id"))
                return
            for t in tasks:
                stop_active_task(t["task_id"])
                if t.get("status_msg_id"):
                    edit_message(
                        chat_id,
                        t["status_msg_id"],
                        "🛑 **Deteniendo ejecución de AGY...**",
                        reply_markup={"inline_keyboard": []},
                    )
            send_message(chat_id, f"🛑 Deteniendo **{len(tasks)}** comando(s) de AGY en ejecución.", reply_to_id=msg.get("message_id"))
            return

        if replied_msg_id is not None:
            target_task = find_active_task_by_message(chat_id, replied_msg_id)
            if target_task:
                stop_active_task(target_task["task_id"])
                if target_task.get("status_msg_id"):
                    edit_message(
                        chat_id,
                        target_task["status_msg_id"],
                        "🛑 **Deteniendo ejecución de AGY...**",
                        reply_markup={"inline_keyboard": []},
                    )
                send_message(chat_id, "🛑 **Deteniendo el comando de AGY seleccionado...**", reply_to_id=msg.get("message_id"))
                return

        tasks = get_active_tasks_for_chat(chat_id)
        if not tasks:
            send_message(chat_id, "ℹ️ No hay ningún comando de AGY ejecutándose en este momento.", reply_to_id=msg.get("message_id"))
        elif len(tasks) == 1:
            t = tasks[0]
            stop_active_task(t["task_id"])
            if t.get("status_msg_id"):
                edit_message(
                    chat_id,
                    t["status_msg_id"],
                    "🛑 **Deteniendo ejecución de AGY...**",
                    reply_markup={"inline_keyboard": []},
                )
            preview = (t.get("prompt") or "").replace("\n", " ")[:60]
            if len(t.get("prompt") or "") > 60:
                preview += "..."
            send_message(
                chat_id,
                f"🛑 **Deteniendo comando de AGY:**\n📝 _{preview}_",
                reply_to_id=msg.get("message_id"),
            )
        else:
            keyboard_buttons = []
            lines = ["🛑 **Hay varios comandos de AGY en ejecución.**\nSelecciona cuál quieres detener:\n"]
            for idx, t in enumerate(tasks, 1):
                preview = (t.get("prompt") or "Sin texto").replace("\n", " ")[:45]
                if len(t.get("prompt") or "") > 45:
                    preview += "..."
                lines.append(f"{idx}. `{t.get('model_label') or 'AGY'}` — _{preview}_")
                keyboard_buttons.append([{"text": f"🛑 Detener #{idx}: {preview[:28]}", "callback_data": f"stop:{t['task_id']}"}])
            keyboard_buttons.append([{"text": "🛑 Detener TODOS", "callback_data": "stop_all"}])
            send_message(
                chat_id,
                "\n".join(lines),
                reply_to_id=msg.get("message_id"),
                reply_markup={"inline_keyboard": keyboard_buttons},
            )
        return

    if text == "/status":
        status_text = get_system_status(chat_id)
        send_message(chat_id, status_text, reply_to_id=msg.get("message_id"))
        return

    if text in ["/project", "/projects", "/cd"]:
        msg_text, markup = build_project_selection_message(chat_id)
        send_message(chat_id, msg_text, reply_to_id=msg.get("message_id"), reply_markup=markup)
        return

    if text.startswith("/project ") or text.startswith("/cd "):
        target = text.split(" ", 1)[1].strip()
        projects = get_available_projects()
        matched = None
        for path, label in projects:
            if target.lower() in os.path.basename(path).lower() or target.lower() in label.lower():
                matched = (path, label)
                break
        if not matched:
            candidate = resolve_user_file_path(target, chat_id)
            if os.path.isdir(candidate):
                matched = (candidate, os.path.basename(candidate) or candidate)
        if matched:
            set_current_workspace(matched[0], chat_id)
            send_message(
                chat_id,
                f"✅ **Proyecto activo:** `{get_workspace_label(matched[0])}`\n📁 `{matched[0]}`",
                reply_to_id=msg.get("message_id"),
            )
        else:
            send_message(
                chat_id,
                f"⚠️ No se encontró el proyecto `{target}`. Usa `/project` para ver la lista.",
                reply_to_id=msg.get("message_id"),
            )
        return

    if text in ["/sessions", "/history"]:
        msg_text, markup = build_sessions_message(chat_id)
        send_message(chat_id, msg_text, reply_to_id=msg.get("message_id"), reply_markup=markup)
        return

    if text in ["/quick", "/macros"]:
        msg_text, markup = build_quick_macros_message(chat_id)
        send_message(chat_id, msg_text, reply_to_id=msg.get("message_id"), reply_markup=markup)
        return

    if text in ["/voice", "/tts"]:
        new_state = not get_voice_enabled(chat_id)
        set_voice_enabled(chat_id, new_state)
        state_str = "🔊 **Activadas**" if new_state else "🔇 **Desactivadas**"
        send_message(
            chat_id,
            f"{state_str} las respuestas automáticas en audio (TTS).\n"
            f"_También puedes pulsar el botón **🔊 Escuchar** debajo de cualquier respuesta larga._",
            reply_to_id=msg.get("message_id"),
        )
        return

    if text == "/voice on" or text == "/voice off":
        new_state = text.endswith(" on")
        set_voice_enabled(chat_id, new_state)
        state_str = "🔊 **Activadas**" if new_state else "🔇 **Desactivadas**"
        send_message(chat_id, f"{state_str} las respuestas en audio (TTS).", reply_to_id=msg.get("message_id"))
        return

    if text == "/send":
        send_message(
            chat_id,
            "⚠️ Indica la ruta del archivo a enviar.\nEjemplo: `/send previews/captura.png` o `/send /ruta/al/archivo.pdf`",
            reply_to_id=msg.get("message_id"),
        )
        return

    if text.startswith("/send "):
        raw_path = text.split(" ", 1)[1].strip()
        resolved = resolve_user_file_path(raw_path, chat_id)
        ok, info_msg = send_telegram_file(chat_id, resolved, reply_to_id=msg.get("message_id"))
        if not ok:
            send_message(chat_id, info_msg, reply_to_id=msg.get("message_id"))
        return

    if text == "/restart":
        send_message(
            chat_id,
            "🔄 **Reiniciando el servicio del bot...**\nEstaré de vuelta en unos segundos.",
            reply_to_id=msg.get("message_id"),
        )
        try:
            subprocess.Popen(
                ["systemd-run", "--user", "--on-active=2s", "systemctl", "--user", "restart", "agy-telegram-bot"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as e:
            logger.warning(f"systemd-run restart failed, exiting process for supervisor restart: {e}")
            os._exit(0)
        return

    if text in ["/model", "/models"]:
        msg_text, markup = build_model_selection_message(chat_id)
        send_message(chat_id, msg_text, reply_to_id=msg.get("message_id"), reply_markup=markup)
        return

    if text.startswith("/model ") or text.startswith("/models "):
        target = text.split(" ", 1)[1].strip().lower()
        models = get_available_models()
        matched = None
        for m_id, label in models:
            if target == m_id.lower() or target == label.lower():
                matched = (m_id, label)
                break
        if not matched:
            for m_id, label in models:
                if target in m_id.lower() or target in label.lower():
                    matched = (m_id, label)
                    break
        if matched:
            set_current_model(matched[0], chat_id)
            send_message(
                chat_id,
                f"✅ **Modelo actualizado a:** `{matched[1]}` (`{matched[0]}`)\n\n"
                f"Se utilizará para todos tus **nuevos chats** y **continuaciones**.",
                reply_to_id=msg.get("message_id"),
            )
        else:
            send_message(
                chat_id,
                f"⚠️ Modelo '{target}' no reconocido.\nUsa `/model` para ver la lista interactiva de modelos disponibles.",
                reply_to_id=msg.get("message_id"),
            )
        return

    msg_id = msg.get("message_id")
    replied_conv_id = get_replied_conversation_id(msg)
    continue_session = False
    target_conv_id = None
    prompt = text

    # Handle /c or /continue with no argument
    if text in ["/c", "/continue"]:
        send_message(
            chat_id,
            "⚠️ **Continuar sesión:** Por favor escribe tu mensaje después del comando.\n"
            "Ejemplo: `/c explica esto con más detalle`\n\n"
            "💡 _Nota: También puedes hacer Responder (Reply) directamente a cualquier mensaje del bot sin usar `/c`._",
            reply_to_id=msg_id,
        )
        return

    if text.startswith("/c ") or text.startswith("/continue "):
        continue_session = True
        target_conv_id = replied_conv_id or get_active_conversation(chat_id)
        prompt = text.split(" ", 1)[1].strip()
    elif text.startswith("/c\n") or text.startswith("/continue\n"):
        continue_session = True
        target_conv_id = replied_conv_id or get_active_conversation(chat_id)
        prompt = text.split("\n", 1)[1].strip()
    elif text == "/new":
        had_pinned = bool(get_active_conversation(chat_id))
        if had_pinned:
            set_active_conversation(chat_id, None)
            send_message(
                chat_id,
                "🆕 **Sesión activa desfijada.** Tu próximo mensaje iniciará un chat nuevo.",
                reply_to_id=msg_id,
            )
        else:
            send_message(
                chat_id,
                "⚠️ Por favor escribe tu prompt tras `/new` (cualquier mensaje sin `/c`, sin sesión fijada en `/sessions` ni respuesta a un hilo ya inicia un chat nuevo).",
                reply_to_id=msg_id,
            )
        return
    elif text.startswith("/new ") or text.startswith("/new\n"):
        set_active_conversation(chat_id, None)
        continue_session = False
        target_conv_id = None
        prompt = text[4:].strip()
    elif replied_conv_id:
        # Replying to a tracked bot/user message automatically continues that conversation!
        continue_session = True
        target_conv_id = replied_conv_id
        prompt = text
    else:
        pinned_conv_id = get_active_conversation(chat_id)
        if pinned_conv_id:
            continue_session = True
            target_conv_id = pinned_conv_id
            prompt = text
        else:
            # Default is a new chat if /c is not specified, no session is pinned, and not replying to a thread!
            continue_session = False
            target_conv_id = None
            prompt = text

    if not prompt:
        send_message(chat_id, "⚠️ Por favor, escribe un prompt para ejecutar.", reply_to_id=msg_id)
        return

    model = get_current_model(chat_id)
    model_label = get_model_label(model)
    if target_conv_id:
        action_label = "Continuar hilo 💬"
    elif continue_session:
        action_label = "Continuar sesión 💬"
    else:
        action_label = "Nuevo chat 🆕"

    run_task_id = str(uuid.uuid4())[:8]
    sent_status = send_message(
        chat_id,
        f"🧠 **AGY ejecutando ({action_label} • {model_label})...**",
        reply_to_id=msg_id,
        reply_markup=build_stop_keyboard(run_task_id),
    )
    status_msg_id = sent_status[0] if sent_status else None
    active_task = register_active_task(
        run_task_id,
        chat_id,
        prompt=prompt,
        model_label=model_label,
        status_msg_id=status_msg_id,
        user_msg_id=msg_id,
    )

    def worker():
        try:
            response, conv_id = run_agy_subprocess(
                prompt,
                continue_session,
                chat_id,
                status_msg_id=status_msg_id,
                model=model,
                conversation_id=target_conv_id,
                task_id=run_task_id,
            )
            if active_task["cancel_event"].is_set():
                finish_cancelled_task(chat_id, status_msg_id)
                return
            deliver_agy_response(
                chat_id,
                response,
                conv_id,
                status_msg_id=status_msg_id,
                reply_to_id=msg_id,
                user_msg_id=msg_id,
                prompt_preview=prompt,
            )
        finally:
            unregister_active_task(run_task_id)

    threading.Thread(target=worker, daemon=True).start()


BOT_COMMANDS = [
    {"command": "project", "description": "Cambiar el proyecto/directorio de trabajo"},
    {"command": "sessions", "description": "Ver y retomar conversaciones recientes"},
    {"command": "model", "description": "Elegir o cambiar el modelo de IA activo"},
    {"command": "quick", "description": "Ejecutar atajos rápidos (git, docker, disco)"},
    {"command": "voice", "description": "Activar/desactivar respuestas en audio (TTS)"},
    {"command": "send", "description": "Enviar un archivo o imagen del servidor"},
    {"command": "status", "description": "Ver estado del sistema, proyecto y modelo"},
    {"command": "stop", "description": "Detener una ejecución de AGY en curso"},
    {"command": "stopall", "description": "Detener todas las ejecuciones de AGY en curso"},
    {"command": "c", "description": "Continuar sesión (/c <mensaje>)"},
    {"command": "new", "description": "Iniciar un chat nuevo (/new <mensaje>)"},
    {"command": "restart", "description": "Reiniciar el servicio del bot"},
    {"command": "help", "description": "Mostrar ayuda e instrucciones de uso"},
]


def register_bot_commands() -> bool:
    """Register slash commands with Telegram so clients show autocomplete suggestions."""
    try:
        resp = requests.post(
            f"{BASE_URL}/setMyCommands",
            json={"commands": BOT_COMMANDS},
            timeout=10,
        )
        if resp.status_code == 200 and resp.json().get("ok"):
            logger.info(f"Registered {len(BOT_COMMANDS)} Telegram bot commands.")
            return True
        logger.warning(f"Failed to register bot commands: HTTP {resp.status_code} {resp.text}")
    except Exception as e:
        logger.warning(f"Error registering bot commands: {e}")
    return False


def main():
    logger.info("Starting agy-telegram-bot gateway service...")
    logger.info(f"Allowed user IDs: {ALLOWED_USERS if ALLOWED_USERS else 'ALL (Warning: open access!)'}")
    logger.info(f"AGY binary: {AGY_BIN}")
    logger.info(f"Whisper endpoint: {WHISPER_ENDPOINT}")
    logger.info(f"Workspace directory: {WORKSPACE_DIR}")
    register_bot_commands()

    offset = None

    while RUNNING:
        try:
            params = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset

            resp = requests.get(f"{BASE_URL}/getUpdates", params=params, timeout=35)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("ok"):
                    for update in data.get("result", []):
                        offset = update["update_id"] + 1
                        if "message" in update:
                            handle_message(update["message"])
                        elif "callback_query" in update:
                            handle_callback_query(update["callback_query"])
            elif resp.status_code == 409:
                logger.error("409 Conflict: Another instance is polling getUpdates. Retrying in 5s...")
                time.sleep(5)
            else:
                logger.warning(f"getUpdates returned HTTP {resp.status_code}: {resp.text}")
                time.sleep(3)

        except requests.exceptions.RequestException as e:
            logger.error(f"Network error in polling loop: {e}")
            time.sleep(3)
        except Exception as e:
            logger.error(f"Unexpected error in polling loop: {e}", exc_info=True)
            time.sleep(3)

    logger.info("Bot service stopped cleanly.")


if __name__ == "__main__":
    main()
