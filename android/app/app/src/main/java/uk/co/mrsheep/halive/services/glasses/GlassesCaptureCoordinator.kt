package uk.co.mrsheep.halive.services.glasses

import android.content.Context
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import uk.co.mrsheep.halive.services.BeepHelper
import java.util.UUID

/**
 * On-phone audio/status feedback hook for Meta glasses capture.
 * Implemented on Android using [BeepHelper] and injectable in unit tests.
 */
interface GlassesCaptureFeedback {
    fun onCaptureAcknowledged(captureId: String)
    fun onCapturedLocally(captureId: String, spokenStatus: String)
    fun onDeliveredToFleet(captureId: String, spokenStatus: String)
    fun onCaptureFailed(code: GlassesCaptureErrorCode, recoveryInstruction: String)
}

class AndroidGlassesCaptureFeedback(
    private val context: Context,
    private val onStatusMessage: (String) -> Unit = {}
) : GlassesCaptureFeedback {
    override fun onCaptureAcknowledged(captureId: String) {
        BeepHelper.playReadyBeep(context.applicationContext)
    }

    override fun onCapturedLocally(captureId: String, spokenStatus: String) {
        onStatusMessage(spokenStatus)
    }

    override fun onDeliveredToFleet(captureId: String, spokenStatus: String) {
        onStatusMessage(spokenStatus)
    }

    override fun onCaptureFailed(code: GlassesCaptureErrorCode, recoveryInstruction: String) {
        BeepHelper.playEndBeep(context.applicationContext)
        onStatusMessage(recoveryInstruction)
    }
}

enum class GlassesCapturePhase {
    CAPTURING,
    CAPTURED_LOCALLY,
    DELIVERED_TO_FLEET,
    FAILED
}

data class GlassesCaptureStatusSnapshot(
    val captureId: String?,
    val phase: GlassesCapturePhase,
    val statusMessage: String,
    val updatedAtMs: Long
)

/**
 * Structured outcome returned to voice triggers and the `capture_glasses_photo` local tool.
 * Explicitly separates local capture state (`captured_locally`) from fleet delivery state
 * (`pending_fleet_delivery` vs `delivered_to_fleet`).
 */
sealed class GlassesCaptureOutcome {
    abstract val captureId: String?
    abstract val deduplicated: Boolean
    abstract val localStatus: String
    abstract val deliveryStatus: String
    abstract val spokenFeedback: String

    data class CapturedLocally(
        override val captureId: String,
        val caption: String,
        override val deliveryStatus: String = "pending_fleet_delivery",
        override val spokenFeedback: String = "Captured locally on your Pixel (ID $captureId). Queued for fleet delivery — not yet delivered to fleet."
    ) : GlassesCaptureOutcome() {
        override val deduplicated: Boolean = false
        override val localStatus: String = "captured_locally"
    }

    data class DeduplicatedInFlight(
        override val captureId: String,
        override val spokenFeedback: String = "A glasses capture ($captureId) is already in progress; skipping duplicate request."
    ) : GlassesCaptureOutcome() {
        override val deduplicated: Boolean = true
        override val localStatus: String = "in_progress"
        override val deliveryStatus: String = "pending_fleet_delivery"
    }

    data class DeduplicatedRecent(
        override val captureId: String,
        val deliveredToFleet: Boolean,
        override val spokenFeedback: String = if (deliveredToFleet) {
            "Already captured and delivered to fleet ($captureId); skipping duplicate request."
        } else {
            "Already captured locally ($captureId) and queued for fleet delivery — not yet delivered to fleet; skipping duplicate request."
        }
    ) : GlassesCaptureOutcome() {
        override val deduplicated: Boolean = true
        override val localStatus: String = "captured_locally"
        override val deliveryStatus: String = if (deliveredToFleet) "delivered_to_fleet" else "pending_fleet_delivery"
    }

    data class Failed(
        val code: GlassesCaptureErrorCode,
        val errorMessage: String,
        val recoveryInstruction: String
    ) : GlassesCaptureOutcome() {
        override val captureId: String? = null
        override val deduplicated: Boolean = false
        override val localStatus: String = "failed"
        override val deliveryStatus: String = "not_queued"
        override val spokenFeedback: String = recoveryInstruction
    }
}

/**
 * Coordinates single-still Meta glasses capture on the Pixel (#45, #46, #47, #48):
 * - Enforces an in-flight mutex + configurable cooldown window (default 4s) so duplicate
 *   ASR finals or repeated tool invocations never take a second photo.
 * - Immediately acknowledges on the Pixel via [GlassesCaptureFeedback].
 * - Completes local capture, JPEG compression, and UTF-8 caption pairing even when the
 *   fleet bridge or SSH inbox is completely offline.
 * - Enqueues asynchronous outbox delivery under the same `captureId`.
 * - Clearly distinguishes `"captured locally"` from `"delivered to fleet"`.
 */
class GlassesCaptureCoordinator(
    private val cameraProvider: GlassesCameraProvider,
    private val localProcessor: GlassesLocalProcessor,
    private val outboxScheduler: GlassesDeliveryScheduler,
    private val store: GlassesCaptureStore,
    private val feedback: GlassesCaptureFeedback,
    private val cooldownMs: Long = DEFAULT_COOLDOWN_MS,
    private val clockMs: () -> Long = { System.currentTimeMillis() },
    private val idGenerator: () -> String = {
        "glasses_${UUID.randomUUID().toString().replace("-", "").take(12)}"
    }
) {
    companion object {
        /** Cooldown window (4s, within 3–5s requirement) to deduplicate duplicate triggers. */
        const val DEFAULT_COOLDOWN_MS = 4_000L
    }

    private data class CompletedCaptureState(
        val captureId: String,
        val completedAtMs: Long,
        val deliveredToFleet: Boolean
    )

    private val stateMutex = Mutex()
    private var inFlightCaptureId: String? = null
    private var lastCompleted: CompletedCaptureState? = null

    private val _statusFlow = MutableStateFlow<GlassesCaptureStatusSnapshot?>(null)
    val statusFlow: StateFlow<GlassesCaptureStatusSnapshot?> = _statusFlow.asStateFlow()

    /**
     * Requests a single still capture from paired Meta glasses.
     * Safe to call concurrently from wake-word/voice transcript routing and local tool execution.
     */
    suspend fun requestCapture(
        spokenCaption: String? = null,
        source: String = "voice"
    ): GlassesCaptureOutcome {
        val nowMs = clockMs()

        // 1. Acquire short-lived state lock to enforce in-flight mutex & cooldown guard
        val captureId = stateMutex.withLock {
            inFlightCaptureId?.let { activeId ->
                return GlassesCaptureOutcome.DeduplicatedInFlight(captureId = activeId)
            }
            lastCompleted?.let { recent ->
                if (nowMs - recent.completedAtMs < cooldownMs) {
                    return GlassesCaptureOutcome.DeduplicatedRecent(
                        captureId = recent.captureId,
                        deliveredToFleet = recent.deliveredToFleet
                    )
                }
            }
            val newId = idGenerator()
            inFlightCaptureId = newId
            newId
        }

        // 2. Acknowledge immediately on the Pixel
        _statusFlow.value = GlassesCaptureStatusSnapshot(
            captureId = captureId,
            phase = GlassesCapturePhase.CAPTURING,
            statusMessage = "Capturing photo from Meta glasses ($source)...",
            updatedAtMs = clockMs()
        )
        feedback.onCaptureAcknowledged(captureId)

        // Opportunistic TTL cleanup of old expired captures
        runCatching { store.purgeExpired(clockMs()) }

        return try {
            // 3. Request single still (enforces permissions + pairing/connection; writes no files on failure)
            when (val captureResult = cameraProvider.captureStill()) {
                is GlassesCaptureResult.Failure -> {
                    stateMutex.withLock {
                        if (inFlightCaptureId == captureId) {
                            inFlightCaptureId = null
                        }
                    }
                    _statusFlow.value = GlassesCaptureStatusSnapshot(
                        captureId = null,
                        phase = GlassesCapturePhase.FAILED,
                        statusMessage = captureResult.recoveryInstruction,
                        updatedAtMs = clockMs()
                    )
                    feedback.onCaptureFailed(captureResult.code, captureResult.recoveryInstruction)
                    GlassesCaptureOutcome.Failed(
                        code = captureResult.code,
                        errorMessage = captureResult.message,
                        recoveryInstruction = captureResult.recoveryInstruction
                    )
                }

                is GlassesCaptureResult.Success -> {
                    // 4. Local image compression & UTF-8 caption pairing (works 100% offline)
                    val processed = localProcessor.processAndStore(
                        captureId = captureId,
                        rawJpegBytes = captureResult.rawJpegBytes,
                        rotationDegrees = captureResult.rotationDegrees,
                        spokenPrompt = spokenCaption,
                        nowMs = clockMs()
                    )

                    // 5. Enqueue async SSH delivery (never fails or blocks local capture)
                    runCatching { outboxScheduler.enqueueDelivery(captureId) }

                    val completedAt = clockMs()
                    stateMutex.withLock {
                        if (inFlightCaptureId == captureId) {
                            inFlightCaptureId = null
                        }
                        lastCompleted = CompletedCaptureState(
                            captureId = captureId,
                            completedAtMs = completedAt,
                            deliveredToFleet = false
                        )
                    }

                    val outcome = GlassesCaptureOutcome.CapturedLocally(
                        captureId = captureId,
                        caption = processed.record.caption
                    )
                    _statusFlow.value = GlassesCaptureStatusSnapshot(
                        captureId = captureId,
                        phase = GlassesCapturePhase.CAPTURED_LOCALLY,
                        statusMessage = outcome.spokenFeedback,
                        updatedAtMs = completedAt
                    )
                    feedback.onCapturedLocally(captureId, outcome.spokenFeedback)
                    outcome
                }
            }
        } catch (e: Exception) {
            stateMutex.withLock {
                if (inFlightCaptureId == captureId) {
                    inFlightCaptureId = null
                }
            }
            val recovery = "No photo was saved. Local capture failed: ${e.message ?: "unexpected error"}. Please try again."
            _statusFlow.value = GlassesCaptureStatusSnapshot(
                captureId = null,
                phase = GlassesCapturePhase.FAILED,
                statusMessage = recovery,
                updatedAtMs = clockMs()
            )
            feedback.onCaptureFailed(GlassesCaptureErrorCode.CAPTURE_FAILED, recovery)
            GlassesCaptureOutcome.Failed(
                code = GlassesCaptureErrorCode.CAPTURE_FAILED,
                errorMessage = e.message ?: "Unexpected capture error",
                recoveryInstruction = recovery
            )
        }
    }

    /**
     * Called by [GlassesOutboxProcessor] after atomic SSH delivery is confirmed on the fleet inbox.
     * Updates status from `"captured locally"` to `"delivered to fleet"`.
     */
    fun notifyDeliveryConfirmed(captureId: String) {
        val nowMs = clockMs()
        lastCompleted?.let { recent ->
            if (recent.captureId == captureId) {
                lastCompleted = recent.copy(deliveredToFleet = true)
            }
        }
        val msg = "Delivered to fleet (ID $captureId). Temporary local copy cleaned up."
        _statusFlow.value = GlassesCaptureStatusSnapshot(
            captureId = captureId,
            phase = GlassesCapturePhase.DELIVERED_TO_FLEET,
            statusMessage = msg,
            updatedAtMs = nowMs
        )
        feedback.onDeliveredToFleet(captureId, msg)
    }
}
