#!/usr/bin/env python3
"""Send a daily formatted AGY usage & quota summary via the NAS Telegram bot."""

import html
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_USERS = [
    u.strip()
    for u in os.getenv("ALLOWED_USER_IDS", "").split(",")
    if u.strip()
]


def find_agy_binary() -> str:
    env_bin = os.getenv("AGY_BIN", "").strip()
    if env_bin:
        return env_bin
    which_bin = shutil.which("agy")
    if which_bin:
        return which_bin
    for candidate in (
        os.path.expanduser("~/.local/bin/agy"),
        "/usr/local/bin/agy",
    ):
        if os.path.exists(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return os.path.expanduser("~/.local/bin/agy")


def fetch_agy_usage(agy_bin: str) -> Dict[str, Any]:
    """Run `agy -p /usage --output-format json` and parse its JSON payload."""
    proc = subprocess.run(
        [agy_bin, "-p", "/usage", "--output-format", "json"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"agy exited with code {proc.returncode}: {err[:400]}")

    raw = proc.stdout.strip()
    # Extract the JSON object in case any log lines precede it.
    start = raw.find("{")
    if start == -1:
        raise RuntimeError(f"No JSON found in agy output: {raw[:400]}")
    data = json.loads(raw[start:])
    if data.get("status") != "SUCCESS":
        raise RuntimeError(f"agy returned status={data.get('status')}: {raw[:400]}")
    return data


def make_bar(used_pct: float, width: int = 10) -> str:
    filled = max(0, min(width, round((used_pct / 100.0) * width)))
    return "█" * filled + "░" * (width - filled)


def status_dot(used_pct: float) -> str:
    if used_pct >= 80.0:
        return "🔴"
    if used_pct >= 50.0:
        return "🟡"
    return "🟢"


def format_reset(reset_iso: Optional[str], now: datetime) -> Optional[str]:
    if not reset_iso:
        return None
    try:
        reset_dt = datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    delta_secs = max(0, int((reset_dt - now).total_seconds()))
    days, rem = divmod(delta_secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if not days:
        parts.append(f"{mins}m")
    local_str = reset_dt.astimezone().strftime("%d/%m %H:%M %Z")
    return f"Reinicia en {' '.join(parts)} ({local_str})"


def window_label(window: str, name: str) -> str:
    w = (window or "").lower()
    if w == "weekly":
        return "📅 Semanal"
    if w == "5h":
        return "⚡ Ventana 5h (Diario)"
    return f"• {html.escape(name or window)}"


def format_usage_message(payload: Dict[str, Any]) -> str:
    now = datetime.now(timezone.utc)
    now_local = datetime.now().astimezone()
    header_date = now_local.strftime("%d/%m/%Y · %H:%M %Z")

    groups: List[Dict[str, Any]] = (
        payload.get("command", {}).get("data", {}).get("groups", [])
    )

    lines = [
        "📊 <b>Resumen de uso de AGY</b>",
        f"🕒 <i>{html.escape(header_date)}</i>",
        "",
    ]

    if not groups:
        lines.append("No se encontraron grupos de cuota en la respuesta de AGY.")
        return "\n".join(lines)

    for group in groups:
        g_name = html.escape(group.get("name", "Modelos"))
        lines.append(f"<b>▸ {g_name}</b>")

        buckets = list(group.get("buckets", []))
        # Show 5h (daily/rolling) first, then weekly
        buckets.sort(key=lambda b: 0 if b.get("window") == "5h" else 1)

        for bucket in buckets:
            rem_frac = float(bucket.get("remaining_fraction", 1.0))
            rem_pct = max(0.0, min(100.0, rem_frac * 100.0))
            used_pct = max(0.0, min(100.0, 100.0 - rem_pct))
            dot = status_dot(used_pct)
            bar = make_bar(used_pct)
            label = window_label(bucket.get("window", ""), bucket.get("name", ""))
            lines.append(
                f"{dot} <b>{label}</b>: <code>[{bar}]</code> "
                f"<b>{used_pct:.1f}%</b> usado <i>({rem_pct:.1f}% disp.)</i>"
            )
            reset_info = format_reset(bucket.get("reset_time"), now)
            if reset_info and used_pct > 0:
                lines.append(f"    🔄 <i>{html.escape(reset_info)}</i>")

        lines.append("")

    return "\n".join(lines).strip()


def send_telegram_message(chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    resp = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=20,
    )
    if not resp.ok:
        raise RuntimeError(f"Telegram API error {resp.status_code}: {resp.text}")


def main() -> int:
    if not TOKEN or not ALLOWED_USERS:
        print("Error: TELEGRAM_BOT_TOKEN or ALLOWED_USER_IDS missing in .env", file=sys.stderr)
        return 1

    agy_bin = find_agy_binary()
    try:
        payload = fetch_agy_usage(agy_bin)
        message = format_usage_message(payload)
    except Exception as exc:
        message = (
            "⚠️ <b>Error al obtener el resumen de uso de AGY</b>\n"
            f"<code>{html.escape(str(exc))}</code>"
        )
        for uid in ALLOWED_USERS:
            try:
                send_telegram_message(uid, message)
            except Exception as send_exc:
                print(f"Failed to send error alert to {uid}: {send_exc}", file=sys.stderr)
        return 1

    if "--dry-run" in sys.argv:
        print(message)
        return 0

    for uid in ALLOWED_USERS:
        send_telegram_message(uid, message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
