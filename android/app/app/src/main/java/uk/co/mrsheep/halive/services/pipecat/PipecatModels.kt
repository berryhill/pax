package uk.co.mrsheep.halive.services.pipecat

/**
 * Isolated data models for Pax Lane 2 (Pipecat Multi-Model) server APIs and client buffering.
 * Kept strictly separate from Lane 1 (`services/geminidirect`).
 */
data class PipecatHealthInfo(
    val status: String,
    val lane: String,
    val serverVersion: String,
    val pipecatVersion: String,
    val defaultProvider: String,
    val defaultModel: String,
    val defaultVoice: String,
    val cameraFps: Int,
    val authRequired: Boolean,
    val turnEphemeralEnabled: Boolean,
    val connectedBridges: Int,
    val totalBridges: Int
)

data class PipecatProviderCapabilities(
    val supportsVideoStream: Boolean = false,
    val supportsSingleImage: Boolean = false,
    val supportsNativeTools: Boolean = false,
    val supportsContextInjection: Boolean = false,
    val maxRecommendedFps: Int = 1
)

data class PipecatProviderInfo(
    val providerId: String,
    val displayName: String,
    val configured: Boolean,
    val defaultModel: String,
    val defaultVoice: String,
    val supportedModels: List<String>,
    val capabilities: PipecatProviderCapabilities
)

data class PipecatIceServerSpec(
    val urls: List<String>,
    val username: String? = null,
    val credential: String? = null
)

data class PipecatIceConfigResponse(
    val iceServers: List<PipecatIceServerSpec>,
    val turnTtlSeconds: Int,
    val authRequired: Boolean,
    val authenticatedDeviceId: String?,
    val signalingToken: String?,
    val signalingTokenExpiresAt: Long?
)

/**
 * Bounded outbound item buffered during brief WebRTC connection or reconnect transitions.
 */
sealed class PipecatPendingItem {
    data class TextMessage(
        val text: String,
        val isFleetUpdate: Boolean
    ) : PipecatPendingItem()

    data class StillImage(
        val jpegBytes: ByteArray,
        val caption: String?,
        val captureId: String?,
        val source: String
    ) : PipecatPendingItem()
}

/**
 * Bounded FIFO buffer that drops the oldest entry once [maxSize] is exceeded.
 */
class BoundedOutboundQueue<T>(
    private val maxSize: Int = DEFAULT_MAX_SIZE
) {
    private val items = ArrayDeque<T>()

    init {
        require(maxSize > 0) { "maxSize must be positive" }
    }

    @Synchronized
    fun enqueue(item: T): Boolean {
        var dropped = false
        while (items.size >= maxSize) {
            items.removeFirst()
            dropped = true
        }
        items.addLast(item)
        return dropped
    }

    @Synchronized
    fun drainAll(): List<T> {
        val snapshot = items.toList()
        items.clear()
        return snapshot
    }

    @Synchronized
    fun size(): Int = items.size

    @Synchronized
    fun clear() {
        items.clear()
    }

    companion object {
        const val DEFAULT_MAX_SIZE = 32
    }
}
