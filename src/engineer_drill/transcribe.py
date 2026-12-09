from __future__ import annotations

import base64
import binascii
import json
import urllib.error
import urllib.request

from .config import Config, DrillError

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_IMAGE_BYTES = 1536 * 1024

PROMPT = """Transcribe this handwritten answer exactly. Keep line breaks and code layout.
Write [unclear] for an illegible word. Do not correct, complete, or improve it.
The question it answers is given only to help read ambiguous words:
{question}
Output only the transcribed text."""


def decode_png(image: object) -> bytes:
    if not isinstance(image, str):
        raise ValueError("image must be a base64 PNG string")
    try:
        data = base64.b64decode(image, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("image is not valid base64") from exc
    if not data.startswith(PNG_MAGIC):
        raise ValueError("image must be a PNG")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image exceeds 1.5 MiB")
    return data


def transcribe(config: Config, png: bytes, question: str) -> str:
    """Read handwriting with a vision model behind an OpenAI-compatible endpoint."""
    url = base64.b64encode(png).decode("ascii")
    body = {
        "model": config.transcribe_model,
        "temperature": 0,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT.format(question=question[:2000])},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + url}},
                ],
            }
        ],
    }
    request = urllib.request.Request(
        config.transcribe_url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + config.transcribe_api_key,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=config.transcribe_timeout) as response:
            payload = json.loads(response.read(1024 * 1024))
        text = payload["choices"][0]["message"]["content"]
    except (OSError, urllib.error.URLError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise DrillError(f"Handwriting transcription failed: {exc}") from exc
    if not isinstance(text, str):
        raise DrillError("Handwriting transcription returned no text")
    return text.strip()
