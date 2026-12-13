"""Formato de WhatsApp Business (Cloud API) para el canal del kiosco (PE5): firma, lectura y envío de mensajes.

- Entrada: el webhook recibe el JSON de la documentación de WhatsApp Cloud API
  (object=whatsapp_business_account -> entry[].changes[].value.messages[]) firmado con HMAC-SHA256 del cuerpo
  crudo en el encabezado X-Hub-Signature-256 ("sha256=<hex>"), como lo manda Meta.
- Salida: POST {WHATSAPP_API_URL}/{versión}/{phone_number_id}/messages con un mensaje de texto. En desarrollo
  WHATSAPP_API_URL apunta al servidor de prueba (src/whatsapp_mock.py).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time
from typing import Optional

import httpx
from pydantic import BaseModel

log = logging.getLogger("whatsapp")
API_VERSION = "v21.0"
MAX_BODY = 4096


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, header: Optional[str]) -> bool:
    """Compara en tiempo constante sobre los BYTES CRUDOS del pedido (antes de parsear el JSON)."""
    if not header or not header.startswith("sha256="):
        return False
    return hmac.compare_digest(sign(secret, body), header)


class IncomingMessage(BaseModel):
    id: str                      # wamid: identificador único del evento (para la idempotencia)
    sender: str                  # número de quien escribe (wa_id)
    name: str = ""
    timestamp: int               # segundos Unix, firmado como parte del cuerpo
    type: str
    text: Optional[str] = None


def parse_messages(payload: dict) -> list[IncomingMessage]:
    """Saca los mensajes de un webhook de WhatsApp. Los avisos de estado (entregado, leído) no traen messages."""
    out = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c.get("wa_id"): c.get("profile", {}).get("name", "") for c in value.get("contacts", [])}
            for m in value.get("messages", []):
                out.append(IncomingMessage(id=m["id"], sender=m["from"], name=names.get(m["from"], ""),
                                           timestamp=int(m["timestamp"]), type=m.get("type", ""),
                                           text=(m.get("text") or {}).get("body")))
    return out


def text_message_payload(sender: str, text: str, name: str = "", ts: Optional[int] = None,
                         msg_id: Optional[str] = None, phone_number_id: str = "PHONE_NUMBER_ID") -> dict:
    """Un mensaje de texto entrante con el formato de la documentación de WhatsApp Cloud API (para la demo y tests)."""
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WHATSAPP_BUSINESS_ACCOUNT_ID",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "5493815550000", "phone_number_id": phone_number_id},
                    "contacts": [{"profile": {"name": name}, "wa_id": sender}],
                    "messages": [{"from": sender, "id": msg_id or "wamid." + secrets.token_hex(12).upper(),
                                  "timestamp": str(int(ts if ts is not None else time.time())),
                                  "type": "text", "text": {"body": text}}],
                },
            }],
        }],
    }


class WhatsAppSender:
    """Envía mensajes de texto con la API de WhatsApp Cloud (o el mock). Reintenta 2 veces ante fallas de red/5xx."""

    def __init__(self, base_url: Optional[str] = None, token: Optional[str] = None,
                 phone_number_id: Optional[str] = None, http: Optional[httpx.Client] = None, attempts: int = 3):
        self.base_url = (base_url or os.getenv("WHATSAPP_API_URL", "http://127.0.0.1:8002")).rstrip("/")
        self.token = token or os.getenv("WHATSAPP_TOKEN", "dev-only-whatsapp-token")
        self.phone_number_id = phone_number_id or os.getenv("WHATSAPP_PHONE_NUMBER_ID", "PHONE_NUMBER_ID")
        self.http = http or httpx.Client(base_url=self.base_url, timeout=5.0)
        self.attempts = attempts

    def send(self, to: str, body: str) -> str:
        if len(body) > MAX_BODY:
            body = body[: MAX_BODY - 1] + "…"
        msg = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, "type": "text",
               "text": {"preview_url": False, "body": body}}
        last = ""
        for attempt in range(1, self.attempts + 1):
            try:
                r = self.http.post(f"/{API_VERSION}/{self.phone_number_id}/messages", json=msg,
                                   headers={"Authorization": f"Bearer {self.token}"})
                if r.status_code < 500:
                    r.raise_for_status()
                    return r.json()["messages"][0]["id"]
                last = f"HTTP {r.status_code}"
            except httpx.TransportError as e:
                last = type(e).__name__
            time.sleep(0.2 * attempt)
        raise RuntimeError(f"No se pudo enviar el mensaje de WhatsApp a {to}: {last}")
