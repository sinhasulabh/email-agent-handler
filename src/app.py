import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response

from .a2a_client import AgentClient
from .gmail_client import GmailClient

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

POLL_TOKEN = os.environ.get("POLL_TOKEN", "")

gmail = GmailClient()
agent = AgentClient()

# In-memory dedup guard — prevents double-processing if two poll requests overlap.
# Safe for single Cloud Run instance; use Firestore / Redis for multi-instance.
_processed_ids: set[str] = set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await asyncio.to_thread(gmail.authenticate)
    existing_ids = await asyncio.to_thread(gmail.list_all_unread_ids)
    _processed_ids.update(existing_ids)
    logger.info("Seeded %d pre-existing unread message(s) — skipping them.", len(existing_ids))
    yield
    await agent.close()


app = FastAPI(title="Mail Handler", lifespan=lifespan)


def _check_token(request: Request) -> None:
    if POLL_TOKEN and not hmac.compare_digest(
        request.query_params.get("token", ""), POLL_TOKEN
    ):
        raise HTTPException(status_code=403, detail="Invalid token")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/poll")
async def poll(request: Request):
    """Called by Cloud Scheduler on a regular interval (e.g. every minute)."""
    _check_token(request)
    asyncio.create_task(_fetch_and_process_unread())
    return Response(status_code=204)


async def _fetch_and_process_unread() -> None:
    try:
        messages = await asyncio.to_thread(gmail.list_unread)
    except Exception as exc:
        logger.error("Failed to list unread messages: %s", exc, exc_info=True)
        return

    for msg_ref in messages:
        msg_id: str = msg_ref["id"]
        if msg_id in _processed_ids:
            continue
        _processed_ids.add(msg_id)
        asyncio.create_task(_handle_email(msg_id))


async def _handle_email(message_id: str) -> None:
    try:
        message = await asyncio.to_thread(gmail.get_message, message_id)
        parsed = gmail.parse_email(message)

        our_email = await asyncio.to_thread(gmail.get_user_email)
        if our_email.lower() in parsed["from"].lower():
            logger.info("Skipping own message %s", message_id)
            _processed_ids.discard(message_id)
            return

        logger.info("Processing email from %s: %s", parsed["from"], parsed["subject"])

        prompt = (
            f"You received an email.\n"
            f"From: {parsed['from']}\n"
            f"Subject: {parsed['subject']}\n\n"
            f"{parsed['body']}"
        )

        reply_text = await agent.send_message(prompt)
        logger.info("Agent reply (first 120 chars): %s", reply_text[:120])

        await asyncio.to_thread(gmail.send_reply, parsed, reply_text)
        await asyncio.to_thread(gmail.mark_as_read, message_id)
        logger.info("Reply sent to %s", parsed["from"])

    except Exception as exc:
        logger.error("Failed to handle message %s: %s", message_id, exc, exc_info=True)
        _processed_ids.discard(message_id)  # allow retry on next poll
