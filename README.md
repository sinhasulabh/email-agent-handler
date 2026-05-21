# Mail Handler

Monitors a Gmail inbox for new emails, routes each one through an A2A agent, and sends the agent's reply back to the original sender. Only processes emails received **after the service starts** — pre-existing unread emails are skipped.

---

## Architecture

```
 STARTUP
 ───────
 Container boots
      │
      ▼
 Authenticate with Gmail API
      │
      ▼
 List ALL current unread emails ──► add to skip list
 (pre-existing unreads are ignored going forward)


 EVERY MINUTE (runtime)
 ───────────────────────
 Cloud Scheduler
      │  POST /poll?token=...
      ▼
 Cloud Run  ──► returns 204 immediately
      │
      │  (background task)
      ▼
 Gmail API: list unread INBOX messages
      │
      ▼
 For each message not in skip list:
      │
      ├──► skip if sent by ourselves (prevent reply loops)
      │
      ▼
 Fetch full message (subject, body, sender)
      │
      ▼
 A2A Agent
      │  prompt: From + Subject + Body
      │  response: reply text
      ▼
 Gmail API: send reply + mark as read
```

### Files

| File | Role |
|---|---|
| `src/gmail_client.py` | Gmail API wrapper (list unread, read, reply, mark-as-read) |
| `src/a2a_client.py` | A2A JSON-RPC client using `a2a-sdk` |
| `src/app.py` | FastAPI server — `/poll` endpoint called by Cloud Scheduler |
| `auth.py` | One-time local OAuth2 token setup |
| `main.py` | Uvicorn entry point |

---

## Prerequisites

- Python 3.13+
- `uv` installed (`pip install uv`)
- A GCP project with billing enabled
- `gcloud` CLI authenticated (`gcloud auth login`)
- Docker Desktop installed (for building the image)

---

## Step 1 — Enable GCP APIs

```bash
gcloud services enable gmail.googleapis.com \
  run.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com cloudscheduler.googleapis.com \
  --project=YOUR_PROJECT_ID
```

---

## Step 2 — Create OAuth2 credentials

1. Go to **Google Cloud Console → APIs & Services → OAuth consent screen**
   - User type: **External**
   - Add your Gmail address as a **Test user**
   - Add scopes: `gmail.readonly`, `gmail.send`, `gmail.modify`
2. Go to **APIs & Services → Credentials**
3. Click **Create Credentials → OAuth 2.0 Client ID**
4. Application type: **Desktop app**
5. Download the JSON and save it as `credentials.json` in the project root

---

## Step 3 — Run the one-time auth flow (locally)

```bash
uv sync
uv run python auth.py
```

This opens a browser, asks you to sign in with Google, and writes `token.json`.

---

## Step 4 — Store the token in Secret Manager

```bash
PROJECT_ID=YOUR_PROJECT_ID
PROJECT_NUMBER=$(gcloud projects describe $PROJECT_ID --format='value(projectNumber)')

gcloud secrets create gmail-token \
  --data-file=token.json \
  --project=$PROJECT_ID

# Grant Cloud Run access to the secret
gcloud secrets add-iam-policy-binding gmail-token \
  --member="serviceAccount:$PROJECT_NUMBER-compute@developer.gserviceaccount.com" \
  --role="roles/secretmanager.secretAccessor" \
  --project=$PROJECT_ID
```

---

## Step 5 — Build and push the Docker image

```bash
# Authenticate Docker with GAR
gcloud auth configure-docker us-central1-docker.pkg.dev

# Build for linux/amd64 (required for Cloud Run, even on Apple Silicon)
docker build --platform linux/amd64 \
  -t us-central1-docker.pkg.dev/$PROJECT_ID/REPO_NAME/mail-handler:latest .

docker push us-central1-docker.pkg.dev/$PROJECT_ID/REPO_NAME/mail-handler:latest
```

---

## Step 6 — Deploy to Cloud Run

```bash
# Generate a secret token to protect the /poll endpoint
POLL_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
echo "Save this token: $POLL_TOKEN"

AGENT_BASE_URL=https://your-agent-url.run.app   # replace with your A2A agent URL

gcloud run deploy mail-handler \
  --image us-central1-docker.pkg.dev/$PROJECT_ID/REPO_NAME/mail-handler:latest \
  --region us-central1 \
  --allow-unauthenticated \
  --min-instances=0 \
  --set-env-vars "POLL_TOKEN=$POLL_TOKEN,AGENT_BASE_URL=$AGENT_BASE_URL" \
  --set-secrets "GMAIL_TOKEN_JSON=gmail-token:latest" \
  --project=$PROJECT_ID
```

Note the deployed URL — you need it for the next step (e.g. `https://mail-handler-xxxx.run.app`).

---

## Step 7 — Set up Cloud Scheduler

```bash
SERVICE_URL=https://mail-handler-xxxx.run.app   # replace with your Cloud Run URL

gcloud scheduler jobs create http poll-mail \
  --schedule="* * * * *" \
  --uri="$SERVICE_URL/poll?token=$POLL_TOKEN" \
  --http-method=POST \
  --location=us-central1 \
  --project=$PROJECT_ID
```

---

## Step 8 — Verify deployment

```bash
# Health check
curl $SERVICE_URL/health
# {"status":"ok"}

# Trigger a manual poll
curl -X POST "$SERVICE_URL/poll?token=$POLL_TOKEN"
```

Check logs:
```bash
gcloud logging read \
  "resource.type=cloud_run_revision AND resource.labels.service_name=mail-handler" \
  --limit=50 \
  --order=desc \
  --project=$PROJECT_ID \
  --format="value(timestamp, textPayload, jsonPayload.message)"
```

On startup, logs will show:
```
Seeded N pre-existing unread message(s) — skipping them.
```

---

## Redeploying after code changes

```bash
docker build --platform linux/amd64 \
  -t us-central1-docker.pkg.dev/$PROJECT_ID/REPO_NAME/mail-handler:latest .
docker push us-central1-docker.pkg.dev/$PROJECT_ID/REPO_NAME/mail-handler:latest

gcloud run deploy mail-handler \
  --image us-central1-docker.pkg.dev/$PROJECT_ID/REPO_NAME/mail-handler:latest \
  --region us-central1 \
  --min-instances=0 \
  --project=$PROJECT_ID
```

---

## Local development

```bash
cp .env.example .env
# Set POLL_TOKEN in .env (can be any string locally)

uv sync
uv run python auth.py   # first time only
uv run python main.py   # starts server on :8080
```

Test the poll endpoint:
```bash
curl -X POST "localhost:8080/poll?token=YOUR_TOKEN"
```

---

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `AGENT_BASE_URL` | Yes | Base URL of the A2A agent (e.g. `https://your-agent.run.app`) |
| `POLL_TOKEN` | Recommended | Shared secret for `/poll` as `?token=` |
| `GMAIL_TOKEN_JSON` | Cloud Run only | Injected from Secret Manager via `--set-secrets` |
