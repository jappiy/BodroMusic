"""Octo 2026.11.15: metadata-only song radio, personalized by existing bodrod seeds.

Only getSimilarSongs2 is called: no stream, star, scrobble, download or feedback.
Credentials belong to the listener, never the service administrator.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx

from ..clients.navidrome import API_VERSION, CLIENT_NAME, Credentials
from .engine import Candidate, Seed
from .keys import track_key


class OctoError(Exception):
    """Safe user-facing error; never includes a URL, token or upstream response."""


class OctoAdapter:
    name = "octo"

    def __init__(self, http: httpx.AsyncClient, url: str | None, credentials_file: str | None = None) -> None:
        self._http = http
        self._url = (url or "").rstrip("/")
        self._credentials_file = Path(credentials_file) if credentials_file else None
        self._creds: dict[str, Credentials] = {}
        if credentials_file and Path(credentials_file).is_file():
            try:
                for user, item in json.loads(Path(credentials_file).read_text(encoding="utf-8")).items():
                    self._creds[user] = Credentials(user, item["token"], item["salt"])
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ValueError("Некорректный файл учётных данных Octo") from None

    def remember(self, creds: Credentials) -> None:
        """Reuse verified credentials; optional protected file survives service restarts."""
        if creds.username in self._creds:
            return
        self._creds[creds.username] = creds
        if self._url and self._credentials_file:
            self._save_credentials()

    def _save_credentials(self) -> None:
        path = self._credentials_file
        if path is None:
            return
        # Provision the parent as a private, writable secret mount; never use the library or DB.
        temporary = path.with_suffix(".tmp")
        try:
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as output:
                json.dump({u: {"token": c.token, "salt": c.salt} for u, c in self._creds.items()}, output)
            os.replace(temporary, path)
        except OSError:
            # Authentication itself must not fail because a secret mount is read-only.
            import logging

            logging.getLogger(__name__).warning("Octo: не удалось сохранить учётные данные в защищённый файл")

    def available(self, username: str) -> tuple[bool, str | None]:
        if not self._url:
            return False, "Не задан OCTO_URL"
        if username not in self._creds:
            return False, "Откройте BodroMusic под своей учётной записью после запуска сервера"
        return True, None

    async def candidates(self, username: str, seeds: list[Seed]) -> list[Candidate]:
        if not self.available(username)[0]:
            return []
        creds = self._creds[username]
        found: dict[str, Candidate] = {}
        try:
            # Bound both remote work and latency of the existing pool scheduler.
            async with asyncio.timeout(90):
                for seed in sorted((s for s in seeds if s.song_id), key=lambda s: -s.weight)[:6]:
                    response = await self._http.post(
                        f"{self._url}/rest/getSimilarSongs2.view",
                        data={
                            "u": creds.username,
                            "t": creds.token,
                            "s": creds.salt,
                            "v": API_VERSION,
                            "c": CLIENT_NAME,
                            "f": "json",
                            "id": seed.song_id,
                            "count": "30",
                            "octoMix": "client",
                        },
                        timeout=25,
                        follow_redirects=False,
                    )
                    response.raise_for_status()
                    body = response.json().get("subsonic-response") or {}
                    if body.get("status") != "ok":
                        code = (body.get("error") or {}).get("code")
                        if code in (40, 41, 44, 50):
                            self._creds.pop(username, None)
                            self._save_credentials()
                            raise OctoError("Octo отклонил учётные данные; войдите в BodroMusic снова")
                        raise OctoError("Octo вернул ошибку Subsonic")
                    for song in (body.get("similarSongs2") or {}).get("song") or []:
                        artist, title = song.get("artist"), song.get("title")
                        if not artist or not title:
                            continue
                        # Native-library rows are filtered centrally, alongside external rows.
                        isrcs = song.get("isrc") or []
                        isrc = isrcs[0] if isinstance(isrcs, list) and isrcs else isrcs
                        ids = {
                            k: str(v)
                            for k, v in {
                                "isrc": isrc,
                                "mbid": song.get("musicBrainzId"),
                            }.items()
                            if v
                        }
                        item = Candidate(
                            artist,
                            title,
                            self.name,
                            0.7,
                            seed.weight,
                            album=song.get("album"),
                            duration_ms=int(float(song["duration"]) * 1000) if song.get("duration") else None,
                            seed_title=seed.title,
                            ids=ids,
                            seed=seed.artist,
                        )
                        key = track_key(artist, title)
                        if key not in found or found[key].seed_weight < item.seed_weight:
                            found[key] = item
        except (httpx.HTTPError, TimeoutError):
            raise OctoError("Octo недоступен или не ответил вовремя") from None
        except (ValueError, TypeError, AttributeError):
            raise OctoError("Некорректный ответ Octo") from None
        return list(found.values())
