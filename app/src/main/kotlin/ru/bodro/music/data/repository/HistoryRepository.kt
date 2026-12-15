package ru.bodro.music.data.repository

import java.time.Instant
import javax.inject.Inject
import javax.inject.Singleton
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.flatMapLatest
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.flow.map
import ru.bodro.music.core.domain.scrobble.PlayContext
import ru.bodro.music.core.domain.scrobble.PlayOutcome
import ru.bodro.music.core.domain.scrobble.PlaySession
import ru.bodro.music.core.domain.wave.PlayHistoryItem
import ru.bodro.music.core.domain.wave.StyleArtists
import ru.bodro.music.core.model.Song
import ru.bodro.music.data.account.ConnectionManager
import ru.bodro.music.data.account.SessionState
import ru.bodro.music.data.local.BodroDatabase
import ru.bodro.music.data.local.PlayHistoryEntity
import ru.bodro.music.di.Clock

/** Локальная история прослушиваний (для «Недавно прослушанного», топа исполнителя и волны). */
@Singleton
class HistoryRepository @Inject constructor(
    database: BodroDatabase,
    private val connection: ConnectionManager,
    private val clock: Clock,
) {
    private val dao = database.historyDao()

    suspend fun record(accountId: Long, song: Song, session: PlaySession, context: PlayContext = PlayContext.Other) {
        // Совсем короткие «касания» (< 3 с) без скипа не пишем.
        if (session.listenedMs < MIN_LISTEN_MS && !session.skippedEarly) return
        dao.insert(
            PlayHistoryEntity(
                accountId = accountId,
                songId = song.id,
                artistId = song.artistId,
                albumId = song.albumId,
                genre = song.genre,
                playedAt = session.startedAtMs,
                listenedMs = session.listenedMs,
                skippedEarly = session.skippedEarly,
                songJson = AppJson.encodeSong(song),
                durationMs = session.durationMs,
                outcome = session.outcome.name,
                context = context.name,
            ),
        )
        dao.deleteOlderThan(accountId, clock.now() - RETENTION_MS)
    }

    suspend fun items(sinceMs: Long): List<PlayHistoryItem> {
        val accountId = connection.activeAccountId ?: return emptyList()
        return dao.since(accountId, sinceMs).map {
            PlayHistoryItem(
                songId = it.songId,
                artistId = it.artistId,
                genre = it.genre,
                playedAtMs = it.playedAt,
                skippedEarly = it.skippedEarly,
                outcome = PlayOutcome.entries.firstOrNull { o -> o.name == it.outcome }
                    ?: if (it.skippedEarly) PlayOutcome.EarlySkip else PlayOutcome.Full,
                context = PlayContext.entries.firstOrNull { c -> c.name == it.context } ?: PlayContext.Wave,
            )
        }
    }

    suspend fun songsSince(sinceMs: Long): List<Song> {
        val accountId = connection.activeAccountId ?: return emptyList()
        return dao.since(accountId, sinceMs).filter { !it.skippedEarly }.mapNotNull { AppJson.decodeSong(it.songJson) }
    }

    /** Прослушивания артистов с весом для карточек «В стиле»: полное — 1, частичное — ½, ранний пропуск — 0. */
    suspend fun artistPlays(sinceMs: Long): List<StyleArtists.Play> {
        val accountId = connection.activeAccountId ?: return emptyList()
        return dao.since(accountId, sinceMs).mapNotNull { row ->
            val artist = AppJson.decodeSong(row.songJson)?.artist?.takeIf { it.isNotBlank() } ?: return@mapNotNull null
            val weight = when {
                row.skippedEarly || row.outcome == PlayOutcome.EarlySkip.name -> 0.0
                row.outcome == PlayOutcome.Partial.name -> PARTIAL_WEIGHT
                else -> 1.0
            }
            StyleArtists.Play(artist, weight)
        }
    }

    /** Последний прослушанный трек (без ранних пропусков). */
    suspend fun lastSong(): Song? {
        val accountId = connection.activeAccountId ?: return null
        return dao.since(accountId, clock.now() - StyleArtists.WINDOW_MS * 2)
            .firstOrNull { !it.skippedEarly }
            ?.let { AppJson.decodeSong(it.songJson) }
    }

    /** Недавно прослушанные треки (без повторов). */
    @OptIn(ExperimentalCoroutinesApi::class)
    fun observeRecentSongs(limit: Int = 30): Flow<List<Song>> = connection.session.flatMapLatest { session ->
        val id = (session as? SessionState.Active)?.account?.id ?: return@flatMapLatest flowOf(emptyList())
        dao.observeRecent(id, limit * 3).map { rows ->
            rows.distinctBy { it.songId }.take(limit).mapNotNull {
                AppJson.decodeSong(it.songJson)?.copy(played = Instant.ofEpochMilli(it.playedAt).toString())
            }
        }
    }

    suspend fun topSongsOfArtist(artistId: String, limit: Int): List<Song> {
        val accountId = connection.activeAccountId ?: return emptyList()
        return dao.topSongsOfArtist(accountId, artistId, limit).mapNotNull { AppJson.decodeSong(it.songJson) }
    }

    private companion object {
        const val MIN_LISTEN_MS = 3_000L
        const val PARTIAL_WEIGHT = 0.5
        const val RETENTION_MS = 365L * 24 * 60 * 60 * 1000
    }
}
