"""Reset the demo business and load labelled DEMO DATA.

Run from the repo root:  AWS_PROFILE=invariant python deploy/seed_demo.py
Deletes every item under BIZ#demo (entries, events, reminders, stock, lockout counters),
then writes fresh made-up data. Never touches anything else.
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-2")
os.environ.setdefault("PAKKA_TABLE", "pakka-ledger")
os.environ.setdefault("PAKKA_BUCKET", "")  # seeding writes no photos
os.environ.setdefault("PAKKA_BIZ", "demo")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from boto3.dynamodb.conditions import Key  # noqa: E402

from pakka import app, store  # noqa: E402


def main() -> int:
    t = store._table
    kw = {"KeyConditionExpression": Key("pk").eq(store.PK), "ProjectionExpression": "pk, sk"}
    n = 0
    while True:
        r = t.query(**kw)
        with t.batch_writer() as bw:
            for it in r["Items"]:
                if it["sk"].startswith("TGUSER#"):
                    continue  # keep phones that joined the Telegram bot
                bw.delete_item(Key={"pk": it["pk"], "sk": it["sk"]})
                n += 1
        if "LastEvaluatedKey" not in r:
            break
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    print(f"cleared {n} demo items")
    app.seed()
    print("DEMO DATA loaded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
