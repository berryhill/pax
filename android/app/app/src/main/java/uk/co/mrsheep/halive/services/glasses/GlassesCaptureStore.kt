package uk.co.mrsheep.halive.services.glasses

import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.io.File
import java.nio.charset.StandardCharsets

/**
 * Lifecycle state for a locally captured Meta glasses photo pair.
 */
@Serializable
enum class CaptureDeliveryStatus {
    CAPTURED,
    DELIVERING,
    DELIVERED,
    FAILED,
    EXPIRED
}

/**
 * Lightweight local metadata persisted per capture inside app-private cache storage
 * (`context.cacheDir/glasses_captures/<captureId>/metadata.json`).
 */
@Serializable
data class GlassesCaptureRecord(
    val captureId: String,
    val status: CaptureDeliveryStatus,
    val caption: String,
    val imageFileName: String,
    val captionFileName: String,
    val retryCount: Int = 0,
    val createdAtMs: Long,
    val expiresAtMs: Long,
    val lastError: String? = null,
    val deliveredAtMs: Long? = null
)

/**
 * App-private temporary capture storage strictly rooted at
 * `<cacheDir>/glasses_captures/<captureId>/`.
 *
 * Never writes to `MediaStore` or public gallery directories.
 */
class GlassesCaptureStore(
    cacheDir: File
) {
    companion object {
        const val CAPTURES_DIR_NAME = "glasses_captures"
        const val METADATA_FILE_NAME = "metadata.json"
        /** Default retry TTL: 24 hours before expired undelivered captures are purged. */
        const val DEFAULT_RETRY_TTL_MS = 24L * 60L * 60L * 1000L
        private val SAFE_ID_REGEX = Regex("^[A-Za-z0-9_-]{1,64}$")

        private val json = Json {
            ignoreUnknownKeys = true
            prettyPrint = false
        }
    }

    val rootDir: File = File(cacheDir, CAPTURES_DIR_NAME)

    fun validateCaptureId(captureId: String) {
        require(SAFE_ID_REGEX.matches(captureId)) {
            "Invalid captureId '$captureId'"
        }
    }

    fun captureDir(captureId: String): File {
        validateCaptureId(captureId)
        val dir = File(rootDir, captureId)
        val canonicalRoot = rootDir.canonicalPath
        val canonicalDir = dir.canonicalPath
        require(canonicalDir.startsWith(canonicalRoot + File.separator)) {
            "Capture path escaped app-private root directory"
        }
        return dir
    }

    fun imageFile(captureId: String): File = File(captureDir(captureId), "$captureId.jpg")

    fun captionFile(captureId: String): File = File(captureDir(captureId), "$captureId.txt")

    fun metadataFile(captureId: String): File = File(captureDir(captureId), METADATA_FILE_NAME)

    /**
     * Saves the compressed JPEG image, UTF-8 caption text, and local metadata record
     * inside `cacheDir/glasses_captures/<captureId>/`.
     */
    @Synchronized
    fun saveProcessedCapture(
        captureId: String,
        jpegBytes: ByteArray,
        caption: String,
        nowMs: Long = System.currentTimeMillis(),
        ttlMs: Long = DEFAULT_RETRY_TTL_MS
    ): GlassesCaptureRecord {
        validateCaptureId(captureId)
        val dir = captureDir(captureId)
        if (!dir.exists() && !dir.mkdirs()) {
            throw IllegalStateException("Failed to create capture directory: ${dir.absolutePath}")
        }

        val imgFile = imageFile(captureId)
        val txtFile = captionFile(captureId)
        writeAtomic(imgFile, jpegBytes)
        writeAtomic(txtFile, caption.toByteArray(StandardCharsets.UTF_8))

        val record = GlassesCaptureRecord(
            captureId = captureId,
            status = CaptureDeliveryStatus.CAPTURED,
            caption = caption,
            imageFileName = imgFile.name,
            captionFileName = txtFile.name,
            retryCount = 0,
            createdAtMs = nowMs,
            expiresAtMs = nowMs + ttlMs
        )
        writeRecordLocked(record)
        return record
    }

    @Synchronized
    fun readRecord(captureId: String): GlassesCaptureRecord? {
        if (!SAFE_ID_REGEX.matches(captureId)) return null
        val file = metadataFile(captureId)
        if (!file.exists()) return null
        return runCatching {
            json.decodeFromString<GlassesCaptureRecord>(file.readText(StandardCharsets.UTF_8))
        }.getOrNull()
    }

    @Synchronized
    fun updateRecord(record: GlassesCaptureRecord) {
        validateCaptureId(record.captureId)
        val dir = captureDir(record.captureId)
        if (!dir.exists()) return
        writeRecordLocked(record)
    }

    @Synchronized
    fun listAllRecords(): List<GlassesCaptureRecord> {
        if (!rootDir.exists()) return emptyList()
        return rootDir.listFiles()
            .orEmpty()
            .filter { it.isDirectory }
            .mapNotNull { readRecord(it.name) }
            .sortedBy { it.createdAtMs }
    }

    @Synchronized
    fun listPendingRecords(nowMs: Long = System.currentTimeMillis()): List<GlassesCaptureRecord> {
        return listAllRecords().filter { rec ->
            rec.status != CaptureDeliveryStatus.DELIVERED &&
                rec.status != CaptureDeliveryStatus.EXPIRED &&
                nowMs < rec.expiresAtMs &&
                imageFile(rec.captureId).exists() &&
                captionFile(rec.captureId).exists()
        }
    }

    @Synchronized
    fun deleteCapture(captureId: String): Boolean {
        if (!SAFE_ID_REGEX.matches(captureId)) return false
        val dir = captureDir(captureId)
        if (!dir.exists()) return false
        return dir.deleteRecursively()
    }

    /**
     * Deletes all capture directories whose retry TTL (`expiresAtMs`) has elapsed.
     * Returns the list of purged `captureId`s.
     */
    @Synchronized
    fun purgeExpired(nowMs: Long = System.currentTimeMillis()): List<String> {
        if (!rootDir.exists()) return emptyList()
        val purged = mutableListOf<String>()
        for (dir in rootDir.listFiles().orEmpty()) {
            if (!dir.isDirectory) continue
            val record = readRecord(dir.name)
            val isExpired = record != null && nowMs >= record.expiresAtMs
            if (isExpired) {
                if (dir.deleteRecursively()) {
                    purged.add(record!!.captureId)
                }
            }
        }
        return purged
    }

    private fun writeRecordLocked(record: GlassesCaptureRecord) {
        val file = metadataFile(record.captureId)
        val encoded = json.encodeToString(record).toByteArray(StandardCharsets.UTF_8)
        writeAtomic(file, encoded)
    }

    private fun writeAtomic(target: File, bytes: ByteArray) {
        val tmp = File(target.parentFile, "${target.name}.tmp")
        tmp.writeBytes(bytes)
        if (!tmp.renameTo(target)) {
            target.writeBytes(bytes)
            tmp.delete()
        }
    }
}
