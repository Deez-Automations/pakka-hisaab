"""Create or update every AWS resource Pakka Hisaab needs. Safe to re-run.

  DynamoDB  pakka-ledger            on-demand, pk/sk, point-in-time recovery off (free plan, demo)
  S3        pakka-evidence-<acct>   private, public access blocked, SSE-S3
  IAM role  pakka-app-role          least privilege: this table, this bucket prefix,
                                    two named Claude models, its own log group
  Lambda    pakka-app               Python 3.13, Function URL (app checks the owner PIN)

Usage:  python deploy/deploy.py            (needs AWS_PROFILE with the project role)
The owner PIN is generated once and kept OUTSIDE the repo (~/.pakka/dashboard-pin.txt);
only its SHA-256 goes to Lambda.
"""

from __future__ import annotations

import hashlib
import io
import json
import secrets
import sys
import time
import zipfile
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

REGION = "ap-southeast-2"
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "pakka"
TABLE, ROLE, FN = "pakka-ledger", "pakka-app-role", "pakka-app"
PIN_FILE = Path.home() / ".pakka" / "dashboard-pin.txt"
MODELS = ["claude-sonnet-4-6", "claude-opus-4-6"]  # matches reader.FAST_MODEL / STRONG_MODEL

sess = boto3.Session(region_name=REGION)
acct = sess.client("sts").get_caller_identity()["Account"]
BUCKET = f"pakka-evidence-{acct}"
ddb, s3, iam, lam, logs = (sess.client(x) for x in ("dynamodb", "s3", "iam", "lambda", "logs"))


def table() -> str:
    try:
        ddb.create_table(TableName=TABLE, BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                               {"AttributeName": "sk", "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                                    {"AttributeName": "sk", "KeyType": "RANGE"}],
                         Tags=[{"Key": "project", "Value": "pakka-hisaab"}])
        ddb.get_waiter("table_exists").wait(TableName=TABLE)
        print("table created")
    except ddb.exceptions.ResourceInUseException:
        print("table exists")
    return ddb.describe_table(TableName=TABLE)["Table"]["TableArn"]


def bucket() -> None:
    try:
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        print("bucket created")
    except s3.exceptions.BucketAlreadyOwnedByYou:
        print("bucket exists")
    s3.put_public_access_block(Bucket=BUCKET, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    s3.put_bucket_encryption(Bucket=BUCKET, ServerSideEncryptionConfiguration={
        "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
    # Deny any non-TLS access to the evidence photos.
    s3.put_bucket_policy(Bucket=BUCKET, Policy=json.dumps({"Version": "2012-10-17", "Statement": [{
        "Sid": "TLSOnly", "Effect": "Deny", "Principal": "*", "Action": "s3:*",
        "Resource": [f"arn:aws:s3:::{BUCKET}", f"arn:aws:s3:::{BUCKET}/*"],
        "Condition": {"Bool": {"aws:SecureTransport": "false"}}}]}))


def role(table_arn: str) -> str:
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                                                     "Action": "sts:AssumeRole",
                                                     "Condition": {"StringEquals": {"aws:SourceAccount": acct}}}]}
    try:
        arn = iam.create_role(RoleName=ROLE, AssumeRolePolicyDocument=json.dumps(trust),
                              Description="Pakka Hisaab Lambda, least privilege")["Role"]["Arn"]
        print("role created")
        time.sleep(10)
    except iam.exceptions.EntityAlreadyExistsException:
        arn = iam.get_role(RoleName=ROLE)["Role"]["Arn"]
        print("role exists")
    profiles = [f"arn:aws:bedrock:{REGION}:{acct}:inference-profile/au.anthropic.{m}*" for m in MODELS]
    # au.* profiles route between Sydney and Melbourne.
    models = [f"arn:aws:bedrock:{r}::foundation-model/anthropic.{m}*" for m in MODELS
              for r in ("ap-southeast-2", "ap-southeast-4")]
    policy = {"Version": "2012-10-17", "Statement": [
        {"Sid": "Ledger", "Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query",
                    "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"],
         "Resource": table_arn},
        {"Sid": "Evidence", "Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject"],
         "Resource": f"arn:aws:s3:::{BUCKET}/photos/*"},
        {"Sid": "ReadParchi", "Effect": "Allow", "Action": ["bedrock:InvokeModel"], "Resource": profiles + models},
        {"Sid": "HearVoice", "Effect": "Allow", "Action": ["bedrock:InvokeModel"],
         "Resource": f"arn:aws:bedrock:{REGION}::foundation-model/mistral.voxtral-small-24b-2507"},
        {"Sid": "SpeakVoice", "Effect": "Allow", "Action": ["polly:SynthesizeSpeech"], "Resource": "*"},
        {"Sid": "AsyncSelf", "Effect": "Allow", "Action": ["lambda:InvokeFunction"],
         "Resource": f"arn:aws:lambda:{REGION}:{acct}:function:{FN}"},
        {"Sid": "Logs", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
         "Resource": f"arn:aws:logs:{REGION}:{acct}:log-group:/aws/lambda/{FN}:*"},
    ]}
    iam.put_role_policy(RoleName=ROLE, PolicyName="pakka-least-privilege", PolicyDocument=json.dumps(policy))
    return arn


def pin_hash() -> str:
    old = PIN_FILE.read_text(encoding="utf-8").strip() if PIN_FILE.exists() else ""
    if not (len(old) == 6 and old.isdigit()):
        # 6-digit numeric PIN; brute force is stopped by the app's lockout (5 wrong per IP per 15 min)
        PIN_FILE.parent.mkdir(parents=True, exist_ok=True)
        PIN_FILE.write_text(f"{secrets.randbelow(10**6):06d}", encoding="utf-8")
        print(f"new owner PIN written to {PIN_FILE}")
    return hashlib.sha256(PIN_FILE.read_text(encoding="utf-8").strip().encode()).hexdigest()


def package() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in SRC.rglob("*"):
            if p.is_file() and "__pycache__" not in p.parts:
                z.write(p, p.relative_to(SRC.parent).as_posix())
    return buf.getvalue()


META_FILE = Path.home() / ".pakka" / "meta.env"
VERIFY_FILE = Path.home() / ".pakka" / "wa-verify-token.txt"
TWILIO_FILE = Path.home() / ".pakka" / "twilio.env"
VONAGE_FILE = Path.home() / ".pakka" / "vonage.env"
TELEGRAM_FILE = Path.home() / ".pakka" / "telegram.env"
ELEVEN_FILE = Path.home() / ".pakka" / "elevenlabs.env"
TELEGRAM_GEN = Path.home() / ".pakka" / "telegram-generated.env"
VONAGE_TOKEN_FILE = Path.home() / ".pakka" / "vonage-webhook-token.txt"
META_KEYS = ("META_APP_SECRET", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_TOKEN", "OWNER_NUMBER",
             "STAFF_NUMBERS", "DEMO_BUYER_NUMBER", "WA_GRAPH_VERSION",
             "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_WHATSAPP_FROM",
             "VONAGE_API_KEY", "VONAGE_API_SECRET", "VONAGE_SIGNATURE_SECRET", "VONAGE_WHATSAPP_FROM",
             "ELEVENLABS_API_KEY", "ELEVENLABS_VOICE_ID", "ELEVENLABS_MODEL",
             "TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_USERNAME", "TELEGRAM_WEBHOOK_SECRET", "TG_JOIN_OWNER", "TG_JOIN_STAFF", "TG_JOIN_BUYER")


def meta_env() -> dict:
    """WhatsApp secrets from ~/.pakka/meta.env (outside the repo) plus a generated verify token."""
    if not VERIFY_FILE.exists():
        VERIFY_FILE.write_text(secrets.token_urlsafe(24), encoding="utf-8")
    if not VONAGE_TOKEN_FILE.exists():
        VONAGE_TOKEN_FILE.write_text(secrets.token_urlsafe(24), encoding="utf-8")
    out = {"WA_VERIFY_TOKEN": VERIFY_FILE.read_text(encoding="utf-8").strip(),
           "VONAGE_WEBHOOK_TOKEN": VONAGE_TOKEN_FILE.read_text(encoding="utf-8").strip()}
    if not TELEGRAM_GEN.exists():  # webhook secret + one join code per role (owner/staff/buyer)
        TELEGRAM_GEN.write_text(f"TELEGRAM_WEBHOOK_SECRET={secrets.token_urlsafe(32)}\n"
                                f"TG_JOIN_OWNER=own{secrets.token_hex(5)}\nTG_JOIN_STAFF=stf{secrets.token_hex(5)}\n"
                                f"TG_JOIN_BUYER=buy{secrets.token_hex(5)}\n", encoding="utf-8")
    for f in (META_FILE, TWILIO_FILE, VONAGE_FILE, TELEGRAM_FILE, TELEGRAM_GEN, ELEVEN_FILE):
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() in META_KEYS and v.strip():
                out[k.strip()] = v.strip()
    print("whatsapp settings:", ", ".join(sorted(k for k in out if k not in ("WA_VERIFY_TOKEN", "VONAGE_WEBHOOK_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "ELEVENLABS_API_KEY")
                                           and not k.startswith("TG_JOIN"))) or "none yet")
    return out


def function(role_arn: str) -> str:
    env = {"Variables": {"PAKKA_TABLE": TABLE, "PAKKA_BUCKET": BUCKET, "PAKKA_BIZ": "demo",
                         "PAKKA_TOKEN_SHA256": pin_hash(), **meta_env()}}
    code = package()
    try:
        logs.create_log_group(logGroupName=f"/aws/lambda/{FN}")
    except logs.exceptions.ResourceAlreadyExistsException:
        pass
    logs.put_retention_policy(logGroupName=f"/aws/lambda/{FN}", retentionInDays=7)
    try:
        lam.get_function(FunctionName=FN)
        lam.update_function_code(FunctionName=FN, ZipFile=code)
        lam.get_waiter("function_updated_v2").wait(FunctionName=FN)
        layer = (Path.home() / ".pakka" / "av-layer-arn.txt")
        extra = {"Layers": [layer.read_text(encoding="utf-8").strip()]} if layer.exists() else {}
        lam.update_function_configuration(FunctionName=FN, Environment=env, Timeout=120, MemorySize=1024, **extra)
        print("function updated")
    except lam.exceptions.ResourceNotFoundException:
        for attempt in range(6):
            try:
                lam.create_function(FunctionName=FN, Runtime="python3.13", Role=role_arn, Handler="pakka.app.handler",
                                    Code={"ZipFile": code}, Timeout=120, MemorySize=1024, Environment=env,
                                    Architectures=["arm64"], Tags={"project": "pakka-hisaab"})
                break
            except lam.exceptions.InvalidParameterValueException as e:  # role not yet assumable
                if attempt == 5:
                    raise
                print("waiting for role...", str(e)[:80])
                time.sleep(8)
        print("function created")
    lam.get_waiter("function_active_v2").wait(FunctionName=FN)
    lam.get_waiter("function_updated_v2").wait(FunctionName=FN)
    try:
        url = lam.get_function_url_config(FunctionName=FN)["FunctionUrl"]
    except lam.exceptions.ResourceNotFoundException:
        url = lam.create_function_url_config(FunctionName=FN, AuthType="NONE")["FunctionUrl"]
        lam.add_permission(FunctionName=FN, StatementId="public-url", Action="lambda:InvokeFunctionUrl",
                           Principal="*", FunctionUrlAuthType="NONE")
        try:
            lam.add_permission(FunctionName=FN, StatementId="public-url-invoke", Action="lambda:InvokeFunction",
                               Principal="*", InvokedViaFunctionUrl=True)
        except (ClientError, TypeError) as e:  # older APIs do not need/accept this
            print("note:", str(e)[:120])
    return url


def main() -> int:
    t = table()
    bucket()
    r = role(t)
    url = function(r)
    print("DASHBOARD:", url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
