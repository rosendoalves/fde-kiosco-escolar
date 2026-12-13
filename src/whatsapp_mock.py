"""Servidor de prueba que imita la API de envío de WhatsApp Cloud (PE5). No hace falta una cuenta real.

Acepta POST /{version}/{phone_number_id}/messages con el mismo cuerpo que la API real:
    {"messaging_product": "whatsapp", "to": "549381...", "type": "text", "text": {"body": "..."}}
exige el token Bearer y responde como la API real ({"messages": [{"id": "wamid..."}]}).
Guarda cada mensaje en memoria; GET /sent los lista (lo usa el script de la demo para ver las respuestas).

Uso:
    uvicorn whatsapp_mock:app --app-dir src --port 8002
"""
from __future__ import annotations

import os
import secrets
import threading
import time

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="WhatsApp Cloud API (mock)")
_sent: list[dict] = []
_lock = threading.Lock()


class Text(BaseModel):
    body: str = Field(min_length=1, max_length=4096)   # límite de la API real
    preview_url: bool = False


class OutgoingMessage(BaseModel):
    messaging_product: str = Field(pattern="^whatsapp$")
    recipient_type: str = "individual"
    to: str = Field(pattern=r"^\d{8,15}$")
    type: str = Field(pattern="^text$")
    text: Text


@app.post("/{version}/{phone_number_id}/messages")
def send(version: str, phone_number_id: str, msg: OutgoingMessage, authorization: str = Header(default="")):
    if authorization != f"Bearer {os.getenv('WHATSAPP_TOKEN', 'dev-only-whatsapp-token')}":
        raise HTTPException(401, {"error": {"message": "Invalid OAuth access token.", "code": 190}})
    wamid = "wamid.MOCK" + secrets.token_hex(8).upper()
    with _lock:
        _sent.append({"id": wamid, "to": msg.to, "body": msg.text.body, "phone_number_id": phone_number_id,
                      "ts": time.time()})
    return {"messaging_product": "whatsapp", "contacts": [{"input": msg.to, "wa_id": msg.to}],
            "messages": [{"id": wamid}]}


@app.get("/sent")
def sent(to: str = ""):
    with _lock:
        return [m for m in _sent if not to or m["to"] == to]


@app.delete("/sent")
def clear():
    with _lock:
        _sent.clear()
    return {"cleared": True}
