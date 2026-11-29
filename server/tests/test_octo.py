"""Octo contract, account isolation and integration with the existing candidate pipeline."""

import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from bodrod.clients.navidrome import Credentials
from bodrod.reco.engine import Candidate, Seed
from bodrod.reco.keys import track_key
from bodrod.reco.library import LibrarySnapshot
from bodrod.reco.octo import OctoAdapter, OctoError

from .test_engine import FakeAdapter, make


def test_metadata_only_per_user_contract():
    calls = []

    def handler(request):
        assert request.method == "POST"
        assert request.url.path == "/rest/getSimilarSongs2.view"
        assert not request.url.query
        form = parse_qs(request.content.decode())
        calls.append(form)
        return httpx.Response(
            200,
            json={
                "subsonic-response": {
                    "status": "ok",
                    "similarSongs2": {
                        "song": [
                            {"artist": "New", "title": "Track", "duration": 123, "isrc": ["TEST123"]},
                        ]
                    },
                }
            },
        )

    adapter = OctoAdapter(httpx.AsyncClient(transport=httpx.MockTransport(handler)), "http://octo:8080")
    assert not adapter.available("alice")[0]
    adapter.remember(Credentials("alice", "alice-token", "alice-salt"))
    assert not adapter.available("bob")[0]
    seeds = [Seed("Seed", "Title", 1, "nd-1"), Seed("Seed2", "Title2", 0.5, "nd-2")]
    found = asyncio.run(adapter.candidates("alice", seeds))
    assert len(found) == 1
    assert found[0].source == "octo" and found[0].seed_weight == 1
    assert found[0].duration_ms == 123000 and found[0].ids == {"isrc": "TEST123"}
    assert all(c["u"] == ["alice"] and c["t"] == ["alice-token"] for c in calls)
    assert asyncio.run(adapter.candidates("bob", seeds)) == []
    assert len(calls) == 2


def test_auth_failure_is_safe_and_requires_reauthentication():
    adapter = OctoAdapter(
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json={
                        "subsonic-response": {
                            "status": "failed",
                            "error": {"code": 40, "message": "secret-token"},
                        }
                    },
                ),
            )
        ),
        "http://octo:8080",
    )
    adapter.remember(Credentials("alice", "secret-token", "salt"))
    with pytest.raises(OctoError) as error:
        asyncio.run(adapter.candidates("alice", [Seed("Seed", "Title", 1, "1")]))
    assert "secret-token" not in str(error.value)
    assert not adapter.available("alice")[0]


def test_overlap_does_not_raise_score_and_identity_filters(tmp_path):
    library = LibrarySnapshot(library_isrc={"ISRC1": "1"}, library_mbid={"mbid1": "2"})
    engine, reco, store = make(tmp_path, [FakeAdapter("lastfm", []), FakeAdapter("octo", [])], library)
    reco.block_user("alice", "Banned", "Track", "reject")
    raw = [
        Candidate("New", "Track", "lastfm", 0.5),
        Candidate("New", "Track", "octo", 1),
        Candidate("New", "Track", "octo", 1),
        Candidate("Other spelling", "ISRC", "octo", 1, ids={"isrc": "ISRC1"}),
        Candidate("Other spelling", "MBID", "octo", 1, ids={"mbid": "mbid1"}),
        Candidate("Banned", "Track", "octo", 1),
    ]
    result = asyncio.run(engine._score("alice", raw, {"lastfm": 1, "octo": 1}, 20, 0))
    assert len(result) == 1 and result[0].score == 0.5
    assert result[0].sources == ["lastfm", "octo"]
    assert result[0].key == track_key("New", "Track")


def test_source_failure_does_not_stop_other_sources_or_leak_details(tmp_path):
    class Broken(FakeAdapter):
        async def candidates(self, username, seeds):
            raise RuntimeError("http://octo?password=secret")

    engine, _, _ = make(
        tmp_path,
        [
            Broken("octo", []),
            FakeAdapter("lastfm", [Candidate("New", "Track", "lastfm", 0.5)]),
        ],
    )
    assert len(asyncio.run(engine.recommend("alice", 10))) == 1
    source = next(s for s in engine.describe("alice")["sources"] if s["name"] == "octo")
    assert source["reason"] == "Источник временно недоступен"
    other = next(s for s in engine.describe("bob")["sources"] if s["name"] == "octo")
    assert other["reason"] is None


def test_credentials_survive_restart_without_crossing_accounts(tmp_path):
    path = tmp_path / "users.json"
    first = OctoAdapter(httpx.AsyncClient(), "http://octo:8080", str(path))
    first.remember(Credentials("alice", "token", "salt"))
    second = OctoAdapter(httpx.AsyncClient(), "http://octo:8080", str(path))
    assert second.available("alice")[0]
    assert not second.available("bob")[0]


def test_external_identity_dedup_and_pending_request(tmp_path):
    from bodrod.models import RequestKind

    engine, _, store = make(tmp_path, [FakeAdapter("octo", [])])
    request, _ = store.create(
        username="pool:alice",
        kind=RequestKind.TRACK,
        artist="Queued",
        title="Track",
        album=None,
        duration_ms=None,
        cover_url=None,
    )
    request.state["recommendationIds"] = {"isrc": "pending"}
    store.save(request)
    raw = [
        Candidate("Different name", "Queued", "octo", 1, ids={"isrc": "PENDING"}),
        Candidate("Artist", "Track", "octo", 0.6, ids={"isrc": "NEW"}),
        Candidate("Artist spelling", "Track spelling", "octo", 0.8, ids={"isrc": "NEW"}),
    ]
    result = asyncio.run(engine._score("alice", raw, {"octo": 1}, 20, 0))
    assert len(result) == 1 and result[0].score == 0.8
    assert result[0].ids == {"isrc": "NEW"}


def test_source_last_update_and_count_are_per_user(tmp_path):
    engine, _, _ = make(tmp_path, [FakeAdapter("octo", [Candidate("Artist", "Track", "octo", 0.7)])])
    asyncio.run(engine.recommend("alice", 10))
    alice = engine.describe("alice")["sources"][0]
    bob = engine.describe("bob")["sources"][0]
    assert alice["lastUpdated"] and alice["candidateCount"] == 1
    assert bob["lastUpdated"] is None and bob["candidateCount"] == 0
