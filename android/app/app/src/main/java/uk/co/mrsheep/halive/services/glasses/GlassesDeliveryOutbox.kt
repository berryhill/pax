package uk.co.mrsheep.halive.services.glasses

import android.content.Context
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import uk.co.mrsheep.halive.HAGeminiApp
import java.util.concurrent.TimeUnit

/**
 * Abstraction for scheduling asynchronous outbox delivery and TTL cleanup.
 */
interface GlassesDeliveryScheduler {
    fun enqueueDelivery(captureId: String)
    fun enqueuePendingDrain()
}

/**
 * Production [GlassesDeliveryScheduler] backed by AndroidX [WorkManager]
 * with [NetworkType.CONNECTED] constraints, exponential backoff, and per-captureId
 * [ExistingWorkPolicy.KEEP] for idempotent retries.
 */
class WorkManagerGlassesDeliveryScheduler(
    private val context: Context
) : GlassesDeliveryScheduler {

    companion object {
        const val KEY_CAPTURE_ID = "capture_id"
        private const val WORK_PREFIX = "glasses_deliver_"
        private const val WORK_DRAIN = "glasses_deliver_drain"
    }

    override fun enqueueDelivery(captureId: String) {
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

        val request = OneTimeWorkRequestBuilder<GlassesDeliveryWorker>()
            .setConstraints(constraints)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
            .setInputData(workDataOf(KEY_CAPTURE_ID to captureId))
            .build()

        WorkManager.getInstance(context.applicationContext)
            .enqueueUniqueWork(
                "$WORK_PREFIX$captureId",
                ExistingWorkPolicy.KEEP,
                request
            )
    }

    override fun enqueuePendingDrain() {
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

        val request = OneTimeWorkRequestBuilder<GlassesDeliveryWorker>()
            .setConstraints(constraints)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
            .build()

        WorkManager.getInstance(context.applicationContext)
            .enqueueUniqueWork(
                WORK_DRAIN,
                ExistingWorkPolicy.KEEP,
                request
            )
    }
}

sealed class DeliveryAttemptOutcome {
    data class Delivered(
        val captureId: String,
        val bridgeName: String,
        val remoteFilename: String,
        val remoteCaptionFilename: String?,
        val sha256: String
    ) : DeliveryAttemptOutcome()

    data class RetryLater(val captureId: String, val retryCount: Int, val reason: String) : DeliveryAttemptOutcome()
    data class PermanentFailure(val captureId: String, val reason: String) : DeliveryAttemptOutcome()
    data class ExpiredAndPurged(val captureId: String) : DeliveryAttemptOutcome()
    data class AlreadyCompleted(val captureId: String) : DeliveryAttemptOutcome()
}

/**
 * Decoupled outbox processor that delivers locally stored capture pairs over Ed25519-authenticated
 * bridge HTTP(S), handles idempotent retries under the same `captureId`, deletes local cache files
 * immediately after confirmed delivery, and purges expired entries after retry TTL.
 */
class GlassesOutboxProcessor(
    private val store: GlassesCaptureStore,
    private val uploader: GlassesBridgeUploader,
    private val targetsProvider: () -> List<GlassesBridgeTarget>,
    private val clockMs: () -> Long = { System.currentTimeMillis() },
    private val onDeliveryConfirmed: (captureId: String, remoteFilename: String, remoteCaptionFilename: String?) -> Unit = { _, _, _ -> }
) {
    fun processCapture(captureId: String): DeliveryAttemptOutcome {
        val nowMs = clockMs()
        // Always purge expired entries first
        store.purgeExpired(nowMs)

        val record = store.readRecord(captureId)
            ?: return DeliveryAttemptOutcome.AlreadyCompleted(captureId)

        if (record.status == CaptureDeliveryStatus.DELIVERED) {
            store.deleteCapture(captureId)
            return DeliveryAttemptOutcome.AlreadyCompleted(captureId)
        }

        if (nowMs >= record.expiresAtMs) {
            store.deleteCapture(captureId)
            return DeliveryAttemptOutcome.ExpiredAndPurged(captureId)
        }

        val imageFile = store.imageFile(captureId)
        val captionFile = store.captionFile(captureId)
        val targets = targetsProvider()

        store.updateRecord(record.copy(status = CaptureDeliveryStatus.DELIVERING))

        return when (val result = uploader.uploadPair(targets, captureId, imageFile, captionFile)) {
            is GlassesDeliveryResult.Delivered -> {
                store.updateRecord(
                    record.copy(
                        status = CaptureDeliveryStatus.DELIVERED,
                        deliveredAtMs = clockMs(),
                        lastError = null
                    )
                )
                // Immediately delete local temporary capture directory after confirmed delivery
                store.deleteCapture(captureId)
                onDeliveryConfirmed(captureId, result.remoteFilename, result.remoteCaptionFilename)
                DeliveryAttemptOutcome.Delivered(
                    captureId = captureId,
                    bridgeName = result.bridgeName,
                    remoteFilename = result.remoteFilename,
                    remoteCaptionFilename = result.remoteCaptionFilename,
                    sha256 = result.sha256
                )
            }

            is GlassesDeliveryResult.Failed -> {
                val nextRetries = record.retryCount + 1
                val updated = record.copy(
                    status = CaptureDeliveryStatus.FAILED,
                    retryCount = nextRetries,
                    lastError = result.reason
                )
                store.updateRecord(updated)
                if (result.retryable) {
                    DeliveryAttemptOutcome.RetryLater(
                        captureId = captureId,
                        retryCount = nextRetries,
                        reason = result.reason
                    )
                } else {
                    DeliveryAttemptOutcome.PermanentFailure(
                        captureId = captureId,
                        reason = result.reason
                    )
                }
            }
        }
    }

    fun drainPending(): List<DeliveryAttemptOutcome> {
        val nowMs = clockMs()
        store.purgeExpired(nowMs)
        val pending = store.listPendingRecords(nowMs)
        return pending.map { processCapture(it.captureId) }
    }
}

/**
 * WorkManager worker executing [GlassesOutboxProcessor] with network constraints and backoff.
 */
class GlassesDeliveryWorker(
    appContext: Context,
    params: WorkerParameters
) : CoroutineWorker(appContext, params) {

    override suspend fun doWork(): Result {
        val app = applicationContext as? HAGeminiApp ?: return Result.failure()
        val processor = app.glassesOutboxProcessor
        val captureId = inputData.getString(WorkManagerGlassesDeliveryScheduler.KEY_CAPTURE_ID)

        return if (!captureId.isNullOrBlank()) {
            when (processor.processCapture(captureId)) {
                is DeliveryAttemptOutcome.Delivered,
                is DeliveryAttemptOutcome.AlreadyCompleted,
                is DeliveryAttemptOutcome.ExpiredAndPurged -> Result.success()
                is DeliveryAttemptOutcome.RetryLater -> Result.retry()
                is DeliveryAttemptOutcome.PermanentFailure -> Result.failure()
            }
        } else {
            val outcomes = processor.drainPending()
            if (outcomes.any { it is DeliveryAttemptOutcome.RetryLater }) {
                Result.retry()
            } else {
                Result.success()
            }
        }
    }
}
