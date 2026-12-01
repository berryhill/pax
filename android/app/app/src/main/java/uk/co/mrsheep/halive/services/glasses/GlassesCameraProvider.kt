package uk.co.mrsheep.halive.services.glasses

/**
 * Structured pre-flight and runtime error codes for Meta glasses still capture.
 */
enum class GlassesCaptureErrorCode {
    BLUETOOTH_PERMISSION_DENIED,
    CAMERA_PERMISSION_DENIED,
    GLASSES_NOT_PAIRED,
    GLASSES_DISCONNECTED,
    SDK_UNAVAILABLE,
    CAPTURE_FAILED
}

/**
 * Result of requesting a single still photo from paired Meta glasses.
 */
sealed class GlassesCaptureResult {
    data class Success(
        val rawJpegBytes: ByteArray,
        val width: Int? = null,
        val height: Int? = null,
        val rotationDegrees: Int = 0,
        val deviceName: String? = null
    ) : GlassesCaptureResult() {
        override fun equals(other: Any?): Boolean {
            if (this === other) return true
            if (other !is Success) return false
            return rawJpegBytes.contentEquals(other.rawJpegBytes) &&
                width == other.width &&
                height == other.height &&
                rotationDegrees == other.rotationDegrees &&
                deviceName == other.deviceName
        }

        override fun hashCode(): Int {
            var result = rawJpegBytes.contentHashCode()
            result = 31 * result + (width ?: 0)
            result = 31 * result + (height ?: 0)
            result = 31 * result + rotationDegrees
            result = 31 * result + (deviceName?.hashCode() ?: 0)
            return result
        }
    }

    data class Failure(
        val code: GlassesCaptureErrorCode,
        val message: String,
        val recoveryInstruction: String
    ) : GlassesCaptureResult()
}

/**
 * Represents a paired Meta glasses Bluetooth device discovered on the Pixel.
 */
data class PairedGlassesDevice(
    val name: String,
    val address: String,
    val isConnected: Boolean
)

/**
 * Environment pre-flight checker abstracted for clean JVM unit testing.
 */
interface GlassesEnvironmentChecker {
    fun hasBluetoothPermission(): Boolean
    fun hasCameraPermission(): Boolean
    fun findMetaGlassesDevice(): PairedGlassesDevice?
}

/**
 * Abstraction for single-still capture from paired smart glasses.
 *
 * Designed for single-still MVI (#46) and cleanly extensible to a future
 * [uk.co.mrsheep.halive.services.camera.VideoSource] / [uk.co.mrsheep.halive.services.camera.VideoSourceType]
 * integration if continuous video streaming is added later.
 */
interface GlassesCameraProvider {
    /**
     * Runs pre-flight checks (permissions + paired/connected glasses).
     * Returns null if ready to capture, or a structured [GlassesCaptureResult.Failure]
     * with a clear recovery instruction. Must never write files to disk.
     */
    suspend fun checkReadiness(): GlassesCaptureResult.Failure?

    /**
     * Captures a single still JPEG frame from the glasses.
     * Must enforce [checkReadiness] before requesting a snapshot and write
     * no files to disk on failure.
     */
    suspend fun captureStill(): GlassesCaptureResult
}
