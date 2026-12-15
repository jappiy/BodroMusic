package ru.bodro.music.ui.screens.charts

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.ViewModel
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewModelScope
import dagger.hilt.android.lifecycle.HiltViewModel
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import javax.inject.Inject
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import ru.bodro.music.R
import ru.bodro.music.core.downloads.Chart
import ru.bodro.music.core.model.QueueSource
import ru.bodro.music.core.model.Song
import ru.bodro.music.data.reco.ChartsRepository
import ru.bodro.music.data.repository.HistoryRepository
import ru.bodro.music.data.repository.HomeData
import ru.bodro.music.data.repository.LibraryRepository
import ru.bodro.music.data.repository.orderedChartSongs
import ru.bodro.music.ui.app.LocalAppActions
import ru.bodro.music.ui.app.LocalNavigator
import ru.bodro.music.ui.components.BodroTopBar
import ru.bodro.music.ui.components.EmptyState
import ru.bodro.music.ui.components.ErrorState
import ru.bodro.music.ui.components.LoadState
import ru.bodro.music.ui.components.LoadingState
import ru.bodro.music.ui.components.PlaylistCard
import ru.bodro.music.ui.components.SongCard
import ru.bodro.music.ui.components.carousel
import ru.bodro.music.ui.util.toUiError

/** Вкладка «Чарты»: чарты bodrod и подборки библиотеки, которые раньше были на главной под волной. */
@HiltViewModel
class ChartsTabViewModel @Inject constructor(
    private val library: LibraryRepository,
    private val charts: ChartsRepository,
    history: HistoryRepository,
) : ViewModel() {
    val localHistory = history.observeRecentSongs(200)
    private val _charts = MutableStateFlow<List<Chart>>(emptyList())
    val chartList: StateFlow<List<Chart>> = _charts.asStateFlow()

    private val _state = MutableStateFlow<LoadState<HomeData>>(LoadState.Loading)
    val state: StateFlow<LoadState<HomeData>> = _state.asStateFlow()

    private val _refreshing = MutableStateFlow(false)
    val refreshing: StateFlow<Boolean> = _refreshing.asStateFlow()

    init {
        load()
    }

    fun load() {
        viewModelScope.launch { _charts.value = charts.home() }
        viewModelScope.launch {
            if (_state.value !is LoadState.Content) _state.value = LoadState.Loading
            _state.value = runCatching { library.home() }
                .fold({ LoadState.Content(it) }, { LoadState.Error(it.toUiError()) })
        }
    }

    fun refresh() {
        viewModelScope.launch {
            _refreshing.value = true
            launch { _charts.value = charts.home() }
            library.invalidate()
            runCatching { library.home() }
                .onSuccess { _state.value = LoadState.Content(it) }
                .onFailure { if (_state.value !is LoadState.Content) _state.value = LoadState.Error(it.toUiError()) }
            _refreshing.value = false
        }
    }
}

@Composable
fun ChartsTabScreen(
    onShowSongs: (Boolean) -> Unit,
    onShowLiked: () -> Unit,
    onShowPlaylists: () -> Unit,
    onOpenChart: (Chart) -> Unit,
    viewModel: ChartsTabViewModel = hiltViewModel(),
) {
    val charts by viewModel.chartList.collectAsStateWithLifecycle()
    val state by viewModel.state.collectAsStateWithLifecycle()
    val refreshing by viewModel.refreshing.collectAsStateWithLifecycle()
    val actions = LocalAppActions.current
    val recent = recentSongs(viewModel, state)
    val navigator = LocalNavigator.current

    PullToRefreshBox(
        isRefreshing = refreshing,
        onRefresh = viewModel::refresh,
        modifier = Modifier.fillMaxSize().statusBarsPadding().testTag("charts-tab"),
    ) {
        LazyColumn(Modifier.fillMaxSize().testTag("charts-list"), contentPadding = PaddingValues(bottom = 24.dp)) {
            item(key = "title") {
                Text(
                    stringResource(R.string.tab_charts),
                    style = MaterialTheme.typography.headlineLarge,
                    modifier = Modifier.padding(start = 16.dp, top = 16.dp, bottom = 4.dp),
                )
            }
            carousel("charts", { stringResource(R.string.home_charts) }, charts, null, { it.id }) { chart ->
                ChartCard(chart, onClick = { onOpenChart(chart) })
            }
            when (val s = state) {
                LoadState.Loading -> item(key = "loading") { Box(Modifier.height(240.dp)) { LoadingState() } }
                is LoadState.Error -> item(key = "error") {
                    Box(Modifier.height(420.dp)) { ErrorState(s.error, onRetry = viewModel::load) }
                }
                is LoadState.Content -> {
                    val data: HomeData = s.data
                    if (data.isEmpty && recent.isEmpty()) {
                        item(key = "empty") {
                            Box(Modifier.height(320.dp)) {
                                EmptyState(stringResource(R.string.home_empty_title), stringResource(R.string.home_empty_message))
                            }
                        }
                    }
                    carousel(
                        key = "starred",
                        title = { stringResource(R.string.home_starred_tracks) },
                        items = data.starredSongs,
                        onShowAll = onShowLiked,
                        itemKey = { it.id },
                    ) { song ->
                        SongCard(
                            song,
                            onClick = { actions.play(data.starredSongs, data.starredSongs.indexOf(song), QueueSource.LikedSource) },
                            onLongClick = { actions.showSongMenu(song) },
                        )
                    }
                    listOf(true, false).forEach { newest ->
                        val songs = if (newest) data.newestSongs else recent
                        carousel(
                            if (newest) "newest" else "recent",
                            { stringResource(chartTitle(newest)) },
                            songs.take(20),
                            { onShowSongs(newest) },
                            { it.id },
                        ) { song ->
                            ChartSongCard(song, songs, newest)
                        }
                    }
                    carousel("playlists", {
                        stringResource(R.string.home_playlists)
                    }, data.playlists, onShowPlaylists, { it.id }) { playlist ->
                        PlaylistCard(playlist, onClick = { navigator.openPlaylist(playlist.id) })
                    }
                }
            }
        }
    }
}

@Composable
private fun recentSongs(viewModel: ChartsTabViewModel, state: LoadState<HomeData>): List<Song> {
    val local by viewModel.localHistory.collectAsStateWithLifecycle(emptyList())
    val server = (state as? LoadState.Content)?.data?.recentSongs.orEmpty()
    return remember(local, server) { orderedChartSongs(local + server, newest = false) }
}

private fun chartTitle(newest: Boolean) = if (newest) R.string.home_newest_songs else R.string.home_recent_songs

@Composable
fun ChartSongsScreen(newest: Boolean, onBack: () -> Unit, viewModel: ChartsTabViewModel) {
    val state by viewModel.state.collectAsStateWithLifecycle()
    val recent = recentSongs(viewModel, state)
    Column(Modifier.fillMaxSize().testTag("chart-songs")) {
        BodroTopBar(stringResource(chartTitle(newest)), onBack)
        when (val result = state) {
            LoadState.Loading -> LoadingState()
            is LoadState.Error -> ErrorState(result.error, onRetry = viewModel::load)
            is LoadState.Content -> {
                val songs = if (newest) result.data.newestSongs else recent
                LazyVerticalGrid(
                    columns = GridCells.Adaptive(140.dp),
                    contentPadding = PaddingValues(16.dp),
                    horizontalArrangement = Arrangement.spacedBy(12.dp),
                    verticalArrangement = Arrangement.spacedBy(20.dp),
                ) {
                    items(songs, key = { it.id }) { song ->
                        ChartSongCard(song, songs, newest, Modifier.fillMaxWidth())
                    }
                }
            }
        }
    }
}

private val dateFormat = DateTimeFormatter.ofPattern("dd.MM.yyyy")

@Composable
private fun ChartSongCard(song: Song, songs: List<Song>, newest: Boolean, modifier: Modifier = Modifier) {
    val actions = LocalAppActions.current
    val title = stringResource(chartTitle(newest))
    val date = remember(song.created, newest) {
        if (newest) {
            song.created?.let { runCatching { Instant.parse(it).atZone(ZoneId.systemDefault()).format(dateFormat) }.getOrNull() }
        } else {
            null
        }
    }
    SongCard(
        song,
        onClick = { actions.play(songs, songs.indexOf(song), QueueSource.CustomSource(title)) },
        onLongClick = { actions.showSongMenu(song) },
        modifier = modifier,
        caption = date?.let { stringResource(R.string.song_added_date, it) },
    )
}
