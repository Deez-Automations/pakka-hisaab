"""Point the Telegram bot at the Lambda and write the three join links (owner / staff / buyer).

Run from the repo root after deploy.py:  AWS_PROFILE=invariant python deploy/telegram_setup.py
Reads ~/.pakka/telegram.env (bot token) and ~/.pakka/telegram-generated.env (made by deploy.py).
Writes ~/.pakka/telegram-links.txt. Prints no secrets.
"""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import boto3

HOME = Path.home() / ".pakka"
FN = "pakka-app"


def read_env(*files: Path) -> dict:
    out = {}
    for f in files:
        if f.exists():
            for line in f.read_text(encoding="utf-8").splitlines():
                k, _, v = line.partition("=")
                if k.strip() and not k.strip().startswith("#") and v.strip():
                    out[k.strip()] = v.strip()
    return out


def call(token: str, method: str, payload: dict) -> dict:
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}") or {"ok": False, "description": f"HTTP {e.code}"}


def main() -> int:
    env = read_env(HOME / "telegram.env", HOME / "telegram-generated.env")
    token, secret = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_WEBHOOK_SECRET")
    if not token:
        print("TELEGRAM_BOT_TOKEN is empty in ~/.pakka/telegram.env")
        return 1
    if not secret:
        print("run deploy/deploy.py first (it makes telegram-generated.env)")
        return 1
    me = call(token, "getMe", {})
    if not me.get("ok"):
        print("token rejected by Telegram:", me.get("description"))
        return 1
    user = me["result"]["username"]
    base = boto3.client("lambda", region_name="ap-southeast-2").get_function_url_config(FunctionName=FN)["FunctionUrl"]
    r = call(token, "setWebhook", {"url": base.rstrip("/") + "/telegram", "secret_token": secret,
                                   "allowed_updates": ["message", "callback_query"], "drop_pending_updates": True})
    print("setWebhook:", "ok" if r.get("ok") else r.get("description"))
    call(token, "setMyCommands", {"commands": [{"command": "today", "description": "Today's numbers (owner)"},
                                               {"command": "reminders", "description": "Approve payment reminders (owner)"}]})
    links = (f"Bot: https://t.me/{user}\n\n"
             f"OWNER phone (open on the owner's phone, keep private):\nhttps://t.me/{user}?start={env['TG_JOIN_OWNER']}\n\n"
             f"STAFF phone (sends parchi photos; can share with judges):\nhttps://t.me/{user}?start={env['TG_JOIN_STAFF']}\n\n"
             f"BUYER phone (receives approved payment reminders):\nhttps://t.me/{user}?start={env['TG_JOIN_BUYER']}\n")
    (HOME / "telegram-links.txt").write_text(links, encoding="utf-8")
    print(f"bot @{user}; join links written to {HOME / 'telegram-links.txt'}")
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
