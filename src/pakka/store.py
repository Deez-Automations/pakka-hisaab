"""DynamoDB (ledger, append-only) + S3 (private evidence photos).

One table, one partition per business. Entry bodies are stored as JSON text
so money stays int (no float/Decimal drift). Corrections never overwrite the
original reading: they add an EVENT and update the entry's status/fields,
keeping the first reading under "original".
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Attr, Key

TABLE = os.environ.get("PAKKA_TABLE", "pakka-ledger")
BUCKET = os.environ.get("PAKKA_BUCKET", "")
BIZ = os.environ.get("PAKKA_BIZ", "demo")
PK = f"BIZ#{BIZ}"
GPK = "GLOBAL"  # registry: phones, businesses, invites, lockouts, rate limits, message ids


def set_biz(biz: str) -> None:
    """Every ledger read/write after this goes to this business's own partition."""
    global BIZ, PK
    BIZ, PK = biz, f"BIZ#{biz}"

_ddb = boto3.resource("dynamodb")
_table = _ddb.Table(TABLE)
_s3 = boto3.client("s3")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


IP_FAIL_LIMIT = 5        # wrong PINs per IP per 15 minutes
GLOBAL_FAIL_LIMIT = 100  # wrong PINs from everyone per hour (stops IP rotation)


def _fail_keys(ip: str) -> list[tuple[str, int]]:
    t = datetime.now(timezone.utc)
    q = t.strftime("%Y%m%d%H") + f"{t.minute // 15}"
    return [(f"AUTHFAIL#ip#{ip}#{q}", IP_FAIL_LIMIT), (f"AUTHFAIL#all#{t.strftime('%Y%m%d%H')}", GLOBAL_FAIL_LIMIT)]


def auth_locked(ip: str) -> bool:
    for sk, limit in _fail_keys(ip):
        it = _table.get_item(Key={"pk": GPK, "sk": sk}).get("Item")
        if it and int(it.get("n", 0)) >= limit:
            return True
    return False


def record_auth_fail(ip: str) -> None:
    for sk, _ in _fail_keys(ip):
        _table.update_item(Key={"pk": GPK, "sk": sk}, UpdateExpression="ADD n :one",
                           ExpressionAttributeValues={":one": 1})


def claim_message(msg_id: str) -> bool:
    """Idempotency: True the first time a message id is seen, False after."""
    try:
        _table.put_item(Item={"pk": GPK, "sk": f"MSG#{msg_id}", "at": now_iso()},
                        ConditionExpression=Attr("sk").not_exists())
        return True
    except _table.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def put_photo(entry_id: str, data: bytes, fmt: str) -> str:
    key = f"photos/{BIZ}/{entry_id}.{fmt}"
    _s3.put_object(Bucket=BUCKET, Key=key, Body=data, ContentType=f"image/{fmt}",
                   ServerSideEncryption="AES256")
    return key


def photo_url(key: str, seconds: int = 300) -> str:
    return _s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=seconds)


def save_entry(e: dict) -> None:
    _table.put_item(Item={"pk": PK, "sk": f"ENTRY#{e['created_at']}#{e['id']}", "data": json.dumps(e, ensure_ascii=False)})


def add_event(kind: str, detail: dict) -> None:
    detail = dict(detail)
    at = detail.pop("at_override", None) or now_iso()
    _table.put_item(Item={"pk": PK, "sk": f"EVENT#{at}#{new_id()}",
                          "data": json.dumps({"kind": kind, "at": at, **detail}, ensure_ascii=False)})


def _query(prefix: str) -> list[dict]:
    items, kw = [], {"KeyConditionExpression": Key("pk").eq(PK) & Key("sk").begins_with(prefix)}
    while True:
        r = _table.query(**kw)
        items += r["Items"]
        if "LastEvaluatedKey" not in r:
            return items
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def entries() -> list[dict]:
    return [json.loads(i["data"]) for i in _query("ENTRY#")]


def get_entry(entry_id: str) -> dict | None:
    for e in entries():
        if e["id"] == entry_id:
            return e
    return None


def events(limit: int = 50) -> list[dict]:
    ev = [json.loads(i["data"]) for i in _query("EVENT#")]
    return sorted(ev, key=lambda x: x["at"], reverse=True)[:limit]


def opening_stock() -> dict[str, int]:
    return {i["sk"].split("#", 1)[1]: int(i["bags"]) for i in _query("STOCK0#")}


def set_opening_stock(item: str, bags: int) -> None:
    _table.put_item(Item={"pk": PK, "sk": f"STOCK0#{item}", "bags": bags})


def sent_reminders() -> set[str]:
    return {i["sk"].split("#", 1)[1] for i in _query("REMIND#")}


def mark_reminder(key: str, by: str) -> None:
    _table.put_item(Item={"pk": PK, "sk": f"REMIND#{key}", "by": by, "at": now_iso()})


def style_memory() -> dict[str, str]:
    """Per-shop shorthand learned from owner corrections, e.g. 'chn' -> 'cheeni'."""
    return {i["sk"].split("#", 1)[1]: i["means"] for i in _query("STYLE#")}


def learn(term: str, means: str) -> None:
    _table.put_item(Item={"pk": PK, "sk": f"STYLE#{term.lower()}", "means": means})


# ---------- Telegram phones and businesses (registry under GLOBAL) ----------

def tg_user(uid: str) -> dict | None:
    """{'biz', 'role', 'name'} for a joined phone, or None."""
    return _table.get_item(Key={"pk": GPK, "sk": f"TGUSER#{uid}"}).get("Item")


def tg_set_role(uid: str, biz: str, role: str, name: str) -> None:
    _table.put_item(Item={"pk": GPK, "sk": f"TGUSER#{uid}", "biz": biz, "role": role, "name": name[:40],
                          "at": now_iso()})


def tg_role(uid: str) -> str | None:
    it = tg_user(uid)
    return it.get("role") if it else None


def tg_first(role: str, biz: str | None = None) -> str | None:
    """Most recently joined phone with this role in this business."""
    biz = biz or BIZ
    hits = [i for i in _query_pk(GPK, "TGUSER#") if i.get("role") == role and i.get("biz") == biz]
    return max(hits, key=lambda i: i["at"])["sk"].split("#", 1)[1] if hits else None


def _query_pk(pk: str, prefix: str) -> list[dict]:
    items, kw = [], {"KeyConditionExpression": Key("pk").eq(pk) & Key("sk").begins_with(prefix)}
    while True:
        r = _table.query(**kw)
        items += r["Items"]
        if "LastEvaluatedKey" not in r:
            return items
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def pin_hash(pin: str, salt: str) -> str:
    import hashlib
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), 100_000).hex()


def create_business(owner_uid: str, name: str) -> tuple[str, str, dict]:
    """New business for a new owner: returns (biz id, 6-digit PIN, invite codes). PIN stored only hashed."""
    import secrets
    biz = "b" + secrets.token_hex(5)
    pin = f"{secrets.randbelow(1_000_000):06d}"
    salt = secrets.token_hex(8)
    invites = {"staff": "s" + secrets.token_hex(6), "buyer": "c" + secrets.token_hex(6)}
    _table.put_item(Item={"pk": GPK, "sk": f"BIZ#{biz}", "owner": owner_uid, "name": name[:40], "salt": salt,
                          "pin": pin_hash(pin, salt), "invites": invites, "at": now_iso()})
    for role, code in invites.items():
        _table.put_item(Item={"pk": GPK, "sk": f"INVITE#{code}", "biz": biz, "role": role})
    tg_set_role(owner_uid, biz, "owner", name)
    return biz, pin, invites


def business(biz: str) -> dict | None:
    return _table.get_item(Key={"pk": GPK, "sk": f"BIZ#{biz}"}).get("Item")


def new_pin(biz: str) -> str:
    import secrets
    pin, salt = f"{secrets.randbelow(1_000_000):06d}", secrets.token_hex(8)
    _table.update_item(Key={"pk": GPK, "sk": f"BIZ#{biz}"}, UpdateExpression="SET salt = :s, pin = :p",
                       ExpressionAttributeValues={":s": salt, ":p": pin_hash(pin, salt)})
    return pin


def invite(code: str) -> dict | None:
    if not code or len(code) > 40:
        return None
    return _table.get_item(Key={"pk": GPK, "sk": f"INVITE#{code}"}).get("Item")


def rate_ok(key: str, limit: int) -> bool:
    """Count one use of `key` today (UTC); False once the daily limit is passed."""
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    r = _table.update_item(Key={"pk": GPK, "sk": f"RATE#{key}#{day}"}, UpdateExpression="ADD n :one",
                           ExpressionAttributeValues={":one": 1}, ReturnValues="UPDATED_NEW")
    return int(r["Attributes"]["n"]) <= limit


def chat_history(uid: str) -> list[dict]:
    it = _table.get_item(Key={"pk": GPK, "sk": f"CHAT#{uid}"}).get("Item")
    return json.loads(it["data"]) if it else []


def save_chat(uid: str, turns: list[dict]) -> None:
    _table.put_item(Item={"pk": GPK, "sk": f"CHAT#{uid}", "data": json.dumps(turns[-12:], ensure_ascii=False)})


def clear_chat(uid: str) -> None:
    _table.delete_item(Key={"pk": GPK, "sk": f"CHAT#{uid}"})


def wipe_business(biz: str) -> int:
    """Delete every ledger item of one business (entries, events, reminders, stock). Registry stays."""
    pk, n = f"BIZ#{biz}", 0
    kw = {"KeyConditionExpression": Key("pk").eq(pk), "ProjectionExpression": "pk, sk"}
    while True:
        r = _table.query(**kw)
        with _table.batch_writer() as bw:
            for it in r["Items"]:
                bw.delete_item(Key={"pk": it["pk"], "sk": it["sk"]})
                n += 1
        if "LastEvaluatedKey" not in r:
            return n
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def put_pending(uid: str, data: dict) -> None:
    _table.put_item(Item={"pk": GPK, "sk": f"PENDING#{uid}", "biz": BIZ, "at": now_iso(),
                          "data": json.dumps(data, ensure_ascii=False)})


def get_pending(uid: str) -> dict | None:
    it = _table.get_item(Key={"pk": GPK, "sk": f"PENDING#{uid}"}).get("Item")
    if not it or it.get("biz") != BIZ:
        return None
    return json.loads(it["data"])


def clear_pending(uid: str) -> None:
    _table.delete_item(Key={"pk": GPK, "sk": f"PENDING#{uid}"})
