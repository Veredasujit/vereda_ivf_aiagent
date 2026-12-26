"""Vedronix WhatsApp gateway client: POST {"number", "text"} with X-API-Key."""
import httpx

from app.leads import config


class WhatsAppError(Exception):

    def __init__(self, message: str, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


async def send_text(client: httpx.AsyncClient, number: str, text: str) -> None:
    try:
        response = await client.post(
            config.WHATSAPP_URL,
            json={"number": number, "text": text},
            headers={"X-API-Key": config.WHATSAPP_KEY},
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise WhatsAppError(f"gateway unreachable: {type(exc).__name__}: {exc}") from exc

    status, body = response.status_code, response.text[:300]

    # A wrong key or a logged-out phone gets fixed by a person, after which the
    # same message goes through, so these stay in the queue.
    if (
        status in (401, 403, 408, 409, 429)
        or status >= 500
        or "instance_not_connected" in body
    ):
        raise WhatsAppError(f"gateway {status}: {body}")
    if status >= 300:
        raise WhatsAppError(f"rejected {status}: {body}", retryable=False)

    try:
        data = response.json()
    except ValueError:
        return
    if isinstance(data, dict) and (
        data.get("ok") is False
        or data.get("success") is False
        or str(data.get("status", "")).lower() in ("error", "failed", "failure")
    ):
        raise WhatsAppError(f"gateway reported failure: {body}")
