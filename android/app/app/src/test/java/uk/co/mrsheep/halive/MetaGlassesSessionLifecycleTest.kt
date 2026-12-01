package uk.co.mrsheep.halive

import com.meta.wearable.dat.camera.types.StreamError
import com.meta.wearable.dat.camera.types.StreamState
import com.meta.wearable.dat.core.session.DeviceSessionState
import com.meta.wearable.dat.core.types.DeviceSessionError
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import uk.co.mrsheep.halive.services.glasses.MetaWearablesSdkCameraBridge
import uk.co.mrsheep.halive.ui.settings.MetaGlassesUiFormatter

class MetaGlassesSessionLifecycleTest {

    @Test
    fun `awaitSessionStarted succeeds when session transitions IDLE to STARTING to STARTED`() = runBlocking {
        val stateFlow = MutableStateFlow(DeviceSessionState.IDLE)
        val errorsFlow = MutableSharedFlow<DeviceSessionError>(extraBufferCapacity = 4)

        MetaWearablesSdkCameraBridge.awaitSessionStarted(
            stateFlow = stateFlow,
            errorsFlow = errorsFlow,
            deviceName = "RB Meta",
            timeoutMs = 2_000L
        ) {
            stateFlow.value = DeviceSessionState.STARTING
            launch {
                delay(20)
                stateFlow.value = DeviceSessionState.STARTED
            }
        }
    }

    @Test
    fun `awaitSessionStarted surfaces DeviceSessionError when session stops during startup`() = runBlocking {
        val stateFlow = MutableStateFlow(DeviceSessionState.IDLE)
        val errorsFlow = MutableSharedFlow<DeviceSessionError>(extraBufferCapacity = 4)

        try {
            MetaWearablesSdkCameraBridge.awaitSessionStarted(
                stateFlow = stateFlow,
                errorsFlow = errorsFlow,
                deviceName = "RB Meta",
                timeoutMs = 2_000L
            ) {
                stateFlow.value = DeviceSessionState.STARTING
                launch {
                    delay(20)
                    stateFlow.value = DeviceSessionState.STOPPED
                    delay(10)
                    errorsFlow.tryEmit(DeviceSessionError.CAPABILITY_DENIED)
                }
            }
            fail("Expected IllegalStateException when session stops")
        } catch (e: IllegalStateException) {
            val msg = e.message.orEmpty()
            assertTrue("Expected STOPPED in message, got: $msg", msg.contains("STOPPED"))
            assertTrue("Expected CAPABILITY_DENIED in message, got: $msg", msg.contains("CAPABILITY_DENIED"))
        }
    }

    @Test
    fun `awaitSessionStarted fails immediately on synchronous preflight error while state stays IDLE`() = runBlocking {
        val stateFlow = MutableStateFlow(DeviceSessionState.IDLE)
        val errorsFlow = MutableSharedFlow<DeviceSessionError>(extraBufferCapacity = 4)

        val startMs = System.currentTimeMillis()
        try {
            MetaWearablesSdkCameraBridge.awaitSessionStarted(
                stateFlow = stateFlow,
                errorsFlow = errorsFlow,
                deviceName = "RB Meta",
                timeoutMs = 5_000L
            ) {
                // Simulates DeviceSession.start() connectPreflightFailureReason() returning early
                errorsFlow.tryEmit(DeviceSessionError.NO_ELIGIBLE_DEVICE)
            }
            fail("Expected IllegalStateException on preflight error")
        } catch (e: IllegalStateException) {
            val elapsedMs = System.currentTimeMillis() - startMs
            assertTrue("Expected fast failure (<1000ms), took ${elapsedMs}ms", elapsedMs < 1_000L)
            assertTrue(e.message.orEmpty().contains("NO_ELIGIBLE_DEVICE"))
        }
    }

    @Test
    fun `awaitStreamStreaming ignores initial STOPPED state until stream transitions asynchronously`() = runBlocking {
        val stateFlow = MutableStateFlow(StreamState.STOPPED)
        val errorsFlow = MutableSharedFlow<StreamError>(extraBufferCapacity = 4)

        MetaWearablesSdkCameraBridge.awaitStreamStreaming(
            stateFlow = stateFlow,
            errorsFlow = errorsFlow,
            timeoutMs = 2_000L
        ) {
            // Simulates StreamImpl.start() returning while _state is still STOPPED
            launch {
                delay(25)
                stateFlow.value = StreamState.STARTING
                delay(25)
                stateFlow.value = StreamState.STREAMING
            }
        }
    }

    @Test
    fun `awaitStreamStreaming fails if stream stops after starting and includes StreamError`() = runBlocking {
        val stateFlow = MutableStateFlow(StreamState.STOPPED)
        val errorsFlow = MutableSharedFlow<StreamError>(extraBufferCapacity = 4)

        try {
            MetaWearablesSdkCameraBridge.awaitStreamStreaming(
                stateFlow = stateFlow,
                errorsFlow = errorsFlow,
                timeoutMs = 2_000L
            ) {
                launch {
                    delay(15)
                    stateFlow.value = StreamState.STARTING
                    delay(15)
                    errorsFlow.tryEmit(StreamError.HINGE_CLOSED)
                    stateFlow.value = StreamState.STOPPED
                }
            }
            fail("Expected IllegalStateException when stream fails with HINGE_CLOSED")
        } catch (e: IllegalStateException) {
            assertTrue(e.message.orEmpty().contains("HINGE_CLOSED"))
        }
    }

    @Test
    fun `recoveryInstructionForCaptureError maps key SDK errors to actionable spoken guidance`() {
        val permMsg = MetaGlassesUiFormatter.recoveryInstructionForCaptureError(
            "Meta Wearables device session ended in state STOPPED: CAPABILITY_DENIED"
        )
        assertTrue(permMsg.contains("Grant Camera Permission"))

        val hingeMsg = MetaGlassesUiFormatter.recoveryInstructionForCaptureError(
            "Meta Wearables camera stream failed: HINGE_CLOSED"
        )
        assertTrue(hingeMsg.contains("folded or closed"))

        val updateMsg = MetaGlassesUiFormatter.recoveryInstructionForCaptureError(
            "Meta Wearables device session ended in state STOPPED: DAT_APP_ON_THE_GLASSES_UPDATE_REQUIRED"
        )
        assertTrue(updateMsg.contains("update"))

        val batteryMsg = MetaGlassesUiFormatter.recoveryInstructionForCaptureError(
            "Meta Wearables device session ended in state STOPPED: BATTERY_CRITICAL"
        )
        assertTrue(batteryMsg.contains("battery"))

        val disconnectedMsg = MetaGlassesUiFormatter.recoveryInstructionForCaptureError(
            "Meta Wearables device session failed before starting: NO_ELIGIBLE_DEVICE"
        )
        assertTrue(disconnectedMsg.contains("Meta AI"))
    }
}
