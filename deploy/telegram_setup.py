"""Point the Telegram bot at the Lambda and write the three join links (owner / staff / buyer).

Run from the repo root after deploy.py:  AWS_PROFILE=invariant python deploy/telegram_setup.py
Telegram is blocked from our PCs, so the Lambda itself talks to Telegram (direct invoke, IAM only).
Reads ~/.pakka/telegram-generated.env (join codes, made by deploy.py).
Writes ~/.pakka/telegram-links.txt. Prints no secrets.
"""
import json
import sys
from pathlib import Path

import boto3

HOME = Path.home() / ".pakka"
FN = "pakka-app"


def read_env(f: Path) -> dict:
    out = {}
    for line in f.read_text(encoding="utf-8").splitlines():
        k, _, v = line.partition("=")
        if k.strip() and not k.strip().startswith("#") and v.strip():
            out[k.strip()] = v.strip()
    return out


def main() -> int:
    gen = HOME / "telegram-generated.env"
    if not gen.exists():
        print("run deploy/deploy.py first (it makes telegram-generated.env)")
        return 1
    env = read_env(gen)
    lam = boto3.client("lambda", region_name="ap-southeast-2")
    base = lam.get_function_url_config(FunctionName=FN)["FunctionUrl"]
    r = lam.invoke(FunctionName=FN, Payload=json.dumps({"pakka_job": "tg_setup", "url": base}).encode())
    out = json.loads(r["Payload"].read() or b"{}")
    if r.get("FunctionError") or out.get("error"):
        print("setup failed:", out.get("error") or out.get("errorMessage"))
        return 1
    user = out["username"]
    print(f"bot @{user}; webhook set: {out['webhook_set']}; last error: {out.get('last_error') or 'none'}")
    links = (f"Bot: https://t.me/{user}\n\n"
             f"OWNER phone (open on the owner's phone, keep private):\nhttps://t.me/{user}?start={env['TG_JOIN_OWNER']}\n\n"
             f"STAFF phone (sends parchi photos):\nhttps://t.me/{user}?start={env['TG_JOIN_STAFF']}\n\n"
             f"BUYER phone (receives approved payment reminders):\nhttps://t.me/{user}?start={env['TG_JOIN_BUYER']}\n\n"
             f"If a link does not open the bot: open @{user}, then type /start followed by a space and the code\n"
             f"after 'start=' in the link above.\n")
    (HOME / "telegram-links.txt").write_text(links, encoding="utf-8")
    print(f"join links written to {HOME / 'telegram-links.txt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
