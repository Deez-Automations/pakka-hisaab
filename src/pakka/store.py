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
        it = _table.get_item(Key={"pk": PK, "sk": sk}).get("Item")
        if it and int(it.get("n", 0)) >= limit:
            return True
    return False


def record_auth_fail(ip: str) -> None:
    for sk, _ in _fail_keys(ip):
        _table.update_item(Key={"pk": PK, "sk": sk}, UpdateExpression="ADD n :one",
                           ExpressionAttributeValues={":one": 1})


def claim_message(msg_id: str) -> bool:
    """Idempotency: True the first time a message id is seen, False after."""
    try:
        _table.put_item(Item={"pk": PK, "sk": f"MSG#{msg_id}", "at": now_iso()},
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


# ---------- Telegram phones (role from a secret join link) ----------

def tg_set_role(uid: str, role: str, name: str) -> None:
    _table.put_item(Item={"pk": PK, "sk": f"TGUSER#{uid}", "role": role, "name": name[:40], "at": now_iso()})


def tg_role(uid: str) -> str | None:
    it = _table.get_item(Key={"pk": PK, "sk": f"TGUSER#{uid}"}).get("Item")
    return it.get("role") if it else None


def tg_first(role: str) -> str | None:
    """Most recently joined phone with this role (the demo has one owner and one buyer)."""
    hits = [i for i in _query("TGUSER#") if i.get("role") == role]
    return max(hits, key=lambda i: i["at"])["sk"].split("#", 1)[1] if hits else None
