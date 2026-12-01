package uk.co.mrsheep.halive

import android.media.AudioManager
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.services.audio.AudioVolumeBackend
import uk.co.mrsheep.halive.services.audio.MediaVolumeController

class MediaVolumeControllerTest {

    private class FakeAudioVolumeBackend(
        var mediaVolume: Int = 25,
        var mediaMin: Int = 0,
        var mediaMax: Int = 25,
        var callVolume: Int = 5,
        var callMax: Int = 7,
        var audioMode: Int = AudioManager.MODE_IN_COMMUNICATION,
        var fixedVolume: Boolean = false,
        var scoActive: Boolean = true,
        var commDevice: String? = "bluetooth_sco",
        var ignoreSetStreamVolume: Boolean = false,
        var ignoreAdjustStreamVolume: Boolean = false,
        var partialSetTargetOverride: Int? = null,
        var throwSecurityOnSet: Boolean = false
    ) : AudioVolumeBackend {

        val mutatedStreams = mutableListOf<Int>()
        var setCalls = 0
        var adjustCalls = 0

        override fun getStreamVolume(streamType: Int): Int = when (streamType) {
            AudioManager.STREAM_MUSIC -> mediaVolume
            AudioManager.STREAM_VOICE_CALL -> callVolume
            else -> 0
        }

        override fun getStreamMinVolume(streamType: Int): Int = when (streamType) {
            AudioManager.STREAM_MUSIC -> mediaMin
            else -> 0
        }

        override fun getStreamMaxVolume(streamType: Int): Int = when (streamType) {
            AudioManager.STREAM_MUSIC -> mediaMax
            AudioManager.STREAM_VOICE_CALL -> callMax
            else -> 15
        }

        override fun setStreamVolume(streamType: Int, index: Int, flags: Int) {
            setCalls++
            mutatedStreams.add(streamType)
            if (throwSecurityOnSet) throw SecurityException("DND policy denied")
            if (ignoreSetStreamVolume) return
            if (streamType == AudioManager.STREAM_MUSIC) {
                val applied = partialSetTargetOverride ?: index
                mediaVolume = applied.coerceIn(mediaMin, mediaMax)
            } else if (streamType == AudioManager.STREAM_VOICE_CALL) {
                callVolume = index.coerceIn(0, callMax)
            }
        }

        override fun adjustStreamVolume(streamType: Int, direction: Int, flags: Int) {
            adjustCalls++
            mutatedStreams.add(streamType)
            if (ignoreAdjustStreamVolume) return
            val delta = when (direction) {
                AudioManager.ADJUST_RAISE -> 1
                AudioManager.ADJUST_LOWER -> -1
                else -> 0
            }
            if (streamType == AudioManager.STREAM_MUSIC) {
                mediaVolume = (mediaVolume + delta).coerceIn(mediaMin, mediaMax)
            } else if (streamType == AudioManager.STREAM_VOICE_CALL) {
                callVolume = (callVolume + delta).coerceIn(0, callMax)
            }
        }

        override fun getMode(): Int = audioMode
        override fun isVolumeFixed(): Boolean = fixedVolume
        override fun isBluetoothScoCommunicationActive(): Boolean = scoActive
        override fun getCommunicationDeviceLabel(): String? = commDevice
    }

    @Test
    fun setMediaVolumePercentScalesToPixel25StepRangeWithoutTouchingCallVolume() {
        val backend = FakeAudioVolumeBackend(mediaVolume = 25, mediaMax = 25, callVolume = 5)
        val controller = MediaVolumeController(backend)

        val result = controller.setMediaVolumePercent(50)

        assertTrue(result.applied)
        assertFalse(result.partial)
        assertEquals(13, result.targetVolume)
        assertEquals(13, result.after.mediaVolume)
        assertEquals(52, result.after.mediaPercent)
        assertEquals("setStreamVolume", result.methodUsed)
        assertTrue(result.callVolumeUnchanged)
        assertEquals(5, result.after.callVolume)
        assertNull(result.failureReason)
        assertTrue(backend.mutatedStreams.all { it == AudioManager.STREAM_MUSIC })
    }

    @Test
    fun adjustMediaVolumeStepsDecrementsStreamMusicOnly() {
        val backend = FakeAudioVolumeBackend(mediaVolume = 25, mediaMax = 25, callVolume = 6)
        val controller = MediaVolumeController(backend)

        val result = controller.adjustMediaVolumeSteps(-1)

        assertTrue(result.applied)
        assertEquals(24, result.after.mediaVolume)
        assertEquals(6, result.after.callVolume)
        assertTrue(result.callVolumeUnchanged)
        assertTrue(backend.mutatedStreams.all { it == AudioManager.STREAM_MUSIC })
    }

    @Test
    fun fallsBackToAdjustStreamVolumeWhenSetStreamVolumeIsIgnored() {
        val backend = FakeAudioVolumeBackend(
            mediaVolume = 25,
            mediaMax = 25,
            callVolume = 5,
            ignoreSetStreamVolume = true,
            ignoreAdjustStreamVolume = false
        )
        val controller = MediaVolumeController(backend)

        val result = controller.setMediaVolumePercent(50)

        assertTrue(result.applied)
        assertEquals(13, result.after.mediaVolume)
        assertEquals("adjustStreamVolume", result.methodUsed)
        assertEquals(1, backend.setCalls)
        assertEquals(12, backend.adjustCalls)
        assertTrue(result.callVolumeUnchanged)
        assertTrue(backend.mutatedStreams.all { it == AudioManager.STREAM_MUSIC })
    }

    @Test
    fun reportsAccurateFailureWhenStuckAt25Of25DuringActiveBluetoothScoCall() {
        val backend = FakeAudioVolumeBackend(
            mediaVolume = 25,
            mediaMax = 25,
            callVolume = 5,
            audioMode = AudioManager.MODE_IN_COMMUNICATION,
            scoActive = true,
            commDevice = "bluetooth_sco",
            ignoreSetStreamVolume = true,
            ignoreAdjustStreamVolume = true
        )
        val controller = MediaVolumeController(backend)

        val result = controller.setMediaVolumePercent(50)

        assertFalse(result.applied)
        assertFalse(result.partial)
        assertEquals(25, result.after.mediaVolume)
        assertEquals(13, result.targetVolume)
        assertEquals("failed", result.methodUsed)
        assertTrue(result.callVolumeUnchanged)
        assertEquals(5, result.after.callVolume)
        // Stops after 1 failed adjust step rather than looping 12 times
        assertEquals(1, backend.setCalls)
        assertEquals(1, backend.adjustCalls)
        assertNotNull(result.failureReason)
        assertTrue(result.failureReason!!.contains("25/25"))
        assertTrue(result.failureReason!!.contains("STREAM_MUSIC"))
        assertTrue(result.failureReason!!.contains("MODE_IN_COMMUNICATION"))
        assertTrue(result.failureReason!!.contains("Bluetooth SCO"))
    }

    @Test
    fun fixedVolumeDeviceFailsFastWithoutMutatingStreams() {
        val backend = FakeAudioVolumeBackend(
            mediaVolume = 25,
            mediaMax = 25,
            fixedVolume = true
        )
        val controller = MediaVolumeController(backend)

        val result = controller.setMediaVolumePercent(50)

        assertFalse(result.applied)
        assertEquals(0, backend.setCalls)
        assertEquals(0, backend.adjustCalls)
        assertTrue(result.failureReason!!.contains("fixed volume", ignoreCase = true))
    }

    @Test
    fun snapshotReportsCommunicationModeAndScaleAccurately() {
        val backend = FakeAudioVolumeBackend(
            mediaVolume = 25,
            mediaMax = 25,
            callVolume = 4,
            callMax = 7,
            audioMode = AudioManager.MODE_IN_COMMUNICATION,
            scoActive = true,
            commDevice = "ble_headset"
        )
        val snap = MediaVolumeController(backend).getSnapshot()

        assertEquals(25, snap.mediaVolume)
        assertEquals(25, snap.mediaMaxVolume)
        assertEquals(100, snap.mediaPercent)
        assertEquals(4, snap.callVolume)
        assertEquals(7, snap.callMaxVolume)
        assertEquals("MODE_IN_COMMUNICATION", snap.audioMode)
        assertTrue(snap.isInCommunicationMode)
        assertTrue(snap.bluetoothScoActive)
        assertEquals("ble_headset", snap.communicationDevice)
    }

    @Test
    fun noopWhenAlreadyAtTargetVolumeMakesZeroMutations() {
        val backend = FakeAudioVolumeBackend(mediaVolume = 13, mediaMax = 25, callVolume = 5)
        val result = MediaVolumeController(backend).setMediaVolumePercent(50)

        assertTrue(result.applied)
        assertFalse(result.partial)
        assertEquals("noop", result.methodUsed)
        assertEquals(0, backend.setCalls)
        assertEquals(0, backend.adjustCalls)
        assertTrue(result.callVolumeUnchanged)
    }

    @Test
    fun securityExceptionReturnsCleanFailureWithoutThrowing() {
        val backend = FakeAudioVolumeBackend(
            mediaVolume = 25,
            mediaMax = 25,
            callVolume = 5,
            throwSecurityOnSet = true
        )
        val result = MediaVolumeController(backend).setMediaVolumePercent(50)

        assertFalse(result.applied)
        assertFalse(result.partial)
        assertEquals("failed", result.methodUsed)
        assertTrue(result.callVolumeUnchanged)
        assertNotNull(result.failureReason)
        assertTrue(result.failureReason!!.contains("SecurityException"))
    }

    @Test
    fun partialSetStreamVolumeMoveReportsSetStreamVolumeMethodAccurately() {
        val backend = FakeAudioVolumeBackend(
            mediaVolume = 25,
            mediaMax = 25,
            callVolume = 5,
            partialSetTargetOverride = 20,
            ignoreAdjustStreamVolume = true
        )
        val result = MediaVolumeController(backend).setMediaVolumePercent(50)

        assertFalse(result.applied)
        assertTrue(result.partial)
        assertEquals(20, result.after.mediaVolume)
        assertEquals("setStreamVolume", result.methodUsed)
        assertTrue(result.callVolumeUnchanged)
        assertNotNull(result.failureReason)
        assertTrue(result.failureReason!!.contains("25/25 to 20/25"))
    }

    @Test
    fun builtInSpeaker15StepScaleWorksInNormalMode() {
        val backend = FakeAudioVolumeBackend(
            mediaVolume = 15,
            mediaMax = 15,
            callVolume = 4,
            audioMode = AudioManager.MODE_NORMAL,
            scoActive = false,
            commDevice = "builtin_speaker"
        )
        val result = MediaVolumeController(backend).setMediaVolumePercent(50)

        assertTrue(result.applied)
        assertEquals(8, result.targetVolume)
        assertEquals(8, result.after.mediaVolume)
        assertEquals("MODE_NORMAL", result.after.audioMode)
        assertFalse(result.after.isInCommunicationMode)
        assertFalse(result.after.bluetoothScoActive)
        assertTrue(result.callVolumeUnchanged)
    }
}
