package uk.co.mrsheep.halive.services.glasses

import uk.co.mrsheep.halive.services.camera.FrameProcessor
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/**
 * Local JPEG compression interface delegating to [FrameProcessor.processJpeg] on Android
 * and injectable for pure-JVM unit tests.
 */
fun interface GlassesFrameCompressor {
    fun compress(
        rawJpeg: ByteArray,
        maxDimension: Int,
        rotationDegrees: Int,
        quality: Int
    ): ByteArray
}

/**
 * Default Android frame compressor reusing [FrameProcessor.processJpeg].
 */
object AndroidGlassesFrameCompressor : GlassesFrameCompressor {
    override fun compress(
        rawJpeg: ByteArray,
        maxDimension: Int,
        rotationDegrees: Int,
        quality: Int
    ): ByteArray {
        return try {
            FrameProcessor.processJpeg(
                jpegData = rawJpeg,
                maxDimension = maxDimension,
                rotationDegrees = rotationDegrees,
                quality = quality
            )
        } catch (_: Throwable) {
            // Safe fallback if Android BitmapFactory is unavailable (e.g. JVM unit tests)
            rawJpeg
        }
    }
}

/**
 * Produces a UTF-8 caption for a captured glasses still.
 * Can be backed by a user-provided spoken prompt/caption or a local frame analyzer.
 */
fun interface GlassesCaptionGenerator {
    suspend fun generateCaption(
        processedJpeg: ByteArray,
        spokenPrompt: String?,
        capturedAtMs: Long
    ): String
}

/**
 * Offline-first local captioner that pairs the user's spoken caption/prompt with the still,
 * or generates a deterministic UTC timestamp fallback caption when no prompt was spoken.
 */
class LocalGlassesCaptionGenerator : GlassesCaptionGenerator {
    override suspend fun generateCaption(
        processedJpeg: ByteArray,
        spokenPrompt: String?,
        capturedAtMs: Long
    ): String {
        val cleaned = spokenPrompt?.trim()?.replace(Regex("\\s+"), " ")
        if (!cleaned.isNullOrBlank()) {
            return cleaned
        }
        val isoUtc = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("UTC")
        }.format(Date(capturedAtMs))
        return "Meta glasses snapshot captured locally at $isoUtc (${processedJpeg.size} bytes)."
    }
}

data class ProcessedGlassesCapture(
    val record: GlassesCaptureRecord,
    val imageFile: File,
    val captionFile: File
)

/**
 * Local image processing, JPEG compression, and UTF-8 caption pairing pipeline (#47).
 *
 * Runs 100% locally on the Pixel with zero dependency on fleet bridge or SSH reachability.
 */
class GlassesLocalProcessor(
    private val store: GlassesCaptureStore,
    private val compressor: GlassesFrameCompressor = AndroidGlassesFrameCompressor,
    private val captionGenerator: GlassesCaptionGenerator = LocalGlassesCaptionGenerator(),
    private val maxDimension: Int = DEFAULT_MAX_DIMENSION,
    private val jpegQuality: Int = DEFAULT_JPEG_QUALITY,
    private val retryTtlMs: Long = GlassesCaptureStore.DEFAULT_RETRY_TTL_MS
) {
    companion object {
        const val DEFAULT_MAX_DIMENSION = 1280
        const val DEFAULT_JPEG_QUALITY = 82
    }

    suspend fun processAndStore(
        captureId: String,
        rawJpegBytes: ByteArray,
        rotationDegrees: Int = 0,
        spokenPrompt: String? = null,
        nowMs: Long = System.currentTimeMillis()
    ): ProcessedGlassesCapture {
        require(rawJpegBytes.isNotEmpty()) { "Raw JPEG bytes must not be empty" }

        val compressed = compressor.compress(
            rawJpeg = rawJpegBytes,
            maxDimension = maxDimension,
            rotationDegrees = rotationDegrees,
            quality = jpegQuality
        )
        val finalJpeg = if (compressed.isNotEmpty()) compressed else rawJpegBytes

        val caption = captionGenerator.generateCaption(
            processedJpeg = finalJpeg,
            spokenPrompt = spokenPrompt,
            capturedAtMs = nowMs
        ).trim().ifBlank { "Meta glasses snapshot ($captureId)" }

        val record = store.saveProcessedCapture(
            captureId = captureId,
            jpegBytes = finalJpeg,
            caption = caption,
            nowMs = nowMs,
            ttlMs = retryTtlMs
        )

        return ProcessedGlassesCapture(
            record = record,
            imageFile = store.imageFile(captureId),
            captionFile = store.captionFile(captureId)
        )
    }
}
