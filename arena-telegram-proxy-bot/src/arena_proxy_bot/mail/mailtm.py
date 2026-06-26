import asyncio
import re
import secrets
import string
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from bs4 import BeautifulSoup
from loguru import logger


MAIL_TM_BASE_URL = "https://api.mail.tm"
URL_RE = re.compile(r"https?://[^\s<>\")']+", re.IGNORECASE)


@dataclass(frozen=True)
class MailAccount:
    address: str
    password: str
    token: str


class MailTmError(RuntimeError):
    pass


class MailTmClient:
    def __init__(self, timeout: float = 20.0) -> None:
        self._client = httpx.AsyncClient(
            base_url=MAIL_TM_BASE_URL,
            timeout=timeout,
            headers={"User-Agent": "arena-telegram-proxy-bot/0.1"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def create_account(self) -> MailAccount:
        domains = await self._get_domains()
        if not domains:
            raise MailTmError("mail.tm returned no available domains")

        password = secrets.token_urlsafe(24)
        alphabet = string.ascii_lowercase + string.digits

        for _ in range(10):
            local_part = "arena" + "".join(secrets.choice(alphabet) for _ in range(14))
            address = f"{local_part}@{secrets.choice(domains)}"
            response = await self._client.post(
                "/accounts", json={"address": address, "password": password}
            )
            if response.status_code == 201:
                token = await self._create_token(address, password)
                logger.info("Created temporary mailbox {}", address)
                return MailAccount(address=address, password=password, token=token)
            if response.status_code not in {400, 409, 422}:
                raise MailTmError(f"mail.tm account creation failed: {response.text}")

        raise MailTmError("could not create a unique mail.tm account")

    async def wait_for_confirmation_link(
        self,
        account: MailAccount,
        *,
        timeout_sec: int,
        arena_host: str = "arena.ai",
    ) -> str:
        deadline = datetime.now(UTC) + timedelta(seconds=timeout_sec)
        headers = {"Authorization": f"Bearer {account.token}"}

        while datetime.now(UTC) < deadline:
            response = await self._client.get("/messages", headers=headers)
            response.raise_for_status()
            messages = response.json().get("hydra:member", [])

            for message in messages:
                message_id = message.get("id")
                if not message_id:
                    continue
                detail = await self._client.get(f"/messages/{message_id}", headers=headers)
                detail.raise_for_status()
                link = self._extract_confirmation_link(detail.json(), arena_host)
                if link:
                    logger.info("Found Arena confirmation email")
                    return link

            await asyncio.sleep(4)

        raise MailTmError("confirmation email did not arrive before timeout")

    async def _get_domains(self) -> list[str]:
        response = await self._client.get("/domains?page=1")
        response.raise_for_status()
        payload = response.json()
        return [
            item["domain"]
            for item in payload.get("hydra:member", [])
            if item.get("domain") and item.get("isActive", True)
        ]

    async def _create_token(self, address: str, password: str) -> str:
        response = await self._client.post("/token", json={"address": address, "password": password})
        response.raise_for_status()
        token = response.json().get("token")
        if not token:
            raise MailTmError("mail.tm token response did not include token")
        return token

    def _extract_confirmation_link(self, payload: dict, arena_host: str) -> str | None:
        chunks: list[str] = []
        html = payload.get("html")
        if isinstance(html, list):
            chunks.extend(str(item) for item in html)
        elif isinstance(html, str):
            chunks.append(html)
        text = payload.get("text")
        if isinstance(text, str):
            chunks.append(text)

        for chunk in chunks:
            soup = BeautifulSoup(chunk, "html.parser")
            for anchor in soup.find_all("a", href=True):
                href = str(anchor["href"])
                if self._looks_like_confirmation(href, arena_host):
                    return href
            for match in URL_RE.findall(soup.get_text(" ") + " " + chunk):
                clean = match.rstrip(".,;]")
                if self._looks_like_confirmation(clean, arena_host):
                    return clean

        return None

    @staticmethod
    def _looks_like_confirmation(url: str, arena_host: str) -> bool:
        lower = url.lower()
        return arena_host.lower() in lower and any(
            marker in lower for marker in ("verify", "confirm", "activate", "auth", "magic")
        )
