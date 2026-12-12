<p align="center"><img src="docs/banner.png" alt="Pakka Hisaab: turns handwritten parchis and voice notes into a checked khata" width="100%"></p>

# Pakka Hisaab · *kacchi parchi se pakka hisaab*

**Team Invariant** · AWSome Build Hackathon 1.0 (GIKI, 11–12 Dec 2026) · Theme: *Karobar, Redefined* · Tracks: Orders & Operations, Customers

Pakka Hisaab is **Numa**, an AI khata (ledger) assistant that lives in the chat a wholesale shop already uses. Staff send a photo of the handwritten parchi, or simply say what they sold. Numa reads it, **code checks every sum**, clean entries go into the khata, and the owner only hears about the ones that do not add up.

**Demo video (2 min 15 s, 1080p, with sound):** [watch or download](https://github.com/Deez-Automations/pakka-hisaab/releases/download/v1.0/pakka-hisaab-demo-1080p.mp4) · [release page](https://github.com/Deez-Automations/pakka-hisaab/releases/tag/v1.0)

---

## The problem, in a trader's own words

We built this from an interview with **Hassan Ali of Agha Plastics**, a plastic raw-material trader on Ravi Road, Lahore. He reviewed the points below.

- **Every sale makes four papers:** a record parchi, a bill, a delivery challan and the daily khata. At night someone types all of it again into accounting software.
- *"Aik entry bhool jao tou sara account disrupted."* Forget one entry and the whole account is off. Two staff doing the same job produce double entries and wrong client details.
- **Credit lives on a signed slip.** On the due date the seller shows the signature and confirms where the money was actually paid.
- **Staff already send parchi photos on WhatsApp**, where they get buried among hundreds of messages. Voice notes are unclear.
- **He tried three or four apps.** Per-seat fees and training put them off.
- **His own estimate: about 36 hours a week** go into this.
- **He asked for Urdu voice entry himself.** He says this is what distributors need, and he asks every tech person he meets to build it.

These points come from one trader describing his market. They are not a survey.

## What Numa does

| | |
|---|---|
| **Snap** | Send a photo of the parchi. Claude on Amazon Bedrock reads the handwriting; code redoes the maths. Clean entries are booked automatically, and only mismatches go to the owner. |
| **Speak** | Send a voice note in Urdu, Roman Urdu or English, with Punjabi and Pashto trade words ("Madina Packages ko das bori PPCO di, athaarah hazaar paanch sau wali..."). Code computes the totals and Numa reads the entry back, by voice too. Nothing is saved until the person says *haan* or taps Save. |
| **Correct** | "Bismillah wali parchi mein line 2 ka amount 97,200 hai". Numa shows the entry before and after and re-checks it. |
| **Remind** | Numa lists who owes what. **No message goes to a buyer until the owner says yes.** Reminders are warm and polite, timing can be set per buyer, and a 9 am check asks the owner first. Due dates are never changed by chat. |
| **Roles** | Owner, staff and buyer. Staff can add entries and correct only their own; every staff change alerts the owner. |
| **Dashboard** | For the owner, behind a PIN: today's sales, credit and cash, a *to check* queue with the parchi photo as proof, the full khata, buyers with due dates, stock with oversell warnings, and a CSV export for accounting software. A separate staff PIN shows records only. |

## How it stays trustworthy

**AI reads. Code decides. A person approves.**

1. **The model only reads.** It copies each line of the parchi, then fills fields, leaving anything unclear empty instead of guessing.
2. **The parchi carries its own checksum,** and code verifies it ([`src/pakka/checks.py`](src/pakka/checks.py)):
   - bags × rate = line total
   - the lines add up to the total
   - the amount in words matches the figures
   - payments plus balance equal the total

   Each parchi gets a verdict: **VERIFIED**, **UNVERIFIABLE** or **FAILED**. If the first read fails the checks, a second, independent read by a stronger model runs; it never sees the first read's numbers.
3. **Money is whole rupees in code.** Every number Numa speaks is turned into words by code, so her voice cannot say an amount that differs from the one on screen.
4. **People approve anything risky.** Saving a spoken entry, correcting numbers and messaging a buyer all need a tap or a plain "haan". Code, not the model, decides what counts as a yes.
5. **User messages are data, not instructions.** The model picks one action from a fixed list, and code checks the sender's role before doing it.

## Built on AWS

```mermaid
flowchart LR
  A[Telegram chat<br/>WhatsApp connector built] --> B[AWS Lambda<br/>Function URL]
  B --> C[Amazon Bedrock<br/>Claude reads and understands<br/>Mistral Voxtral hears]
  B --> D[(Amazon DynamoDB<br/>khata, one partition per business)]
  B --> E[(Amazon S3<br/>private parchi photos)]
  F[Amazon EventBridge<br/>9 am check] --> B
  B --> G[Voice replies<br/>ElevenLabs, Amazon Polly backup]
  B --> H[Owner dashboard<br/>PIN protected]
```

| Service | Used for |
|---|---|
| **AWS Lambda** | The whole app: chat webhook, checks, dashboard and API (Python 3.13, arm64) |
| **Amazon Bedrock** | Claude Sonnet 4.6 reads parchis and understands messages. Claude Opus 4.6 gives a second read only when the maths fails. Mistral Voxtral turns voice notes into text. |
| **Amazon DynamoDB** | The khata, with each business isolated in its own partition |
| **Amazon S3** | Parchi photos, private and encrypted, opened through short-lived links |
| **Amazon EventBridge** | The daily 9 am reminder check, which asks the owner before anything is sent |
| **Amazon Polly** | Backup voice |

**Cost:** about 1 to 4 US cents per parchi. This is our estimate, from token counts at list prices: about $0.013 per photo on Sonnet, and about $0.035 when it escalates to Opus.

## Repository

```
src/pakka/
  app.py          Lambda entry: routes, parchi pipeline, dashboard API, per-business PIN check
  bot.py          Numa: roles, understanding, entries, corrections, reminders, voice replies
  assistant.py    Plain-language understanding (Claude): picks one action from a fixed list
  reader.py       Reads a parchi photo (Bedrock vision) with the two-read ladder
  checks.py       The maths checks that decide every verdict
  ledger.py       Khata views: totals, buyer balances, stock, reminders, CSV
  store.py        DynamoDB and S3: per-business partitions, PINs, rate limits
  voice.py        Voice notes: OGG to WAV, Voxtral speech-to-text, ElevenLabs or Polly voice
  telegram_tg.py  Telegram transport (live demo)
  whatsapp.py, twilio_wa.py, vonage_wa.py   WhatsApp transports (built, not live)
  web/index.html  Owner and staff dashboard
deploy/           Deploy script, demo data loader, voice layer, Telegram setup, 9 am schedule
tests/            41 unit tests
docs/             Banner
```

## Run it

```bash
# tests
PYTHONPATH=src python -m unittest discover -s tests

# deploy to your own AWS account (region ap-southeast-2)
AWS_PROFILE=<profile> python deploy/deploy.py          # Lambda, DynamoDB, S3, IAM role, Function URL
AWS_PROFILE=<profile> python deploy/seed_demo.py       # load labelled DEMO DATA
AWS_PROFILE=<profile> python deploy/telegram_setup.py  # connect the Telegram bot
AWS_PROFILE=<profile> python deploy/schedule_morning.py  # 9 am EventBridge check
```

Secrets are never stored in this repository. The deploy script reads them from files in `~/.pakka/` on the deploying machine: the Telegram bot token, the ElevenLabs key and the WhatsApp provider keys. It stores only a hash of the demo dashboard PIN.

## Data

The code, tests and demo database use **made-up data labelled DEMO DATA**. The demo video also shows a **real sample parchi from Agha Plastics, shared by the trader for this project.**

## Honest limitations

- **The live demo runs on Telegram.** WhatsApp's business sign-up sends SMS codes, and those did not reach our Pakistani numbers. The WhatsApp connectors (Meta Cloud API, Twilio, Vonage) are built and tested in the code.
- **Speech-to-text runs on Mistral Voxtral (Bedrock).** Amazon Transcribe is not available on our account's plan, and it has no Urdu model.
- **Punjabi and Pashto are understood through trade vocabulary,** not full language models.
- **The checks catch readings that are inconsistent, but not a misread in a field that has nothing to check it against** (for example a bill number). That is why every entry keeps its photo as proof.

## Next

- Go live on WhatsApp.
- Pilot with Agha Plastics and other Ravi Road traders.
- Fine-tune an open speech model on Urdu, Punjabi and Pashto trade speech.

---

Built during the hackathon, 11–12 Dec 2026. No prior code reused.
