"""Short microphone clips stay in memory. Shazam receives only the signature."""

import asyncio
import io
import wave

from aiohttp_retry import ExponentialRetry
from fastapi import HTTPException, Request
from shazamio import Shazam
from shazamio.client import HTTPClient

RATE = 16000
CLIP_BYTES = RATE * 2 * 8


async def identify(request: Request) -> dict[str, str]:
    if request.headers.get("content-type") != "application/octet-stream":
        raise HTTPException(415)
    pcm = bytearray()
    try:
        async with asyncio.timeout(12):
            async for chunk in request.stream():
                if len(pcm) + len(chunk) > CLIP_BYTES:
                    raise HTTPException(413)
                pcm.extend(chunk)
    except TimeoutError:
        raise HTTPException(408) from None
    if len(pcm) != CLIP_BYTES:
        raise HTTPException(400)
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "NONE"))
        wav.writeframes(pcm)
    try:
        async with asyncio.timeout(10), HTTPClient(ExponentialRetry(attempts=1)) as client:
            result = await Shazam(http_client=client).recognize(audio.getvalue())
        if result.get("matches") == [] and not result.get("track"):
            return {}
        track = result["track"]
        artist, title = track["subtitle"].strip(), track["title"].strip()
        if not artist or not title:
            raise ValueError
        return {"artist": artist, "title": title}
    except TimeoutError:
        raise HTTPException(504) from None
    except Exception:
        raise HTTPException(502) from None
