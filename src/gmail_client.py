import base64
import email.message
import json
import logging
import os
import ssl
import threading
from pathlib import Path
from typing import Any, Callable, TypeVar

import httplib2
import google_auth_httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.modify",
]

TOKEN_PATH = Path("token.json")
CREDENTIALS_PATH = Path("credentials.json")

T = TypeVar("T")

_STALE_CONNECTION_ERRORS = (
    ssl.SSLError,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


class GmailClient:
    def __init__(self) -> None:
        self._creds: Credentials | None = None
        self._service = None
        self._user_email: str | None = None
        self._lock = threading.Lock()

    def authenticate(self) -> None:
        creds = self._load_credentials()

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
                self._save_credentials(creds)
            else:
                if not CREDENTIALS_PATH.exists():
                    raise FileNotFoundError(
                        "credentials.json not found. Download it from Google Cloud Console "
                        "(APIs & Services → Credentials → OAuth 2.0 Client IDs)."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
                creds = flow.run_local_server(port=0)
                self._save_credentials(creds)

        self._creds = creds
        self._service = self._build_service()

    def _build_service(self):
        """Build a Gmail service with a fresh httplib2 connection."""
        http = google_auth_httplib2.AuthorizedHttp(
            self._creds, http=httplib2.Http()
        )
        return build("gmail", "v1", http=http, cache_discovery=False)

    def _load_credentials(self) -> Credentials | None:
        if token_json := os.environ.get("GMAIL_TOKEN_JSON"):
            return Credentials.from_authorized_user_info(json.loads(token_json), SCOPES)
        if TOKEN_PATH.exists():
            return Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
        return None

    def _save_credentials(self, creds: Credentials) -> None:
        if not os.environ.get("GMAIL_TOKEN_JSON"):
            TOKEN_PATH.write_text(creds.to_json())

    def _call(self, fn: Callable[[], T]) -> T:
        """Execute a Gmail API call, rebuilding the service once on stale connection errors."""
        with self._lock:
            try:
                return fn()
            except _STALE_CONNECTION_ERRORS:
                logger.warning("Stale connection detected, rebuilding Gmail service and retrying")
                self._service = self._build_service()
                return fn()

    @property
    def service(self):
        if self._service is None:
            raise RuntimeError("Not authenticated. Call authenticate() first.")
        return self._service

    def get_user_email(self) -> str:
        if self._user_email is None:
            profile = self._call(
                lambda: self.service.users().getProfile(userId="me").execute()
            )
            self._user_email = profile["emailAddress"]
        return self._user_email

    def list_unread(self, max_results: int = 50) -> list[dict[str, Any]]:
        response = self._call(
            lambda: self.service.users()
            .messages()
            .list(userId="me", q="is:unread in:INBOX", maxResults=max_results)
            .execute()
        )
        return response.get("messages", [])

    def list_all_unread_ids(self) -> set[str]:
        """Paginate through all unread INBOX messages and return their IDs."""
        ids: set[str] = set()
        page_token: str | None = None
        while True:
            response = self._call(
                lambda: self.service.users()
                .messages()
                .list(userId="me", q="is:unread in:INBOX", maxResults=500, pageToken=page_token)
                .execute()
            )
            for msg in response.get("messages", []):
                ids.add(msg["id"])
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        return ids

    def get_message(self, message_id: str) -> dict[str, Any]:
        return self._call(
            lambda: self.service.users()
            .messages()
            .get(userId="me", id=message_id, format="full")
            .execute()
        )

    def parse_email(self, message: dict[str, Any]) -> dict[str, str]:
        headers = {
            h["name"].lower(): h["value"]
            for h in message["payload"]["headers"]
        }
        return {
            "id": message["id"],
            "thread_id": message["threadId"],
            "from": headers.get("from", ""),
            "to": headers.get("to", ""),
            "subject": headers.get("subject", "(no subject)"),
            "message_id": headers.get("message-id", ""),
            "references": headers.get("references", ""),
            "body": self._extract_body(message["payload"]),
        }

    def _extract_body(self, payload: dict[str, Any]) -> str:
        mime = payload.get("mimeType", "")
        if mime == "text/plain":
            data = payload.get("body", {}).get("data", "")
            return base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")
        if mime.startswith("multipart/"):
            for part in payload.get("parts", []):
                text = self._extract_body(part)
                if text:
                    return text
        return ""

    def send_reply(self, original: dict[str, str], reply_body: str) -> None:
        sender = self.get_user_email()
        subject = original["subject"]
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"

        refs = f"{original['references']} {original['message_id']}".strip()

        msg = email.message.EmailMessage()
        msg["From"] = sender
        msg["To"] = original["from"]
        msg["Subject"] = subject
        msg["In-Reply-To"] = original["message_id"]
        msg["References"] = refs
        msg.set_content(reply_body)

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        self._call(
            lambda: self.service.users().messages().send(
                userId="me",
                body={"raw": raw, "threadId": original["thread_id"]},
            ).execute()
        )

    def mark_as_read(self, message_id: str) -> None:
        self._call(
            lambda: self.service.users().messages().modify(
                userId="me",
                id=message_id,
                body={"removeLabelIds": ["UNREAD"]},
            ).execute()
        )
