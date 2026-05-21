import logging
import os

import httpx
from a2a.client.card_resolver import A2ACardResolver
from a2a.client.client import Client
from a2a.client.client_factory import ClientFactory
from a2a.types import Message, Part, Role, SendMessageRequest

logger = logging.getLogger(__name__)

AGENT_BASE_URL = os.environ.get("AGENT_BASE_URL", "")


class AgentClient:
    def __init__(self, base_url: str = AGENT_BASE_URL) -> None:
        self.base_url = base_url
        self._http: httpx.AsyncClient | None = None
        self._client: Client | None = None

    async def _get_client(self) -> Client:
        if self._client is None:
            self._http = httpx.AsyncClient(timeout=120.0)
            resolver = A2ACardResolver(self._http, self.base_url)
            card = await resolver.get_agent_card()
            # The v0.3 agent card embeds its own localhost URL — override with the
            # actual deployment URL so requests reach the right host.
            for iface in card.supported_interfaces:
                iface.url = self.base_url
            self._client = ClientFactory().create(card)
        return self._client

    async def send_message(self, text: str) -> str:
        client = await self._get_client()
        request = SendMessageRequest(
            message=Message(
                role=Role.ROLE_USER,
                parts=[Part(text=text)],
            )
        )

        texts: list[str] = []
        async for response in client.send_message(request):
            payload = response.WhichOneof("payload")
            logger.debug("A2A payload type: %s", payload)

            if payload == "message":
                texts.extend(self._parts_text(response.message.parts))

            elif payload == "task":
                task = response.task
                # Completed tasks put the reply in status.message
                if task.HasField("status") and task.status.HasField("message"):
                    texts.extend(self._parts_text(task.status.message.parts))
                # Fallback: last agent turn in conversation history
                if not texts:
                    for msg in reversed(list(task.history)):
                        if msg.role == Role.ROLE_AGENT:
                            found = self._parts_text(msg.parts)
                            if found:
                                texts.extend(found)
                                break

            elif payload == "status_update":
                update = response.status_update
                if update.HasField("message"):
                    texts.extend(self._parts_text(update.message.parts))

        return "\n".join(texts) or "(no response)"

    @staticmethod
    def _parts_text(parts) -> list[str]:
        return [p.text for p in parts if p.WhichOneof("content") == "text"]

    async def close(self) -> None:
        if self._http:
            await self._http.aclose()
