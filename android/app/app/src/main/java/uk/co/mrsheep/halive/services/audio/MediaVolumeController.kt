package uk.co.mrsheep.halive.services.audio

import android.content.Context
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Build
import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * Abstraction over [AudioManager] stream volume & routing APIs so media volume control
 * can be unit-tested deterministically without Android framework stubs.
 */
interface AudioVolumeBackend {
    fun getStreamVolume(streamType: Int): Int
    fun getStreamMinVolume(streamType: Int): Int
    fun getStreamMaxVolume(streamType: Int): Int
    fun setStreamVolume(streamType: Int, index: Int, flags: Int)
    fun adjustStreamVolume(streamType: Int, direction: Int, flags: Int)
    fun getMode(): Int
    fun isVolumeFixed(): Boolean
    fun isBluetoothScoCommunicationActive(): Boolean
    fun getCommunicationDeviceLabel(): String?
}

class AndroidAudioVolumeBackend(
    private val audioManager: AudioManager
) : AudioVolumeBackend {

    override fun getStreamVolume(streamType: Int): Int = audioManager.getStreamVolume(streamType)

    override fun getStreamMinVolume(streamType: Int): Int {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            audioManager.getStreamMinVolume(streamType)
        } else {
            0
        }
    }

    override fun getStreamMaxVolume(streamType: Int): Int = audioManager.getStreamMaxVolume(streamType)

    override fun setStreamVolume(streamType: Int, index: Int, flags: Int) {
        audioManager.setStreamVolume(streamType, index, flags)
    }

    override fun adjustStreamVolume(streamType: Int, direction: Int, flags: Int) {
        audioManager.adjustStreamVolume(streamType, direction, flags)
    }

    override fun getMode(): Int = audioManager.mode

    override fun isVolumeFixed(): Boolean = audioManager.isVolumeFixed

    override fun isBluetoothScoCommunicationActive(): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val dev = audioManager.communicationDevice
            dev?.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO ||
                dev?.type == AudioDeviceInfo.TYPE_BLE_HEADSET
        } else {
            @Suppress("DEPRECATION")
            audioManager.isBluetoothScoOn
        }
    }

    override fun getCommunicationDeviceLabel(): String? {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            when (audioManager.communicationDevice?.type) {
                AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> "bluetooth_sco"
                AudioDeviceInfo.TYPE_BLE_HEADSET -> "ble_headset"
                AudioDeviceInfo.TYPE_BLUETOOTH_A2DP -> "bluetooth_a2dp"
                AudioDeviceInfo.TYPE_USB_HEADSET -> "usb_headset"
                AudioDeviceInfo.TYPE_WIRED_HEADSET -> "wired_headset"
                AudioDeviceInfo.TYPE_BUILTIN_SPEAKER -> "builtin_speaker"
                AudioDeviceInfo.TYPE_BUILTIN_EARPIECE -> "builtin_earpiece"
                null -> null
                else -> "other"
            }
        } else {
            @Suppress("DEPRECATION")
            when {
                audioManager.isBluetoothScoOn -> "bluetooth_sco"
                audioManager.isSpeakerphoneOn -> "builtin_speaker"
                else -> null
            }
        }
    }
}

data class MediaVolumeSnapshot(
    val mediaVolume: Int,
    val mediaMinVolume: Int,
    val mediaMaxVolume: Int,
    val mediaPercent: Int,
    val callVolume: Int,
    val callMaxVolume: Int,
    val audioMode: String,
    val isInCommunicationMode: Boolean,
    val bluetoothScoActive: Boolean,
    val communicationDevice: String?,
    val isVolumeFixed: Boolean
)

data class MediaVolumeResult(
    val applied: Boolean,
    val partial: Boolean,
    val before: MediaVolumeSnapshot,
    val after: MediaVolumeSnapshot,
    val targetVolume: Int,
    val targetPercent: Int,
    val methodUsed: String,
    val callVolumeUnchanged: Boolean,
    val failureReason: String? = null
)

/**
 * Explicit controller for Android's media audio stream ([AudioManager.STREAM_MUSIC]).
 *
 * Guarantees:
 * - Targets [AudioManager.STREAM_MUSIC] exclusively and never mutates [AudioManager.STREAM_VOICE_CALL].
 * - Scales percentages against the device's live min/max range (e.g., 0..25 on Pixel Bluetooth,
 *   0..15 on built-in speaker).
 * - Verifies post-write [AudioManager.getStreamVolume] readback and falls back to explicit
 *   [AudioManager.adjustStreamVolume] steps on [AudioManager.STREAM_MUSIC] if [AudioManager.setStreamVolume]
 *   does not move the stream.
 * - Reports an accurate diagnostic failure when Android holds [AudioManager.STREAM_MUSIC] pinned
 *   (e.g., stuck at 25/25 during [AudioManager.MODE_IN_COMMUNICATION] over Bluetooth SCO / Absolute Volume).
 */
class MediaVolumeController(
    private val backend: AudioVolumeBackend
) {

    companion object {
        const val STREAM_MEDIA = AudioManager.STREAM_MUSIC
        const val STREAM_CALL = AudioManager.STREAM_VOICE_CALL

        fun fromContext(context: Context): MediaVolumeController? {
            val am = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return null
            return MediaVolumeController(AndroidAudioVolumeBackend(am))
        }

        internal fun modeName(mode: Int): String = when (mode) {
            AudioManager.MODE_NORMAL -> "MODE_NORMAL"
            AudioManager.MODE_RINGTONE -> "MODE_RINGTONE"
            AudioManager.MODE_IN_CALL -> "MODE_IN_CALL"
            AudioManager.MODE_IN_COMMUNICATION -> "MODE_IN_COMMUNICATION"
            AudioManager.MODE_CALL_SCREENING -> "MODE_CALL_SCREENING"
            else -> "MODE_UNKNOWN($mode)"
        }

        internal fun indexToPercent(index: Int, min: Int, max: Int): Int {
            val span = max - min
            if (span <= 0) return 0
            return (((index - min).toDouble() / span.toDouble()) * 100.0)
                .roundToInt()
                .coerceIn(0, 100)
        }

        internal fun percentToIndex(percent: Int, min: Int, max: Int): Int {
            val clamped = percent.coerceIn(0, 100)
            val span = (max - min).coerceAtLeast(0)
            return (min + (span.toDouble() * clamped / 100.0).roundToInt()).coerceIn(min, max)
        }
    }

    fun getSnapshot(): MediaVolumeSnapshot {
        val mediaMin = backend.getStreamMinVolume(STREAM_MEDIA)
        val mediaMax = backend.getStreamMaxVolume(STREAM_MEDIA).coerceAtLeast(mediaMin)
        val mediaVol = backend.getStreamVolume(STREAM_MEDIA).coerceIn(mediaMin, mediaMax)
        val callMax = backend.getStreamMaxVolume(STREAM_CALL).coerceAtLeast(0)
        val callVol = backend.getStreamVolume(STREAM_CALL).coerceAtLeast(0)
        val mode = backend.getMode()
        return MediaVolumeSnapshot(
            mediaVolume = mediaVol,
            mediaMinVolume = mediaMin,
            mediaMaxVolume = mediaMax,
            mediaPercent = indexToPercent(mediaVol, mediaMin, mediaMax),
            callVolume = callVol,
            callMaxVolume = callMax,
            audioMode = modeName(mode),
            isInCommunicationMode = mode == AudioManager.MODE_IN_COMMUNICATION || mode == AudioManager.MODE_IN_CALL,
            bluetoothScoActive = backend.isBluetoothScoCommunicationActive(),
            communicationDevice = backend.getCommunicationDeviceLabel(),
            isVolumeFixed = backend.isVolumeFixed()
        )
    }

    fun setMediaVolumePercent(percent: Int, showUi: Boolean = false): MediaVolumeResult {
        val before = getSnapshot()
        val clampedPercent = percent.coerceIn(0, 100)
        val targetIndex = percentToIndex(clampedPercent, before.mediaMinVolume, before.mediaMaxVolume)
        return setMediaVolumeIndex(targetIndex, showUi = showUi)
    }

    fun adjustMediaVolumeSteps(delta: Int, showUi: Boolean = false): MediaVolumeResult {
        val before = getSnapshot()
        val targetIndex = (before.mediaVolume + delta).coerceIn(before.mediaMinVolume, before.mediaMaxVolume)
        return setMediaVolumeIndex(targetIndex, showUi = showUi)
    }

    fun setMediaVolumeIndex(targetIndex: Int, showUi: Boolean = false): MediaVolumeResult {
        val before = getSnapshot()
        val target = targetIndex.coerceIn(before.mediaMinVolume, before.mediaMaxVolume)
        val targetPercent = indexToPercent(target, before.mediaMinVolume, before.mediaMaxVolume)

        if (before.isVolumeFixed) {
            return MediaVolumeResult(
                applied = false,
                partial = false,
                before = before,
                after = before,
                targetVolume = target,
                targetPercent = targetPercent,
                methodUsed = "failed",
                callVolumeUnchanged = true,
                failureReason = "Device reports fixed volume; Android does not allow software changes to STREAM_MUSIC."
            )
        }

        if (target == before.mediaVolume) {
            return MediaVolumeResult(
                applied = true,
                partial = false,
                before = before,
                after = before,
                targetVolume = target,
                targetPercent = targetPercent,
                methodUsed = "noop",
                callVolumeUnchanged = true
            )
        }

        val flags = if (showUi) AudioManager.FLAG_SHOW_UI else 0

        // 1. Explicit direct stream set on STREAM_MUSIC (never STREAM_VOICE_CALL).
        try {
            backend.setStreamVolume(STREAM_MEDIA, target, flags)
        } catch (e: SecurityException) {
            val afterErr = getSnapshot()
            return MediaVolumeResult(
                applied = false,
                partial = false,
                before = before,
                after = afterErr,
                targetVolume = target,
                targetPercent = targetPercent,
                methodUsed = "failed",
                callVolumeUnchanged = before.callVolume == afterErr.callVolume,
                failureReason = "Android denied STREAM_MUSIC volume change (SecurityException): ${e.message ?: "restricted audio policy"}."
            )
        }
        val afterSet = getSnapshot()
        if (afterSet.mediaVolume == target) {
            return MediaVolumeResult(
                applied = true,
                partial = false,
                before = before,
                after = afterSet,
                targetVolume = target,
                targetPercent = targetPercent,
                methodUsed = "setStreamVolume",
                callVolumeUnchanged = before.callVolume == afterSet.callVolume
            )
        }

        // 2. Fallback: explicit step adjustments on STREAM_MUSIC.
        // Stop immediately if a step produces no change (e.g., Android/Bluetooth SCO pinned the stream).
        val maxSteps = (before.mediaMaxVolume - before.mediaMinVolume).coerceAtLeast(1)
        var current = afterSet.mediaVolume
        var stepsRemaining = minOf(abs(target - current), maxSteps)
        var adjustProgressed = false
        while (current != target && stepsRemaining > 0) {
            val direction = if (target > current) {
                AudioManager.ADJUST_RAISE
            } else {
                AudioManager.ADJUST_LOWER
            }
            try {
                backend.adjustStreamVolume(STREAM_MEDIA, direction, flags)
            } catch (e: SecurityException) {
                val afterErr = getSnapshot()
                return MediaVolumeResult(
                    applied = false,
                    partial = afterErr.mediaVolume != before.mediaVolume,
                    before = before,
                    after = afterErr,
                    targetVolume = target,
                    targetPercent = targetPercent,
                    methodUsed = if (adjustProgressed) "adjustStreamVolume" else if (afterSet.mediaVolume != before.mediaVolume) "setStreamVolume" else "failed",
                    callVolumeUnchanged = before.callVolume == afterErr.callVolume,
                    failureReason = "Android denied STREAM_MUSIC step adjustment (SecurityException): ${e.message ?: "restricted audio policy"}."
                )
            }
            val next = backend.getStreamVolume(STREAM_MEDIA)
                .coerceIn(before.mediaMinVolume, before.mediaMaxVolume)
            if (next == current) {
                break
            }
            adjustProgressed = true
            current = next
            stepsRemaining--
        }

        val afterAdjust = getSnapshot()
        val callUnchanged = before.callVolume == afterAdjust.callVolume
        if (afterAdjust.mediaVolume == target) {
            return MediaVolumeResult(
                applied = true,
                partial = false,
                before = before,
                after = afterAdjust,
                targetVolume = target,
                targetPercent = targetPercent,
                methodUsed = "adjustStreamVolume",
                callVolumeUnchanged = callUnchanged
            )
        }

        val movedTowardTarget =
            (target < before.mediaVolume && afterAdjust.mediaVolume < before.mediaVolume) ||
                (target > before.mediaVolume && afterAdjust.mediaVolume > before.mediaVolume)

        val partialMethod = when {
            !movedTowardTarget -> "failed"
            adjustProgressed -> "adjustStreamVolume"
            afterSet.mediaVolume != before.mediaVolume -> "setStreamVolume"
            else -> "failed"
        }

        return MediaVolumeResult(
            applied = false,
            partial = movedTowardTarget,
            before = before,
            after = afterAdjust,
            targetVolume = target,
            targetPercent = targetPercent,
            methodUsed = partialMethod,
            callVolumeUnchanged = callUnchanged,
            failureReason = buildFailureReason(before, afterAdjust, target)
        )
    }

    private fun buildFailureReason(
        before: MediaVolumeSnapshot,
        after: MediaVolumeSnapshot,
        target: Int
    ): String {
        val callNote = "Call volume (STREAM_VOICE_CALL) remained unchanged at ${after.callVolume}/${after.callMaxVolume}."
        val progress = if (after.mediaVolume == before.mediaVolume) {
            "remained stuck at ${after.mediaVolume}/${after.mediaMaxVolume}"
        } else {
            "only moved from ${before.mediaVolume}/${before.mediaMaxVolume} to ${after.mediaVolume}/${after.mediaMaxVolume}"
        }
        return when {
            after.isInCommunicationMode && after.bluetoothScoActive ->
                "Android media volume (STREAM_MUSIC) $progress instead of target $target/${after.mediaMaxVolume} while ${after.audioMode} is active over Bluetooth SCO (${after.communicationDevice ?: "bluetooth"}). On Pixel/Android devices with Bluetooth Absolute Volume, STREAM_MUSIC may be locked during an active voice call; adjust volume on the headset or after the call ends. $callNote"
            after.isInCommunicationMode ->
                "Android media volume (STREAM_MUSIC) $progress instead of target $target/${after.mediaMaxVolume} while ${after.audioMode} is active. $callNote"
            else ->
                "Android media volume (STREAM_MUSIC) $progress instead of target $target/${after.mediaMaxVolume}. $callNote"
        }
    }
}
