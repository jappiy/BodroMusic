package ru.bodro.music.ui.screens.search

import android.Manifest
import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.SystemClock
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Mic
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LifecycleEventEffect
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import ru.bodro.music.R
import ru.bodro.music.core.downloads.DownloadsClient

@Composable
internal fun RecognitionButton(onClick: () -> Unit) {
    OutlinedButton(onClick, Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 6.dp)) {
        Icon(Icons.Rounded.Mic, contentDescription = null)
        Text(stringResource(R.string.recognize_song), Modifier.padding(start = 8.dp))
    }
}

@Composable
internal fun RecognitionDialog(discover: DiscoverViewModel, onDismiss: () -> Unit, onSearch: (String) -> Unit) {
    var active by remember { mutableStateOf(false) }
    var message by remember { mutableStateOf(R.string.recognize_notice) }
    var match by remember { mutableStateOf<DownloadsClient.Recognition?>(null) }
    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) active = true else message = R.string.recognize_mic
    }
    LifecycleEventEffect(Lifecycle.Event.ON_STOP) { onDismiss() }
    LaunchedEffect(active) {
        if (!active) return@LaunchedEffect
        message = R.string.recognize_listen
        try {
            val pcm = recordClip()
            message = R.string.recognize_wait
            val result = discover.recognize(pcm)
            if (result.title.isNullOrBlank() || result.artist.isNullOrBlank()) {
                message = R.string.recognize_none
            } else {
                match = result
            }
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            message = if (message == R.string.recognize_listen) R.string.recognize_mic else R.string.recognize_error
        } finally {
            active = false
        }
    }
    val song = match
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(stringResource(R.string.recognize_song)) },
        text = {
            Column {
                if (active) LinearProgressIndicator(Modifier.fillMaxWidth().padding(bottom = 16.dp))
                Text(
                    if (song == null) {
                        stringResource(message)
                    } else {
                        stringResource(R.string.recognize_match, song.title.orEmpty(), song.artist.orEmpty())
                    },
                )
            }
        },
        confirmButton = {
            if (song != null) {
                TextButton(onClick = { onSearch("${song.artist} ${song.title}".take(200)) }) {
                    Text(stringResource(R.string.recognize_search))
                }
            } else if (!active) {
                TextButton(onClick = { permission.launch(Manifest.permission.RECORD_AUDIO) }) {
                    Text(stringResource(if (message == R.string.recognize_notice) R.string.recognize_start else R.string.action_retry))
                }
            }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text(stringResource(R.string.action_cancel)) } },
    )
}

// Called only after RequestPermission succeeds. Non-blocking reads let cancellation release the mic promptly.
@SuppressLint("MissingPermission")
private suspend fun recordClip(): ByteArray = withContext(Dispatchers.IO) {
    val rate = 16000
    val mono = AudioFormat.CHANNEL_IN_MONO
    val format = AudioFormat.ENCODING_PCM_16BIT
    val minimum = AudioRecord.getMinBufferSize(rate, mono, format)
    check(minimum > 0)
    val recorder = AudioRecord(MediaRecorder.AudioSource.MIC, rate, mono, format, maxOf(minimum, rate))
    try {
        recorder.startRecording()
        check(recorder.recordingState == AudioRecord.RECORDSTATE_RECORDING)
        val clip = ByteArray(rate * 2 * 8)
        val deadline = SystemClock.elapsedRealtime() + 12000
        var offset = 0
        while (offset < clip.size) {
            delay(40)
            check(SystemClock.elapsedRealtime() < deadline)
            val count = recorder.read(clip, offset, clip.size - offset, AudioRecord.READ_NON_BLOCKING)
            check(count >= 0)
            offset += count
        }
        clip
    } finally {
        recorder.release()
    }
}
