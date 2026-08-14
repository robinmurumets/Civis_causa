"""
llm.py — única puerta de salida hacia el modelo de lenguaje (OpenAI).

Está aparte para que compose.py (redactar correos) y categorise.py (clasificar
organizaciones) no dupliquen la misma llamada HTTP.
"""
import json
import urllib.request

from config import OPENAI_API_KEY, OPENAI_MODEL


def call_json(messages: list[dict], max_tokens: int = 600,
              temperature: float = 0.7) -> str:
    """Pide al modelo una respuesta en JSON y devuelve el texto crudo.

    Se fuerza response_format=json_object: el modelo no puede responder con
    prosa, así que quien llame solo tiene que hacer json.loads.
    """
    if not OPENAI_API_KEY:
        raise RuntimeError("Falta OPENAI_API_KEY en .env")

    payload = json.dumps({
        "model": OPENAI_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }).encode()

    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {OPENAI_API_KEY}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read())
    return data["choices"][0]["message"]["content"]
