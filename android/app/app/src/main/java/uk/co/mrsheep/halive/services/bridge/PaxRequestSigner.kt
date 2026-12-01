package uk.co.mrsheep.halive.services.bridge

import okhttp3.Interceptor
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okio.Buffer
import java.nio.charset.StandardCharsets
import java.security.SecureRandom

/**
 * Signs outgoing HTTP REST and MCP SSE/JSON-RPC requests with Pax v1 Ed25519 headers:
 * - X-Pax-Device-Id
 * - X-Pax-Timestamp
 * - X-Pax-Nonce
 * - X-Pax-Signature
 *
 * Implements docs/qr-onboarding-protocol.md §5.
 */
class PaxRequestSigner(
    val deviceId: String,
    seedBytes: ByteArray,
    private val clockEpochSeconds: () -> Long = { System.currentTimeMillis() / 1000L },
    private val nonceGenerator: () -> String = ::generateNonce
) {
    private val seed: ByteArray = seedBytes.copyOf()

    init {
        PaxAuthProtocol.validateDeviceId(deviceId)
        require(seed.size == 32) { "Ed25519 private seed must be exactly 32 bytes." }
    }

    /**
     * Returns a copy of [request] carrying valid `X-Pax-*` Ed25519 signature headers.
     * Buffers any non-null request body once so the exact transmitted bytes are hashed.
     */
    fun sign(request: Request): Request {
        val rawBody = request.body
        val bodyBytes: ByteArray?
        val rebuiltBody = if (rawBody != null) {
            val buffer = Buffer()
            rawBody.writeTo(buffer)
            bodyBytes = buffer.readByteArray()
            bodyBytes.toRequestBody(rawBody.contentType())
        } else {
            bodyBytes = null
            null
        }

        val pathAndQuery = PaxAuthProtocol.normalizePathAndQuery(
            path = request.url.encodedPath,
            query = request.url.encodedQuery
        )
        val timestamp = clockEpochSeconds().toString()
        val nonce = nonceGenerator()
        val bodySha256 = PaxAuthProtocol.bodySha256Hex(bodyBytes)

        val canonical = PaxAuthProtocol.canonicalHttpRequest(
            method = request.method,
            pathAndQuery = pathAndQuery,
            deviceId = deviceId,
            timestamp = timestamp,
            nonce = nonce,
            bodySha256 = bodySha256
        )
        val signature = PaxAuthProtocol.ed25519Sign(
            seedBytes = seed,
            message = canonical.toByteArray(StandardCharsets.UTF_8)
        )

        val builder = request.newBuilder()
            .header(PaxAuthProtocol.HEADER_DEVICE_ID, deviceId)
            .header(PaxAuthProtocol.HEADER_TIMESTAMP, timestamp)
            .header(PaxAuthProtocol.HEADER_NONCE, nonce)
            .header(PaxAuthProtocol.HEADER_SIGNATURE, signature)

        if (rebuiltBody != null) {
            builder.method(request.method, rebuiltBody)
        }

        return builder.build()
    }

    /**
     * OkHttp [Interceptor] that signs every request passing through the chain.
     */
    fun asInterceptor(): Interceptor = Interceptor { chain ->
        chain.proceed(sign(chain.request()))
    }

    companion object {
        private val secureRandom = SecureRandom()

        fun generateNonce(): String {
            val bytes = ByteArray(16)
            secureRandom.nextBytes(bytes)
            return PaxAuthProtocol.b64UrlEncode(bytes)
        }
    }
}
