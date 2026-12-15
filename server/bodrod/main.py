"""HTTP API сервиса. Авторизация — те же учётные данные Subsonic, что и у Navidrome."""

import asyncio
import contextlib
import hashlib
import hmac
import logging
import os
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from . import __version__, recognition
from .cleanup import CleanupError, CleanupService, _remap
from .clients.lidarr import LidarrClient
from .clients.navidrome import Credentials, NavidromeClient
from .clients.slskd import SlskdClient
from .config import Settings
from .db import MaintenanceAction, MaintenanceRun, Store
from .likes_import import LikesImport, LikesImportError
from .lyrics import LrcLib, LyricsProvider, LyricsService, YandexLyrics
from .maintenance import MaintenanceError, MaintenanceService
from .metadata.discover import DiscoverService
from .metadata.facts import ArtistFacts
from .metadata.images import ImageLookup
from .metadata.lastfm import LastFmClient, LastFmProvider
from .metadata.lookup import build_chain
from .metadata.providers import DeezerProvider, MetadataProvider, YandexMusicProvider
from .metadata.similar import SimilarTracks
from .models import (
    AnalysisJobs,
    AnalysisResult,
    AnalysisStatus,
    ArtistFactsOut,
    ArtistPopular,
    BlockEntryOut,
    BlocklistPage,
    BlurbOut,
    BlurbsIn,
    BlurbsOut,
    ChartEntryOut,
    ChartOut,
    CleanupUser,
    CreateRequest,
    CreateRequestsBatch,
    DeleteSongResult,
    DeleteSongsRequest,
    DiscoverResponse,
    DislikedSong,
    DownloadRequestOut,
    EngineCandidate,
    EngineOut,
    EnginePreviewItem,
    EngineRun,
    EngineSourceOut,
    EngineUpdate,
    ExportArtistOut,
    ExportArtistsUpdate,
    ExportPlaylistOut,
    ExportStart,
    ExportStatus,
    FeedbackBatch,
    FeedbackResult,
    HarvestAccount,
    HarvestStatus,
    LibraryCheck,
    LibraryCheckRequest,
    MaintenanceActionOut,
    MaintenanceActionsPage,
    MaintenanceRunOut,
    MaintenanceScheduleUpdate,
    MaintenanceStatus,
    MaintenanceSummary,
    PlaylistAudit,
    PoolHidden,
    PoolItemOut,
    PoolOut,
    PoolStatusRequest,
    RequestKind,
    ServiceInfo,
    SimilarSongs,
    SourcesOut,
    SourcesUpdate,
    TrackCandidate,
    WaveModeOut,
    WaveNextOut,
    WaveNextRequest,
    YandexLinksUpdate,
)
from .navidrome_db import NavidromeDb, NdSong
from .playlist_audit import build_audit
from .reco.analysis import AnalysisService
from .reco.blurbs import BlurbService, LlmWriter
from .reco.charts import ChartsService, ChartTrack, build_sources
from .reco.engine import (
    CandidateEngine,
    DeezerAdapter,
    LastFmAdapter,
    ListenBrainzAdapter,
    YandexArchiveAdapter,
)
from .reco.harvest import YandexHarvester
from .reco.library import LibraryIndex
from .reco.octo import OctoAdapter
from .reco.pool import PoolService
from .reco.store import RecoStore
from .reco.wave import WaveService
from .reco.yandex_account import YandexAccountApi
from .reco.yandex_links import YandexLinks
from .sources.base import KIND_NAMES, DirectSource
from .sources.export import YandexExport
from .sources.placer import Placer
from .sources.registry import SourceRegistry
from .sources.wanted import LidarrWantedSync
from .sources.yandex import YandexMetadata, YandexMusicApi, YandexSource
from .sources.yandex_tokens import YandexTokens
from .sources.youtube import YouTubeSource, YtDlpProcess, YtMusicClient
from .worker import Worker

log = logging.getLogger("bodrod")

AUTH_CACHE_TTL_S = 600


@dataclass
class Services:
    settings: Settings
    store: Store
    navidrome: NavidromeClient
    discover: DiscoverService
    worker: Worker
    auth_cache: dict[str, tuple[str, float]]
    cleanup: CleanupService | None = None
    maintenance: MaintenanceService | None = None
    navidrome_db: NavidromeDb | None = None
    yandex: YandexSource | None = None
    youtube: YouTubeSource | None = None
    export: YandexExport | None = None
    wanted: LidarrWantedSync | None = None
    reco: RecoStore | None = None
    library_index: LibraryIndex | None = None
    harvester: YandexHarvester | None = None
    pool: PoolService | None = None
    engine: CandidateEngine | None = None
    charts: ChartsService | None = None
    analysis: AnalysisService | None = None
    yandex_links: YandexLinks | None = None
    facts: ArtistFacts | None = None
    wave: WaveService | None = None
    similar: SimilarTracks | None = None
    lyrics: LyricsService | None = None
    blurbs: BlurbService | None = None
    likes: LikesImport | None = None
    octo: OctoAdapter | None = None
    images: ImageLookup | None = None


COVER_MAX_BYTES = 8 * 1024 * 1024
COVER_TIMEOUT_S = 10


def make_cover_fetcher(http: httpx.AsyncClient):
    """Обложка из каталога: только картинка, не больше 8 МБ (Яндекс 1000×1000), таймаут 10 с. `None` — нет."""

    async def fetch(url: str) -> tuple[bytes, str] | None:
        async with http.stream("GET", url, timeout=COVER_TIMEOUT_S) as response:
            response.raise_for_status()
            mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if not mime.startswith("image/"):
                return None
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > COVER_MAX_BYTES:
                    log.warning("Обложка больше 8 МБ, пропускаем: %s", url)
                    return None
            return bytes(data), mime

    return fetch


def build_services(settings: Settings, http: httpx.AsyncClient) -> Services:
    os.makedirs(settings.data_dir, exist_ok=True)
    store = Store(settings.db_path)
    navidrome = NavidromeClient(
        http, settings.navidrome_url, settings.navidrome_admin_user, settings.navidrome_admin_password
    )
    slskd = SlskdClient(http, settings.slskd_url, settings.slskd_api_key) if settings.slskd_enabled else None
    lidarr = (
        LidarrClient(
            http,
            settings.lidarr_url,
            settings.lidarr_api_key,
            settings.lidarr_root_folder,
            settings.lidarr_quality_profile_id,
            settings.lidarr_metadata_profile_id,
        )
        if settings.lidarr_enabled
        else None
    )
    # Источники загрузки: реестр знает порядок и переключатели; прямые источники — Яндекс и YouTube.
    direct: dict[str, DirectSource] = {}
    registry = SourceRegistry(store, settings, direct, slskd is not None, lidarr is not None)
    delay = (settings.yandex_delay_min_s, settings.yandex_delay_max_s)
    navidrome_db = NavidromeDb(settings.navidrome_db) if settings.navidrome_db else None
    yandex_links = YandexLinks(
        store,
        settings.yandex_users,
        settings.yandex_accounts,
        (lambda: [u.username for u in navidrome_db.users()]) if navidrome_db is not None else None,
    )
    yandex_tokens = YandexTokens(
        settings.yandex_accounts,
        settings.yandex_token,
        lambda token: YandexMusicApi(token, delay),
        settings.yandex_check_interval_s,
        link=yandex_links.yandex_login,
    )
    yandex_tokens.log_startup()
    library_ready = bool(settings.library_dir)
    yandex = YandexSource(yandex_tokens, library_ready, settings.yandex_check_interval_s, settings.preview_ratio)
    yandex_api = yandex.api  # общий токен (или без токена): поиск, метаданные, чарт
    youtube = YouTubeSource(
        YtMusicClient(settings.youtube_proxy),
        YtDlpProcess(settings.ytdlp_dir, settings.youtube_proxy),
        library_ready,
        settings.preview_ratio,
        settings.ytdlp_auto_update,
        settings.ytdlp_update_interval_s,
    )
    direct.update({"yandex": yandex, "youtube": youtube})
    yandex_metadata = YandexMetadata(yandex_api, registry.yandex_metadata)
    log.info("Цепочка источников: %s", ", ".join(registry.order()))
    metadata_token = yandex_tokens.resolve(None)
    providers: list[MetadataProvider] = [
        YandexMusicProvider(http, metadata_token.token if metadata_token else None, registry.yandex_metadata)
    ]
    if settings.deezer_enabled:
        providers.append(DeezerProvider(http))
    lastfm = LastFmClient(http, settings.lastfm_api_key) if settings.lastfm_api_key else None
    catalogs = {p.name: p for p in providers} | ({"lastfm": LastFmProvider(lastfm)} if lastfm else {})
    discover_providers = [catalogs[name] for name in settings.discover_providers if name in catalogs]
    log.info("Каталоги поиска: %s", ", ".join(p.name for p in discover_providers) or "нет")
    cover_fetcher = make_cover_fetcher(http)
    files_lock = asyncio.Lock()
    cleanup = CleanupService(settings, store, navidrome, navidrome_db, lidarr, files_lock) if navidrome_db else None
    maintenance = None
    if navidrome_db and settings.maintenance_enabled:
        cover_chain = build_chain(settings.cover_providers, http, providers, settings.discogs_token, lastfm)
        tag_chain = build_chain(settings.tag_providers, http, providers, settings.discogs_token, lastfm)
        log.info(
            "Источники обложек: %s; тегов: %s",
            ", ".join(p.name for p in cover_chain) or "нет",
            ", ".join(p.name for p in tag_chain if p.tags) or "нет",
        )
        maintenance = MaintenanceService(
            settings, store, navidrome, navidrome_db, lidarr, cover_chain, tag_chain, cover_fetcher, files_lock
        )
    lyrics = None
    if navidrome_db and settings.lyrics_enabled:
        # Свой экземпляр API со своей паузой: массовый сбор не ждёт в общей очереди загрузок.
        lyrics_delay = (settings.lyrics_yandex_delay_s, settings.lyrics_yandex_delay_s * 1.5)
        lyrics_tokens = [settings.yandex_token] + [yandex_tokens.account_token(u) for u in yandex_tokens.users]
        lyrics_providers: list[LyricsProvider] = [
            YandexLyrics([YandexMusicApi(t, lyrics_delay) for t in dict.fromkeys(lyrics_tokens) if t])
        ]
        if settings.lyrics_lrclib:
            lyrics_providers.append(
                LrcLib(http, f"BodroMusic/{__version__} (bodrod; https://github.com/jappiy/BodroMusic)")
            )
        lyrics = LyricsService(
            store,
            navidrome_db,
            lyrics_providers,
            music_dir=settings.music_dir,
            navidrome_music_dir=settings.navidrome_music_dir,
            skip_dirs=[settings.quarantine_path, settings.reserve_path],
            files_lock=files_lock,
            scan=navidrome.start_scan,
        )
        if maintenance is not None:
            maintenance.lyrics = lyrics
    placer = Placer(settings, store, cover_fetcher, yandex_metadata)
    worker = Worker(
        store, settings, navidrome, slskd, lidarr, cover_fetcher=cover_fetcher, registry=registry, placer=placer
    )
    wanted = None
    if lidarr is not None and settings.lidarr_wanted_sync:
        wanted = LidarrWantedSync(store, settings, lidarr, worker)
    export = YandexExport(store, settings, yandex, placer, worker, navidrome) if library_ready else None
    reco = RecoStore(store)
    pool_prefix = _remap(settings.discovery_path, settings.music_dir, settings.navidrome_music_dir)
    library_index = LibraryIndex(
        navidrome_db,
        navidrome,
        pool_prefix,
        path_map=lambda path: _remap(path, settings.music_dir, settings.navidrome_music_dir),
    )
    if navidrome_db is not None:
        worker.song_by_path = library_index.song_by_path
    worker.on_finish.append(lambda _request: library_index.invalidate())
    pool = PoolService(store, reco, settings, navidrome, navidrome_db, library_index)
    pool.wake_worker = worker.wake
    pool.cancel_request = worker.cancel
    engine = None
    octo = OctoAdapter(http, settings.octo_url, settings.octo_credentials_file)
    blurbs_ref: list[BlurbService] = []  # подводки создаются ниже, а движку нужна ссылка
    if settings.engine_enabled:
        adapters = [
            LastFmAdapter(lastfm, library_index),
            DeezerAdapter(http, settings.deezer_enabled),
            ListenBrainzAdapter(http, settings.listenbrainz_token, settings.listenbrainz_users),
            YandexArchiveAdapter(reco, yandex_links),
            octo,
        ]
        engine = CandidateEngine(store, reco, settings, library_index, navidrome_db, adapters, pool.penalized_artists)

        async def engine_refill(user: str, count: int) -> int:
            async def enqueue(owner: str, item) -> None:  # noqa: ANN001
                await pool.enqueue(
                    owner, item.artist, item.title, album=item.album, duration_ms=item.duration_ms,
                    cover_url=item.cover_url, source=",".join(item.sources), score=item.score, ids=item.ids,
                )  # fmt: skip
                if blurbs_ref:
                    blurbs_ref[0].remember_reason(owner, item.key, ",".join(item.sources), item.seed)

            return await engine.refill(user, count, enqueue)

        pool.engine_refill = engine_refill

    async def yandex_chart() -> list[ChartTrack]:
        return [
            ChartTrack(t.artist, t.title, t.album, t.cover_url, t.duration_ms, ext_id=t.id)
            for t in await yandex_api.chart_tracks()
        ]

    analysis = AnalysisService(store, settings, navidrome_db) if settings.analyzer_token else None
    facts = ArtistFacts(lastfm, http=http, yandex=lambda: yandex_tokens.api(yandex_tokens.resolve(None)), store=store)
    blurbs = None
    if navidrome_db is not None:
        llm = None
        if settings.blurb_llm_provider in ("anthropic", "ollama"):
            llm = LlmWriter(
                settings.blurb_llm_provider,
                http=http,
                model=settings.blurb_llm_model,
                api_key=settings.anthropic_api_key,
                url=settings.blurb_llm_url,
            )
            log.info("Подводки: живой текст через %s", settings.blurb_llm_provider)

        async def blurb_info(song: NdSong) -> dict[str, Any]:
            return await facts.facts(song.artist, song.title, song.album, song.year, 90)

        blurbs = BlurbService(
            store,
            navidrome_db,
            features=analysis.features if analysis is not None else None,
            info=blurb_info if facts.available else None,
            llm=llm,
        )
        blurbs_ref.append(blurbs)
    pool.analysis = analysis
    chart_sources = build_sources(http, lastfm, yandex_chart, settings.deezer_enabled)
    charts = ChartsService(store, settings, chart_sources, library_index, pool)
    if navidrome_db is not None:
        charts.song_by_path = library_index.song_by_path
    harvester = None
    if settings.harvest_enabled and yandex_tokens.users:
        delay = (settings.harvest_delay_s, settings.harvest_delay_s * 1.2)
        # Данные аккаунта (лайки, история) — только своим токеном, без общего; архив — под логином Яндекса.
        accounts = {
            login: YandexAccountApi(login, token, delay)
            for login in yandex_tokens.users
            if (token := yandex_tokens.account_token(login))
        }
        harvester = YandexHarvester(
            store, reco, settings, accounts, library_index, placer if library_ready else None, links=yandex_links
        )
        log.info(
            "Архив Яндекса: аккаунты %s",
            ", ".join(f"{login} → {harvester.owner(login) or 'не привязан'}" for login in accounts),
        )
    images = ImageLookup(http, lastfm, settings.deezer_enabled)
    likes = None
    if navidrome_db is not None:

        async def yandex_likes(user: str) -> list:
            ref = yandex_tokens.resolve(user, fallback=False)
            if ref is None:
                raise LikesImportError(
                    "Не задан токен Яндекса: привяжите аккаунт в «Рекомендации» → «Архив Яндекса» или YANDEX_USERS"
                )
            check = await yandex_tokens.check(ref)
            if check is not None and check.state == "invalid":
                raise LikesImportError("Токен Яндекса недействителен или истёк")
            return await yandex_tokens.api(ref).liked_tracks()

        reserve = _remap(settings.reserve_path, settings.music_dir, settings.navidrome_music_dir)
        likes = LikesImport(
            store,
            navidrome_db,
            yandex_likes,
            navidrome.star,
            path_map=lambda path: _remap(path, settings.music_dir, settings.navidrome_music_dir),
            skip_prefixes=[reserve] if reserve else [],
            can_download=lambda user: worker.registry.usable(RequestKind.TRACK, user),
            wake_worker=worker.wake,
        )
    return Services(
        settings=settings,
        store=store,
        navidrome=navidrome,
        discover=DiscoverService(discover_providers, navidrome),
        worker=worker,
        auth_cache={},
        cleanup=cleanup,
        maintenance=maintenance,
        navidrome_db=navidrome_db,
        yandex=yandex,
        youtube=youtube,
        export=export,
        wanted=wanted,
        reco=reco,
        library_index=library_index,
        harvester=harvester,
        pool=pool,
        engine=engine,
        charts=charts,
        analysis=analysis,
        yandex_links=yandex_links,
        facts=facts,
        wave=WaveService(store, navidrome_db, analysis, pool_prefix, settings.wave_modes_file, lastfm)
        if navidrome_db is not None and settings.wave_enabled
        else None,
        similar=SimilarTracks(lastfm, library_index.in_library, analysis, navidrome_db, images),
        lyrics=lyrics,
        blurbs=blurbs,
        likes=likes,
        octo=octo,
        images=images,
    )


SOURCES_CHECK_S = 3600


async def sources_upkeep(svc: Services) -> None:
    """Подписка Плюс и обновление yt-dlp (у каждого свой срок, по умолчанию сутки): при старте и раз в час."""
    while True:
        try:
            if svc.yandex is not None:
                await svc.yandex.check_subscription()
            if svc.youtube is not None:
                await svc.youtube.auto_update()
        except Exception:  # noqa: BLE001 — проверим через час
            log.exception("Проверка источников загрузки")
        await asyncio.sleep(SOURCES_CHECK_S)


def create_app(services: Services | None = None, run_worker: bool = True) -> FastAPI:
    refill_tasks: dict[str, asyncio.Task[None]] = {}

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        http: httpx.AsyncClient | None = None
        if services is None:
            http = httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": f"bodrod/{__version__}"})
            app.state.services = build_services(Settings.from_env(), http)
        else:
            app.state.services = services
        tasks = []
        if run_worker:
            tasks.append(asyncio.create_task(app.state.services.worker.run_forever()))
            if app.state.services.cleanup is not None:
                tasks.append(asyncio.create_task(app.state.services.cleanup.run_forever()))
            if app.state.services.maintenance is not None:
                tasks.append(asyncio.create_task(app.state.services.maintenance.run_forever()))
            for extra in (
                app.state.services.wanted,
                app.state.services.export,
                app.state.services.harvester,
                app.state.services.pool,
                app.state.services.charts,
                app.state.services.analysis,
                app.state.services.lyrics,
                app.state.services.blurbs,
                app.state.services.likes,
            ):
                if extra is not None:
                    tasks.append(asyncio.create_task(extra.run_forever()))
            tasks.append(asyncio.create_task(sources_upkeep(app.state.services)))
        try:
            yield
        finally:
            refill_tasks_to_cancel = tuple(refill_tasks.values())
            for task in refill_tasks_to_cancel:
                task.cancel()
            for task in refill_tasks_to_cancel:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            refill_tasks.clear()
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if http is not None:
                await http.aclose()
                app.state.services.store.close()

    app = FastAPI(title="bodrod", version=__version__, lifespan=lifespan)

    def get_services(request: Request) -> Services:
        return request.app.state.services

    async def current_user(
        request: Request,
        x_subsonic_user: Annotated[str | None, Header()] = None,
        x_subsonic_token: Annotated[str | None, Header()] = None,
        x_subsonic_salt: Annotated[str | None, Header()] = None,
    ) -> Credentials:
        if not (x_subsonic_user and x_subsonic_token and x_subsonic_salt):
            raise HTTPException(401, "Нужны заголовки X-Subsonic-User / X-Subsonic-Token / X-Subsonic-Salt")
        svc = get_services(request)
        creds = Credentials(x_subsonic_user, x_subsonic_token, x_subsonic_salt)
        key = hashlib.sha256(f"{creds.username}\0{creds.token}\0{creds.salt}".encode()).hexdigest()
        cached = svc.auth_cache.get(key)
        now = time.time()
        if cached and cached[1] > now:
            if svc.likes is not None:
                svc.likes.remember(creds)
            if svc.octo is not None:
                svc.octo.remember(creds)
            return creds
        try:
            ok = await svc.navidrome.check_user(creds)
        except Exception as e:
            log.warning("Navidrome недоступен для проверки учётки: %s", e)
            raise HTTPException(503, "Navidrome недоступен") from e
        if not ok:
            raise HTTPException(401, "Navidrome не принял учётные данные")
        if len(svc.auth_cache) > 10_000:
            svc.auth_cache.clear()
        svc.auth_cache[key] = (creds.username, now + AUTH_CACHE_TTL_S)
        if svc.likes is not None:
            svc.likes.remember(creds)
        if svc.octo is not None:
            svc.octo.remember(creds)
        return creds

    User = Annotated[Credentials, Depends(current_user)]
    Svc = Annotated[Services, Depends(get_services)]

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/v1/info", response_model=ServiceInfo, response_model_by_alias=True)
    async def info(user: User, svc: Svc) -> ServiceInfo:
        registry = svc.worker.registry
        return ServiceInfo(
            version=__version__,
            track_downloads=await registry.usable(RequestKind.TRACK, user.username),
            artist_downloads=await registry.usable(RequestKind.ARTIST, user.username),
            album_downloads=await registry.usable(RequestKind.ALBUM, user.username),
            metadata_sources=svc.discover.source_names,
            cleanup=svc.cleanup is not None,
            admin=svc.cleanup is not None and await svc.cleanup.is_admin(user.username),
            maintenance=svc.maintenance is not None,
            sources=svc.cleanup is not None,
            pool=svc.pool is not None,
            analysis=svc.analysis is not None,
            wave=svc.wave is not None,
            likes_import=svc.likes is not None,
        )

    recognition_slots = asyncio.Semaphore(2)

    @app.post("/api/v1/recognize")
    async def recognize(request: Request, user: User) -> dict[str, str]:
        if recognition_slots.locked():
            raise HTTPException(429)
        async with recognition_slots:
            return await recognition.identify(request)

    @app.get("/api/v1/discover", response_model=DiscoverResponse, response_model_by_alias=True)
    async def discover(
        user: User, svc: Svc, q: Annotated[str, Query(min_length=2, max_length=200)]
    ) -> DiscoverResponse:
        return await svc.discover.discover(q, user)

    @app.get("/api/v1/artists/top", response_model=list[TrackCandidate], response_model_by_alias=True)
    async def artist_top(
        user: User,
        svc: Svc,
        source: Annotated[str, Query()],
        id: Annotated[str, Query(alias="id")],
    ) -> list[TrackCandidate]:
        return await svc.discover.top_tracks(source, id, user)

    @app.get("/api/v1/artists/popular", response_model=ArtistPopular, response_model_by_alias=True)
    async def artist_popular(
        user: User, svc: Svc, name: Annotated[str, Query(min_length=1, max_length=200)]
    ) -> ArtistPopular:
        return await svc.discover.artist_popular(name, user)

    def require_wave(svc: Services) -> WaveService:
        if svc.wave is None:
            raise HTTPException(409, "Подбор волны не настроен: нужен NAVIDROME_DB")
        return svc.wave

    @app.post("/api/v1/wave/next", response_model=WaveNextOut, response_model_by_alias=True)
    async def wave_next(user: User, svc: Svc, body: WaveNextRequest) -> WaveNextOut:
        """Порция «Моей волны»: режим, темпоритм, реакции сессии."""
        result = await require_wave(svc).next_batch(user.username, body.model_dump())
        return WaveNextOut(
            song_ids=result["songIds"],
            matched=result["matched"],
            low_coverage=result["lowCoverage"],
            mode=result["mode"],
        )

    @app.get("/api/v1/wave/modes", response_model=list[WaveModeOut], response_model_by_alias=True)
    async def wave_modes(user: User, svc: Svc) -> list[WaveModeOut]:
        return [WaveModeOut(**m) for m in await require_wave(svc).modes_for(user.username)]

    @app.get("/api/v1/wave/report")
    async def wave_report(user: User, svc: Svc) -> dict[str, Any]:
        """Какие признаки считаются, сколько треков проанализировано, сколько попадает в каждый режим."""
        return await require_wave(svc).report(user.username)

    @app.get("/api/v1/tracks/similar", response_model=list[TrackCandidate], response_model_by_alias=True)
    async def tracks_similar(
        user: User,
        svc: Svc,
        artist: Annotated[str, Query(min_length=1, max_length=200)],
        title: Annotated[str, Query(min_length=1, max_length=300)],
        song_id: Annotated[str | None, Query(alias="songId", max_length=100)] = None,
    ) -> list[TrackCandidate]:
        """«Похожие треки» в плеере: Last.fm (с пометкой «есть в библиотеке») и похожие по звучанию."""
        return await svc.similar.similar(artist, title, song_id) if svc.similar is not None else []

    @app.get("/api/v1/images/artist")
    async def artist_image(
        user: User, svc: Svc, name: Annotated[str, Query(min_length=1, max_length=200)]
    ) -> dict[str, str | None]:
        """Фото исполнителя, если у Navidrome его нет: Deezer → Last.fm; `url: null` — нигде нет."""
        return {"url": await svc.images.artist_image(name) if svc.images is not None else None}

    @app.get("/api/v1/images/track")
    async def track_image(
        user: User,
        svc: Svc,
        artist: Annotated[str, Query(min_length=1, max_length=200)],
        title: Annotated[str, Query(min_length=1, max_length=300)],
    ) -> dict[str, str | None]:
        """Обложка трека не из библиотеки: Deezer → Last.fm; `url: null` — нигде нет."""
        return {"url": await svc.images.track_cover(artist, title) if svc.images is not None else None}

    @app.post("/api/v1/blurbs", response_model=BlurbsOut, response_model_by_alias=True)
    async def blurbs(user: User, svc: Svc, body: BlurbsIn) -> BlurbsOut:
        """Подводки к трекам волны: постоянные факты (кэш) + личная история + причина попадания в волну."""
        if svc.blurbs is None or not body.ids:
            return BlurbsOut()
        chosen = await svc.blurbs.for_user(user.username, body.ids)
        return BlurbsOut(items=[BlurbOut(id=i, text=v.text, type=v.group) for i, v in chosen.items()])

    @app.get("/api/v1/artists/facts", response_model=ArtistFactsOut, response_model_by_alias=True)
    async def artist_facts(
        user: User,
        svc: Svc,
        artist: Annotated[str, Query(min_length=1, max_length=200)],
        title: Annotated[str | None, Query(max_length=300)] = None,
        album: Annotated[str | None, Query(max_length=300)] = None,
        year: Annotated[int | None, Query(ge=1000, le=3000)] = None,
        max_chars: Annotated[int, Query(alias="maxChars", ge=40, le=300)] = 110,
    ) -> ArtistFactsOut:
        """Короткий текст на русском для главной «Моя волна»: Википедия, Яндекс, Last.fm, шаблоны. Нет — пусто."""
        if svc.facts is None:
            return ArtistFactsOut()
        return ArtistFactsOut(**await svc.facts.facts(artist, title, album, year, max_chars))

    @app.post("/api/v1/library/check", response_model=LibraryCheck, response_model_by_alias=True)
    async def library_check(user: User, svc: Svc, body: LibraryCheckRequest) -> LibraryCheck:
        """Какие треки (например, из «Любимого») удалены из библиотеки или заменены другой копией."""
        db = svc.navidrome_db
        if db is None:
            raise HTTPException(409, "Не настроено: задайте NAVIDROME_DB")
        ids = list(dict.fromkeys(body.ids))
        present = await asyncio.to_thread(db.present_ids, ids)
        gone = [i for i in ids if i not in present]
        kept_paths = svc.store.replacements(gone) if gone else {}
        by_path = await asyncio.to_thread(db.ids_by_path, list(set(kept_paths.values()))) if kept_paths else {}
        replaced = {old: by_path[path] for old, path in kept_paths.items() if path in by_path}
        return LibraryCheck(missing=[i for i in gone if i not in replaced], replaced=replaced)

    @app.get("/api/v1/library/covers")
    async def library_covers(user: User, svc: Svc) -> dict[str, Any]:
        """Аудит обложек: альбомы, треки и исполнители без картинки — по базе Navidrome."""
        db = svc.navidrome_db
        if db is None:
            raise HTTPException(409, "Не настроено: задайте NAVIDROME_DB")
        return await asyncio.to_thread(db.cover_stats)

    def require_likes(svc: Services) -> LikesImport:
        if svc.likes is None:
            raise HTTPException(409, "Перенос лайков не настроен: нужен NAVIDROME_DB")
        return svc.likes

    @app.get("/api/v1/yandex/likes")
    async def likes_status(user: User, svc: Svc) -> dict[str, Any]:
        """Перенос лайков из Яндекса: прогресс, итог последнего запуска, конфликты и ненайденные."""
        likes = require_likes(svc)
        await likes.settle(user.username)
        return likes.status(user.username)

    @app.post("/api/v1/yandex/likes/run", status_code=202)
    async def likes_run(user: User, svc: Svc) -> dict[str, Any]:
        """Запустить перенос лайков пользователя (идемпотентно: повтор докидывает новое, ничего не снимает)."""
        return await require_likes(svc).start(user)

    @app.post("/api/v1/yandex/likes/download")
    async def likes_download(user: User, svc: Svc, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Поставить ненайденные треки (все или `ids`) в загрузку; лайк поставится, когда трек появится."""
        ids = [str(i) for i in (body or {}).get("ids") or []] or None
        try:
            return await require_likes(svc).download_missing(user.username, ids)
        except LikesImportError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/api/v1/requests", response_model=list[DownloadRequestOut], response_model_by_alias=True)
    async def list_requests(
        user: User, svc: Svc, limit: Annotated[int, Query(ge=1, le=500)] = 100
    ) -> list[DownloadRequestOut]:
        return [r.to_api() for r in svc.store.list_for_user(user.username, limit)]

    @app.post("/api/v1/requests", response_model=DownloadRequestOut, response_model_by_alias=True)
    async def create_request(user: User, svc: Svc, body: CreateRequest) -> JSONResponse:
        if body.kind == RequestKind.TRACK and not (body.title and body.title.strip()):
            raise HTTPException(422, "Для трека нужно название")
        if body.kind == RequestKind.ALBUM and not (body.album and body.album.strip()):
            raise HTTPException(422, "Для альбома нужно название альбома")
        if not await svc.worker.registry.usable(body.kind, user.username):
            raise HTTPException(409, f"Нет доступных источников, которые скачивают {KIND_NAMES[body.kind]}")
        if body.kind == RequestKind.TRACK and svc.store.is_blocked(body.artist, body.title):
            raise HTTPException(409, "Трек в чёрном списке: его удалили с сервера")
        request, created = svc.store.create(
            username=user.username,
            kind=body.kind,
            artist=body.artist,
            title=body.title if body.kind == RequestKind.TRACK else None,
            album=body.album,
            duration_ms=body.duration_ms,
            cover_url=body.cover_url,
        )
        if body.chart_id and body.chart_position and svc.charts is not None:
            svc.charts.link_request(body.chart_id, body.chart_position, request.id)
        if not created:
            svc.worker.wake()  # заявка могла ожить после ошибки
        if created:
            log.info("%s: новая заявка %s %s — %s", user.username, body.kind, body.artist, body.title or "")
            svc.worker.wake()
        return JSONResponse(
            request.to_api().model_dump(by_alias=True, mode="json"), status_code=201 if created else 200
        )

    @app.post("/api/v1/requests/batch", response_model=list[DownloadRequestOut], response_model_by_alias=True)
    async def create_requests(user: User, svc: Svc, body: CreateRequestsBatch) -> list[DownloadRequestOut]:
        """Пачка заявок на треки: уже стоящие в очереди и качающиеся возвращаются как есть, упавшие — заново.
        Трек без названия или из чёрного списка пропускается (его нет в ответе)."""
        if not await svc.worker.registry.usable(RequestKind.TRACK, user.username):
            raise HTTPException(409, "Нет доступных источников, которые скачивают треки")
        result: list[DownloadRequestOut] = []
        created = 0
        for item in body.items:
            if item.kind != RequestKind.TRACK or not (item.title and item.title.strip()):
                continue
            if svc.store.is_blocked(item.artist, item.title):
                continue
            request, new = svc.store.create(
                username=user.username,
                kind=RequestKind.TRACK,
                artist=item.artist,
                title=item.title,
                album=item.album,
                duration_ms=item.duration_ms,
                cover_url=item.cover_url,
            )
            if item.chart_id and item.chart_position and svc.charts is not None:
                svc.charts.link_request(item.chart_id, item.chart_position, request.id)
            created += new
            result.append(request.to_api())
        if result:
            svc.worker.wake()
        log.info("%s: пачка заявок — %s, новых %s", user.username, len(result), created)
        return result

    @app.get("/api/v1/requests/{request_id}", response_model=DownloadRequestOut, response_model_by_alias=True)
    async def get_request(user: User, svc: Svc, request_id: str) -> DownloadRequestOut:
        request = svc.store.get(request_id)
        if request is None or request.username != user.username:
            raise HTTPException(404, "Заявка не найдена")
        return request.to_api()

    @app.delete("/api/v1/requests/{request_id}", status_code=204, response_class=Response)
    async def delete_request(user: User, svc: Svc, request_id: str) -> Response:
        """Активную заявку отменяет, завершённую — удаляет из списка."""
        request = svc.store.get(request_id)
        if request is None or request.username != user.username:
            raise HTTPException(404, "Заявка не найдена")
        if request.status.is_active:
            await svc.worker.cancel(request)
        else:
            svc.store.delete(request_id)
        return Response(status_code=204)

    # region «На удаление» и чёрный список (только администраторы Navidrome)

    async def admin_cleanup(user: User, svc: Svc) -> CleanupService:
        if svc.cleanup is None:
            raise HTTPException(409, "Раздел «На удаление» не настроен: задайте NAVIDROME_DB")
        if not await svc.cleanup.is_admin(user.username):
            raise HTTPException(403, "Доступно только администраторам")
        return svc.cleanup

    Cleanup = Annotated[CleanupService, Depends(admin_cleanup)]

    def song_out(song: NdSong, settings: Settings) -> DislikedSong:
        root = settings.navidrome_music_dir.rstrip("/") + "/"
        return DislikedSong(
            id=song.id,
            title=song.title,
            artist=song.artist,
            album=song.album,
            album_id=song.album_id,
            duration=int(song.duration_s) if song.duration_s is not None else None,
            size=song.size,
            suffix=song.suffix,
            bit_rate=song.bit_rate,
            path=song.path.removeprefix(root),
            disliked_by=song.disliked_by,
        )

    @app.get("/api/v1/cleanup/users", response_model=list[CleanupUser], response_model_by_alias=True)
    async def cleanup_users(cleanup: Cleanup) -> list[CleanupUser]:
        return [CleanupUser(username=u.username, is_admin=u.is_admin) for u in await cleanup.users()]

    @app.get("/api/v1/cleanup/disliked", response_model=list[DislikedSong], response_model_by_alias=True)
    async def cleanup_disliked(
        cleanup: Cleanup, svc: Svc, username: Annotated[str | None, Query(max_length=200)] = None
    ) -> list[DislikedSong]:
        """Без `username` — треки, которые не нравятся всем пользователям (кроме служебных)."""
        try:
            songs = await cleanup.disliked(username)
        except CleanupError as e:
            raise HTTPException(404, str(e)) from e
        return [song_out(s, svc.settings) for s in songs]

    @app.post("/api/v1/cleanup/delete", response_model=list[DeleteSongResult], response_model_by_alias=True)
    async def cleanup_delete(cleanup: Cleanup, user: User, body: DeleteSongsRequest) -> list[DeleteSongResult]:
        results = await cleanup.delete(list(dict.fromkeys(body.ids)), user.username)
        return [DeleteSongResult(id=r.id, ok=r.ok, message=r.message) for r in results]

    @app.get("/api/v1/blocklist", response_model=BlocklistPage, response_model_by_alias=True)
    async def blocklist(
        cleanup: Cleanup,
        svc: Svc,
        q: Annotated[str | None, Query(max_length=200)] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> BlocklistPage:
        total, items = svc.store.list_blocked(q, limit, offset)
        return BlocklistPage(total=total, items=[BlockEntryOut(**e.__dict__) for e in items])

    @app.delete("/api/v1/blocklist/{entry_id}", status_code=204, response_class=Response)
    async def unblock(cleanup: Cleanup, user: User, svc: Svc, entry_id: int) -> Response:
        entry = svc.store.unblock(entry_id)
        if entry is None:
            raise HTTPException(404, "Запись не найдена")
        log.info("%s убрал из чёрного списка: %s — %s", user.username, entry.artist, entry.title)
        return Response(status_code=204)

    # endregion

    # region Обслуживание библиотеки (только администраторы Navidrome)

    async def admin_maintenance(user: User, svc: Svc) -> MaintenanceService:
        if svc.maintenance is None or svc.cleanup is None:
            raise HTTPException(409, "Обслуживание библиотеки не настроено: задайте NAVIDROME_DB")
        if not await svc.cleanup.is_admin(user.username):
            raise HTTPException(403, "Доступно только администраторам")
        return svc.maintenance

    Maintenance = Annotated[MaintenanceService, Depends(admin_maintenance)]

    def run_out(run: MaintenanceRun) -> MaintenanceRunOut:
        return MaintenanceRunOut(**run.__dict__)

    def action_out(action: MaintenanceAction) -> MaintenanceActionOut:
        return MaintenanceActionOut(**action.__dict__)

    @app.get("/api/v1/maintenance", response_model=MaintenanceStatus, response_model_by_alias=True)
    async def maintenance_status(maintenance: Maintenance, svc: Svc) -> MaintenanceStatus:
        runs = svc.store.list_runs(1)
        return MaintenanceStatus(
            enabled=True,
            running=maintenance.running,
            dry_run=svc.settings.maintenance_dry_run,
            schedule=maintenance.schedule,
            next_run_at=int(maintenance.next_run_at() * 1000),
            quarantine_days=svc.settings.quarantine_days,
            last_run=run_out(runs[0]) if runs else None,
        )

    @app.put("/api/v1/maintenance/schedule", response_model=MaintenanceStatus, response_model_by_alias=True)
    async def maintenance_schedule(
        body: MaintenanceScheduleUpdate, maintenance: Maintenance, svc: Svc, user: User
    ) -> MaintenanceStatus:
        maintenance.set_schedule(body.schedule)
        log.info("%s изменил время обслуживания библиотеки: %s", user.username, body.schedule)
        return await maintenance_status(maintenance, svc)

    @app.get("/api/v1/maintenance/runs", response_model=list[MaintenanceRunOut], response_model_by_alias=True)
    async def maintenance_runs(
        maintenance: Maintenance, svc: Svc, limit: Annotated[int, Query(ge=1, le=100)] = 20
    ) -> list[MaintenanceRunOut]:
        return [run_out(r) for r in svc.store.list_runs(limit)]

    @app.get("/api/v1/maintenance/actions", response_model=MaintenanceActionsPage, response_model_by_alias=True)
    async def maintenance_actions(
        maintenance: Maintenance,
        svc: Svc,
        run_id: Annotated[int | None, Query(alias="runId")] = None,
        kind: Annotated[str | None, Query(max_length=20)] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> MaintenanceActionsPage:
        total, items = svc.store.list_actions(run_id, kind, limit, offset)
        return MaintenanceActionsPage(total=total, items=[action_out(a) for a in items])

    @app.get("/api/v1/maintenance/summary", response_model=MaintenanceSummary, response_model_by_alias=True)
    async def maintenance_summary(maintenance: Maintenance, svc: Svc) -> MaintenanceSummary:
        return maintenance.summary()

    @app.post("/api/v1/maintenance/run", status_code=202, response_class=Response)
    async def maintenance_run(maintenance: Maintenance, user: User) -> Response:
        if not maintenance.start("manual"):
            raise HTTPException(409, "Обслуживание уже идёт")
        log.info("%s запустил обслуживание библиотеки", user.username)
        return Response(status_code=202)

    @app.post("/api/v1/maintenance/encoding/{fix_id}/revert", status_code=204, response_class=Response)
    async def maintenance_encoding_revert(maintenance: Maintenance, user: User, fix_id: int) -> Response:
        try:
            await maintenance.revert_encoding(fix_id)
        except MaintenanceError as e:
            raise HTTPException(409, str(e)) from e
        log.info("%s отменил исправление кодировки (%s)", user.username, fix_id)
        return Response(status_code=204)

    @app.post("/api/v1/maintenance/quarantine/{entry_id}/restore", status_code=204, response_class=Response)
    async def maintenance_restore(maintenance: Maintenance, user: User, entry_id: int) -> Response:
        try:
            await maintenance.restore(entry_id)
        except MaintenanceError as e:
            raise HTTPException(409, str(e)) from e
        log.info("%s вернул файл из карантина (%s)", user.username, entry_id)
        return Response(status_code=204)

    # endregion

    # region Источники загрузки и выгрузка из Яндекса (только администраторы Navidrome)

    async def admin_user(user: User, svc: Svc) -> Credentials:
        if svc.cleanup is None:
            raise HTTPException(409, "Не настроено: задайте NAVIDROME_DB (нужно для проверки администратора)")
        if not await svc.cleanup.is_admin(user.username):
            raise HTTPException(403, "Доступно только администраторам")
        return user

    Admin = Annotated[Credentials, Depends(admin_user)]

    # region Тексты песен (сбор — только администраторы)

    def lyrics_service(svc: Svc) -> LyricsService:
        if svc.lyrics is None:
            raise HTTPException(409, "Сбор текстов не настроен: нужен NAVIDROME_DB и LYRICS_ENABLED")
        return svc.lyrics

    @app.get("/api/v1/lyrics/collect")
    async def lyrics_status(user: Admin, svc: Svc) -> dict[str, Any]:
        return lyrics_service(svc).status()

    @app.post("/api/v1/lyrics/collect", status_code=202)
    async def lyrics_collect(user: Admin, svc: Svc) -> dict[str, Any]:
        service = lyrics_service(svc)
        if not service.start_full():
            raise HTTPException(409, "Сбор текстов уже идёт")
        log.info("%s запустил сбор текстов по всей библиотеке", user.username)
        return service.status()

    @app.get("/api/v1/sources", response_model=SourcesOut, response_model_by_alias=True)
    async def sources(admin: Admin, svc: Svc) -> SourcesOut:
        return await svc.worker.registry.describe(admin.username)

    @app.put("/api/v1/sources", response_model=SourcesOut, response_model_by_alias=True)
    async def update_sources(admin: Admin, svc: Svc, body: SourcesUpdate) -> SourcesOut:
        try:
            svc.worker.registry.update(body.order, body.enabled, body.yandex_metadata)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        log.info("%s изменил источники загрузки", admin.username)
        svc.worker.wake()
        return await svc.worker.registry.describe(admin.username)

    @app.post("/api/v1/sources/yandex/check", response_model=SourcesOut, response_model_by_alias=True)
    async def check_yandex(admin: Admin, svc: Svc) -> SourcesOut:
        if svc.yandex is not None:
            await svc.yandex.check_subscription(force=True, user=admin.username)
        return await svc.worker.registry.describe(admin.username)

    @app.post("/api/v1/sources/youtube/update", response_model=SourcesOut, response_model_by_alias=True)
    async def update_ytdlp(admin: Admin, svc: Svc) -> SourcesOut:
        if svc.youtube is None:
            raise HTTPException(409, "YouTube Music не настроен")
        try:
            await svc.youtube.update_ytdlp()
        except Exception as e:  # noqa: BLE001 — показать причину в приложении
            raise HTTPException(502, f"yt-dlp не обновлён: {e}") from e
        return await svc.worker.registry.describe(admin.username)

    def require_export(svc: Services) -> YandexExport:
        if svc.export is None:
            raise HTTPException(409, "Выгрузка не настроена: задайте LIBRARY_DIR")
        return svc.export

    def artists_out(svc: Services) -> list[ExportArtistOut]:
        return [
            ExportArtistOut(id=a["artist_id"], name=a["name"], liked=a["liked"], selected=bool(a["selected"]))
            for a in svc.store.export_artists()
        ]

    @app.get("/api/v1/yandex/export", response_model=ExportStatus, response_model_by_alias=True)
    async def export_status(admin: Admin, svc: Svc) -> ExportStatus:
        return require_export(svc).status()

    @app.post("/api/v1/yandex/export/start", response_model=ExportStatus, response_model_by_alias=True)
    async def export_start(admin: Admin, svc: Svc, body: ExportStart) -> ExportStatus:
        export = require_export(svc)
        await export.start(body.likes, body.playlists, body.artists, owner=admin.username)
        log.info("%s запустил выгрузку из Яндекса", admin.username)
        return export.status()

    @app.post("/api/v1/yandex/export/pause", response_model=ExportStatus, response_model_by_alias=True)
    async def export_pause(admin: Admin, svc: Svc) -> ExportStatus:
        export = require_export(svc)
        export.pause()
        return export.status()

    @app.get("/api/v1/yandex/export/artists", response_model=list[ExportArtistOut], response_model_by_alias=True)
    async def export_artists(admin: Admin, svc: Svc) -> list[ExportArtistOut]:
        require_export(svc)
        return artists_out(svc)

    @app.post(
        "/api/v1/yandex/export/artists/refresh", response_model=list[ExportArtistOut], response_model_by_alias=True
    )
    async def export_artists_refresh(admin: Admin, svc: Svc) -> list[ExportArtistOut]:
        export = require_export(svc)
        try:
            await export.refresh_artists(admin.username)
        except Exception as e:  # noqa: BLE001 — токен, сеть
            raise HTTPException(502, f"Яндекс не отдал «Мне нравится»: {e}") from e
        return artists_out(svc)

    @app.get("/api/v1/yandex/export/playlists", response_model=list[ExportPlaylistOut], response_model_by_alias=True)
    async def export_playlists(admin: Admin, svc: Svc) -> list[ExportPlaylistOut]:
        """Плейлисты выгрузки — приложение создаёт их в аккаунте пользователя (а не файлами у первого админа)."""
        export = require_export(svc)
        index = svc.library_index

        async def song_by_path(path: str) -> str | None:
            return await index.song_by_path(path) if index is not None else None

        return [ExportPlaylistOut(**p) for p in await export.playlists(song_by_path)]

    @app.get("/api/v1/playlists/audit", response_model=PlaylistAudit, response_model_by_alias=True)
    async def playlists_audit(admin: Admin, svc: Svc) -> PlaylistAudit:
        if svc.navidrome_db is None:
            raise HTTPException(409, "Не настроено: задайте NAVIDROME_DB")
        return await asyncio.to_thread(build_audit, svc.navidrome_db)

    @app.put("/api/v1/yandex/export/artists", response_model=list[ExportArtistOut], response_model_by_alias=True)
    async def export_select(admin: Admin, svc: Svc, body: ExportArtistsUpdate) -> list[ExportArtistOut]:
        require_export(svc).select_artists(body.selected)
        return artists_out(svc)

    # endregion

    # region Discovery-пул и обратная связь

    def require_pool(svc: Services) -> PoolService:
        if svc.pool is None:
            raise HTTPException(409, "Пул не настроен")
        return svc.pool

    @app.post("/api/v1/feedback", response_model=FeedbackResult, response_model_by_alias=True)
    async def feedback(user: User, svc: Svc, body: FeedbackBatch) -> FeedbackResult:
        pool = require_pool(svc)
        events = [e.model_dump() for e in body.events]
        changed = await pool.feedback(user.username, events)
        return FeedbackResult(accepted=len(events), changed=changed)

    @app.get("/api/v1/pool", response_model=PoolOut, response_model_by_alias=True)
    async def pool_items(user: User, svc: Svc) -> PoolOut:
        pool = require_pool(svc)
        sound_min = svc.settings.sound_min_match
        items = [
            PoolItemOut(
                song_id=r["song_id"],
                artist=r["artist"],
                title=r["title"],
                album=r["album"],
                duration_ms=r["duration_ms"],
                cover_url=r["cover_url"],
                status=r["status"],
                source=r["source"],
                added_at=r["added_at"],
                full_plays=r["full_plays"],
                early_skips=r["early_skips"],
                shown=r["shown"],
                sound_match=r["sound_match"],
                in_wave=r["sound_match"] is None or r["sound_match"] >= sound_min,
            )
            for r in pool.items(user.username)
        ]
        return PoolOut(items=items, counts=pool.counts(user.username), size=svc.settings.pool_size)

    @app.post("/api/v1/pool/status", response_model=dict[str, str])
    async def pool_status(user: User, svc: Svc, body: PoolStatusRequest) -> dict[str, str]:
        return require_pool(svc).status_of(user.username, list(dict.fromkeys(body.ids)))

    @app.get("/api/v1/pool/hidden", response_model=PoolHidden, response_model_by_alias=True)
    async def pool_hidden(user: User, svc: Svc) -> PoolHidden:
        hidden = await require_pool(svc).hidden()
        return PoolHidden(song_ids=hidden["songIds"], album_ids=hidden["albumIds"], artist_ids=hidden["artistIds"])

    @app.post("/api/v1/pool/refill", status_code=202, response_class=Response)
    async def pool_refill(user: User, svc: Svc) -> Response:
        pool = require_pool(svc)

        current = refill_tasks.get(user.username)
        if current is None or current.done():

            async def run_refill() -> None:
                try:
                    log.info("Пул (%s): ручное пополнение начато", user.username)
                    added = await pool.refill(user.username, force=True)
                    log.info("Пул (%s): ручное пополнение завершено, добавлено %s", user.username, added)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — секреты из исключений не пишем в лог
                    log.error("Пул (%s): ручное пополнение завершилось ошибкой", user.username)
                finally:
                    if refill_tasks.get(user.username) is asyncio.current_task():
                        refill_tasks.pop(user.username, None)

            # Keep a strong reference and coalesce repeated button taps into one run.
            refill_tasks[user.username] = asyncio.create_task(run_refill())
        else:
            log.info("Пул (%s): повторный запрос объединён с текущим пополнением", user.username)
        return Response(status_code=202)

    # endregion

    # region Анализ звучания

    def analyzer(svc: Services, token: str | None) -> AnalysisService:
        if svc.analysis is None:
            raise HTTPException(409, "Анализ звучания не настроен: задайте ANALYZER_TOKEN")
        if not token or not hmac.compare_digest(token, svc.analysis.token or ""):
            raise HTTPException(401, "Неверный X-Analyzer-Token")
        return svc.analysis

    @app.get("/api/v1/analysis/next", response_model=AnalysisJobs, response_model_by_alias=True)
    async def analysis_next(
        svc: Svc,
        x_analyzer_token: Annotated[str | None, Header()] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 20,
    ) -> AnalysisJobs:
        return AnalysisJobs(jobs=await analyzer(svc, x_analyzer_token).next_jobs(limit))

    @app.post("/api/v1/analysis/result", status_code=204, response_class=Response)
    async def analysis_result(
        svc: Svc, body: AnalysisResult, x_analyzer_token: Annotated[str | None, Header()] = None
    ) -> Response:
        error = body.error or ("Ошибка анализа" if body.status == "failed" else None)
        analyzer(svc, x_analyzer_token).save(body.path, body.features, body.embedding, error)
        return Response(status_code=204)

    @app.get("/api/v1/analysis", response_model=AnalysisStatus, response_model_by_alias=True)
    async def analysis_status(user: User, svc: Svc) -> AnalysisStatus:
        if svc.analysis is None:
            return AnalysisStatus(enabled=False)
        return AnalysisStatus(**svc.analysis.status())

    @app.post("/api/v1/analysis/features", response_model=dict[str, dict[str, Any]])
    async def analysis_features(user: User, svc: Svc, body: PoolStatusRequest) -> dict[str, dict[str, Any]]:
        if svc.analysis is None:
            return {}
        return await svc.analysis.features(list(dict.fromkeys(body.ids)))

    @app.get("/api/v1/analysis/similar", response_model=SimilarSongs, response_model_by_alias=True)
    async def analysis_similar(
        user: User,
        svc: Svc,
        song_id: Annotated[str, Query(alias="songId")],
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
    ) -> SimilarSongs:
        if svc.analysis is None:
            raise HTTPException(409, "Анализ звучания не настроен")
        hidden = set((await svc.pool.hidden())["songIds"]) if svc.pool else set()
        return SimilarSongs(ids=await svc.analysis.similar(song_id, limit, hidden))

    # endregion

    # region Чарты

    @app.get("/api/v1/charts", response_model=list[ChartOut], response_model_by_alias=True)
    async def charts_list(user: User, svc: Svc) -> list[ChartOut]:
        if svc.charts is None:
            return []
        return [ChartOut(**c) for c in svc.charts.list()]

    @app.get("/api/v1/charts/{chart_id}", response_model=list[ChartEntryOut], response_model_by_alias=True)
    async def chart_entries(user: User, svc: Svc, chart_id: str) -> list[ChartEntryOut]:
        entries = await svc.charts.entries(chart_id, user.username) if svc.charts else None
        if entries is None:
            raise HTTPException(404, "Чарт не найден или сейчас недоступен")
        return [ChartEntryOut(**e) for e in entries]

    @app.post("/api/v1/charts/refresh", status_code=202, response_class=Response)
    async def charts_refresh(admin: Admin, svc: Svc) -> Response:
        if svc.charts is not None:

            async def refresh() -> None:
                await svc.charts.update(force=True)
                await svc.charts.relink(force=True)

            asyncio.create_task(refresh())  # noqa: RUF006 — фоновое обновление
        return Response(status_code=202)

    # endregion

    # region Движок кандидатов

    def engine_out(svc: Services, viewer: str) -> EngineOut:
        if svc.engine is None:
            return EngineOut(enabled=False)
        info = svc.engine.describe(viewer)
        users = svc.pool.users() if svc.pool else []
        runs = {u: (EngineRun(**r) if r else None) for u, r in svc.engine.last_runs(users).items()}
        return EngineOut(
            enabled=True,
            sources=[EngineSourceOut(**x) for x in info["sources"]],
            new_artist_share=info["newArtistShare"],
            runs=runs,
        )

    @app.get("/api/v1/reco/engine", response_model=EngineOut, response_model_by_alias=True)
    async def engine_status(admin: Admin, svc: Svc) -> EngineOut:
        return engine_out(svc, admin.username)

    @app.put("/api/v1/reco/engine", response_model=EngineOut, response_model_by_alias=True)
    async def engine_update(admin: Admin, svc: Svc, body: EngineUpdate) -> EngineOut:
        if svc.engine is None:
            raise HTTPException(409, "Движок кандидатов выключен (ENGINE_ENABLED)")
        try:
            svc.engine.update_config(body.enabled, body.weights, body.new_artist_share)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        log.info("%s изменил источники рекомендаций", admin.username)
        return engine_out(svc, admin.username)

    @app.get("/api/v1/reco/engine/candidates", response_model=list[EngineCandidate], response_model_by_alias=True)
    async def engine_candidates(
        admin: Admin,
        svc: Svc,
        source: Annotated[str, Query(min_length=1)],
        state: str | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[EngineCandidate]:
        """Кандидаты источника: статус, загрузчик, время и число попыток (для разбора «в очереди» и «не найдено»)."""
        if svc.engine is None:
            raise HTTPException(409, "Движок кандидатов выключен (ENGINE_ENABLED)")
        return [EngineCandidate(**c) for c in svc.engine.candidates(source, state, limit)]

    @app.get("/api/v1/reco/engine/preview", response_model=list[EnginePreviewItem], response_model_by_alias=True)
    async def engine_preview(
        user: User, svc: Svc, limit: Annotated[int, Query(ge=1, le=200)] = 30
    ) -> list[EnginePreviewItem]:
        """Что движок поставил бы в пул сейчас (без загрузки)."""
        if svc.engine is None:
            raise HTTPException(409, "Движок кандидатов выключен (ENGINE_ENABLED)")
        items = await svc.engine.recommend(user.username, limit)
        return [
            EnginePreviewItem(
                artist=i.artist, title=i.title, album=i.album, score=i.score, sources=i.sources,
                new_artist=i.new_artist,
            )
            for i in items
        ]  # fmt: skip

    # endregion

    # region Архив Яндекса для рекомендаций (только администраторы)

    @app.get("/api/v1/reco/harvest", response_model=HarvestStatus, response_model_by_alias=True)
    async def harvest_status(admin: Admin, svc: Svc) -> HarvestStatus:
        if svc.harvester is None:
            return HarvestStatus(enabled=False, accounts=[])
        return HarvestStatus(enabled=True, accounts=[HarvestAccount(**a) for a in svc.harvester.status()])

    @app.put("/api/v1/reco/harvest/links", response_model=HarvestStatus, response_model_by_alias=True)
    async def harvest_links(admin: Admin, svc: Svc, body: YandexLinksUpdate) -> HarvestStatus:
        """Привязать аккаунты Яндекса к пользователям приложения: {пользователь Navidrome: логин Яндекса | null}."""
        if svc.yandex_links is None:
            raise HTTPException(409, "Аккаунты Яндекса не настроены")
        known = set(svc.yandex_links.accounts)
        for user, login in body.links.items():
            if login and login not in known:
                raise HTTPException(422, f"Нет токена аккаунта Яндекса {login} (/secrets/yandex_accounts/{login})")
            svc.yandex_links.set(user, login)
        log.info("%s изменил привязку аккаунтов Яндекса: %s", admin.username, body.links)
        if svc.harvester is None:
            return HarvestStatus(enabled=False, accounts=[])
        svc.harvester.relink()
        svc.harvester.wake()
        return HarvestStatus(enabled=True, accounts=[HarvestAccount(**a) for a in svc.harvester.status()])

    @app.post("/api/v1/reco/harvest/run", response_model=HarvestStatus, response_model_by_alias=True)
    async def harvest_run(admin: Admin, svc: Svc) -> HarvestStatus:
        if svc.harvester is None:
            raise HTTPException(409, "Архив Яндекса не настроен: задайте YANDEX_ACCOUNTS")
        svc.harvester.wake()
        return HarvestStatus(enabled=True, accounts=[HarvestAccount(**a) for a in svc.harvester.status()])

    # endregion

    return app


def main() -> None:
    import sys

    import uvicorn

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    log.info(
        "bodrod %s, кодировка файловой системы: %s, UTF-8 mode: %s",
        __version__,
        sys.getfilesystemencoding(),
        sys.flags.utf8_mode,
    )
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8790")), log_level="info")  # noqa: S104


if __name__ == "__main__":
    main()
