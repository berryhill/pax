package uk.co.mrsheep.halive.services.bridge

import com.google.crypto.tink.subtle.Ed25519Sign
import com.google.crypto.tink.subtle.Ed25519Verify
import org.json.JSONException
import org.json.JSONObject
import java.net.URI
import java.net.URLDecoder
import java.nio.charset.StandardCharsets
import java.security.GeneralSecurityException
import java.security.MessageDigest
import java.util.Base64

/**
 * Canonical protocol contract for Pax Secure QR Onboarding & Ed25519 Mutual Authentication (v1).
 *
 * Specification: docs/qr-onboarding-protocol.md
 * Golden test vectors: docs/test-vectors/qr-onboarding-v1.json
 */
object PaxAuthProtocol {
    const val PROTOCOL_VERSION = 1

    const val HEADER_DEVICE_ID = "X-Pax-Device-Id"
    const val HEADER_TIMESTAMP = "X-Pax-Timestamp"
    const val HEADER_NONCE = "X-Pax-Nonce"
    const val HEADER_SIGNATURE = "X-Pax-Signature"

    const val MAX_TIMESTAMP_SKEW_SECONDS = 60L
    const val NONCE_REPLAY_TTL_SECONDS = 180L
    const val DEFAULT_PAIRING_TTL_SECONDS = 300L

    const val EMPTY_BODY_SHA256 =
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    const val PAIR_URI_SCHEME = "pax"
    const val PAIR_URI_HOST = "pair"
    const val PAIR_URI_PREFIX = "pax://pair?d="

    const val DOMAIN_PAIR_REQUEST = "pax-pair-request-v1"
    const val DOMAIN_PAIR_RESPONSE = "pax-pair-response-v1"
    const val DOMAIN_HTTP_REQUEST = "pax-http-v1"

    const val DEFAULT_CLIENT_TYPE = "android"

    private val DEVICE_ID_REGEX = Regex("^[A-Za-z0-9._-]{4,64}$")
    private val NONCE_REGEX = Regex("^[A-Za-z0-9._-]{16,64}$")
    private val B64URL_REGEX = Regex("^[A-Za-z0-9_-]+$")

    object ErrorCode {
        const val UNSUPPORTED_VERSION = "UNSUPPORTED_VERSION"
        const val MALFORMED_PAYLOAD = "MALFORMED_PAYLOAD"
        const val AUTH_HEADERS_MISSING = "AUTH_HEADERS_MISSING"
        const val PAIRING_TOKEN_UNKNOWN = "PAIRING_TOKEN_UNKNOWN"
        const val PAIRING_TOKEN_EXPIRED = "PAIRING_TOKEN_EXPIRED"
        const val PAIRING_TOKEN_USED = "PAIRING_TOKEN_USED"
        const val UNKNOWN_DEVICE = "UNKNOWN_DEVICE"
        const val DEVICE_REVOKED = "DEVICE_REVOKED"
        const val CLOCK_SKEW = "CLOCK_SKEW"
        const val NONCE_REPLAYED = "NONCE_REPLAYED"
        const val INVALID_SIGNATURE = "INVALID_SIGNATURE"
        const val BRIDGE_IDENTITY_MISMATCH = "BRIDGE_IDENTITY_MISMATCH"
    }

    class ProtocolException(
        val code: String,
        override val message: String
    ) : IllegalArgumentException(message)

    data class KeyPairBytes(
        val seed: ByteArray,
        val publicKey: ByteArray
    ) {
        override fun equals(other: Any?): Boolean {
            if (this === other) return true
            if (other !is KeyPairBytes) return false
            return seed.contentEquals(other.seed) && publicKey.contentEquals(other.publicKey)
        }

        override fun hashCode(): Int {
            return 31 * seed.contentHashCode() + publicKey.contentHashCode()
        }
    }

    data class PairingPayload(
        val v: Int,
        val bridgeId: String,
        val name: String,
        val url: String,
        val pubkey: String,
        val token: String,
        val exp: Long,
        val bootstrap: Map<String, String>? = null
    )

    fun b64UrlEncode(data: ByteArray): String {
        return Base64.getUrlEncoder().withoutPadding().encodeToString(data)
    }

    fun b64UrlDecode(encoded: String): ByteArray {
        if (encoded.isEmpty() || encoded.contains('=') || !B64URL_REGEX.matches(encoded)) {
            throw ProtocolException(
                ErrorCode.MALFORMED_PAYLOAD,
                "Expected non-empty unpadded base64url string."
            )
        }
        if (encoded.length % 4 == 1) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Invalid base64url length.")
        }
        return try {
            Base64.getUrlDecoder().decode(encoded)
        } catch (e: IllegalArgumentException) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Invalid base64url encoding: ${e.message}")
        }
    }

    fun sha256Hex(data: ByteArray): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(data)
        val sb = StringBuilder(digest.size * 2)
        for (b in digest) {
            sb.append(String.format("%02x", b.toInt() and 0xff))
        }
        return sb.toString()
    }

    fun bodySha256Hex(body: ByteArray?): String {
        if (body == null || body.isEmpty()) return EMPTY_BODY_SHA256
        return sha256Hex(body)
    }

    fun tokenSha256Hex(token: String): String {
        return sha256Hex(token.toByteArray(StandardCharsets.UTF_8))
    }

    fun deriveBridgeId(pubkeyBytes: ByteArray): String {
        if (pubkeyBytes.size != 32) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Ed25519 public key must be exactly 32 bytes.")
        }
        return "brg_${sha256Hex(pubkeyBytes).substring(0, 16)}"
    }

    fun deriveDeviceId(pubkeyBytes: ByteArray): String {
        if (pubkeyBytes.size != 32) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Ed25519 public key must be exactly 32 bytes.")
        }
        return "dev_${sha256Hex(pubkeyBytes).substring(0, 16)}"
    }

    fun ed25519KeyPairFromSeed(seedBytes: ByteArray): KeyPairBytes {
        if (seedBytes.size != 32) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Ed25519 private seed must be exactly 32 bytes.")
        }
        val kp = Ed25519Sign.KeyPair.newKeyPairFromSeed(seedBytes)
        return KeyPairBytes(seed = kp.privateKey, publicKey = kp.publicKey)
    }

    fun ed25519Sign(seedBytes: ByteArray, message: ByteArray): String {
        if (seedBytes.size != 32) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Ed25519 private seed must be exactly 32 bytes.")
        }
        val signer = Ed25519Sign(seedBytes)
        return b64UrlEncode(signer.sign(message))
    }

    fun ed25519Verify(pubkeyBytes: ByteArray, message: ByteArray, signatureB64Url: String): Boolean {
        if (pubkeyBytes.size != 32) return false
        val sigBytes = try {
            b64UrlDecode(signatureB64Url)
        } catch (_: ProtocolException) {
            return false
        }
        if (sigBytes.size != 64) return false
        return try {
            Ed25519Verify(pubkeyBytes).verify(sigBytes, message)
            true
        } catch (_: GeneralSecurityException) {
            false
        }
    }

    private fun validateSingleLine(value: String, fieldName: String, maxLen: Int? = null): String {
        if (value.isEmpty()) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "$fieldName must be a non-empty string.")
        }
        if (value.contains('\n') || value.contains('\r')) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "$fieldName must not contain CR or LF.")
        }
        if (maxLen != null && value.length > maxLen) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "$fieldName exceeds maximum length of $maxLen.")
        }
        return value
    }

    fun validateDeviceId(deviceId: String): String {
        if (!DEVICE_ID_REGEX.matches(deviceId)) {
            throw ProtocolException(
                ErrorCode.MALFORMED_PAYLOAD,
                "device_id must be 4-64 ASCII characters matching [A-Za-z0-9._-]."
            )
        }
        return deviceId
    }

    fun validateNonce(nonce: String): String {
        if (!NONCE_REGEX.matches(nonce)) {
            throw ProtocolException(
                ErrorCode.MALFORMED_PAYLOAD,
                "nonce must be 16-64 ASCII characters matching [A-Za-z0-9._-]."
            )
        }
        return nonce
    }

    fun normalizePathAndQuery(path: String, query: String? = null): String {
        val normalizedPath = when {
            path.isEmpty() -> "/"
            path.startsWith("/") -> path
            else -> "/$path"
        }
        return if (!query.isNullOrEmpty()) "$normalizedPath?$query" else normalizedPath
    }

    fun encodePairingPayloadJson(payload: PairingPayload): String {
        val obj = JSONObject()
        obj.put("v", payload.v)
        obj.put("bridge_id", payload.bridgeId)
        obj.put("name", payload.name)
        obj.put("url", payload.url)
        obj.put("pubkey", payload.pubkey)
        obj.put("token", payload.token)
        obj.put("exp", payload.exp)
        if (payload.bootstrap != null) {
            val bootObj = JSONObject()
            for ((k, v) in payload.bootstrap) {
                bootObj.put(k, v)
            }
            obj.put("bootstrap", bootObj)
        }
        return obj.toString()
    }

    fun encodePairingUri(payload: PairingPayload): String {
        val jsonBytes = encodePairingPayloadJson(payload).toByteArray(StandardCharsets.UTF_8)
        return "$PAIR_URI_PREFIX${b64UrlEncode(jsonBytes)}"
    }

    fun decodePairingUri(raw: String): PairingPayload {
        val text = raw.trim()
        if (text.isEmpty()) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Pairing payload is empty.")
        }

        val jsonStr = if (text.startsWith("{")) {
            text
        } else {
            val uri = try {
                URI(text)
            } catch (e: Exception) {
                throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Invalid pairing URI: ${e.message}")
            }
            if (uri.scheme != PAIR_URI_SCHEME || uri.host != PAIR_URI_HOST) {
                throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Invalid pairing URI scheme or host.")
            }
            val rawQuery = uri.rawQuery
                ?: throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Pairing URI missing query.")
            val dValues = rawQuery.split('&').mapNotNull { part ->
                val idx = part.indexOf('=')
                if (idx <= 0) null else {
                    val key = part.substring(0, idx)
                    val value = part.substring(idx + 1)
                    if (key == "d" && value.isNotEmpty()) URLDecoder.decode(value, "UTF-8") else null
                }
            }
            if (dValues.size != 1) {
                throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Pairing URI missing 'd' parameter.")
            }
            String(b64UrlDecode(dValues[0]), StandardCharsets.UTF_8)
        }

        val obj = try {
            JSONObject(jsonStr)
        } catch (e: JSONException) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Invalid JSON in pairing payload: ${e.message}")
        }

        val versionAny = obj.opt("v")
        if (versionAny !is Number || versionAny is Double || versionAny is Float) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Pairing payload 'v' must be an integer.")
        }
        val version = versionAny.toInt()
        if (version != PROTOCOL_VERSION) {
            throw ProtocolException(
                ErrorCode.UNSUPPORTED_VERSION,
                "Unsupported pairing protocol version: $version."
            )
        }

        val bridgeId = validateSingleLine(obj.optString("bridge_id", ""), "bridge_id", maxLen = 64)
        val name = validateSingleLine(obj.optString("name", ""), "name", maxLen = 64)
        val url = validateSingleLine(obj.optString("url", ""), "url", maxLen = 512)
        val pubkey = validateSingleLine(obj.optString("pubkey", ""), "pubkey", maxLen = 64)
        val token = validateSingleLine(obj.optString("token", ""), "token", maxLen = 128)

        val expAny = obj.opt("exp")
        if (expAny !is Number || expAny is Double || expAny is Float) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Pairing payload 'exp' must be a positive integer.")
        }
        val exp = expAny.toLong()
        if (exp <= 0L) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Pairing payload 'exp' must be a positive integer.")
        }

        val parsedUrl = try {
            URI(url)
        } catch (e: Exception) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Invalid pairing URL: ${e.message}")
        }
        if ((parsedUrl.scheme != "http" && parsedUrl.scheme != "https") || parsedUrl.host.isNullOrEmpty()) {
            throw ProtocolException(
                ErrorCode.MALFORMED_PAYLOAD,
                "Pairing URL must be an http:// or https:// URL with a host."
            )
        }
        if (!parsedUrl.rawQuery.isNullOrEmpty() || !parsedUrl.rawFragment.isNullOrEmpty()) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Pairing URL must not contain query or fragment.")
        }
        if (url.endsWith("/")) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Pairing URL must not end with a trailing slash.")
        }

        val pubkeyBytes = b64UrlDecode(pubkey)
        if (pubkeyBytes.size != 32) {
            throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Bridge public key must decode to 32 bytes.")
        }
        val expectedBridgeId = deriveBridgeId(pubkeyBytes)
        if (bridgeId != expectedBridgeId) {
            throw ProtocolException(
                ErrorCode.BRIDGE_IDENTITY_MISMATCH,
                "bridge_id '$bridgeId' does not match derived pubkey fingerprint '$expectedBridgeId'."
            )
        }

        val bootstrap: Map<String, String>? = if (obj.has("bootstrap") && !obj.isNull("bootstrap")) {
            val bootObj = obj.optJSONObject("bootstrap")
                ?: throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "Optional 'bootstrap' field must be a JSON object.")
            val map = LinkedHashMap<String, String>()
            val keys = bootObj.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                map[k] = bootObj.optString(k, "")
            }
            map
        } else {
            null
        }

        return PairingPayload(
            v = version,
            bridgeId = bridgeId,
            name = name,
            url = url,
            pubkey = pubkey,
            token = token,
            exp = exp,
            bootstrap = bootstrap
        )
    }

    fun canonicalPairRequest(
        deviceId: String,
        deviceName: String,
        pubkey: String,
        token: String,
        timestamp: Long,
        nonce: String
    ): String {
        validateDeviceId(deviceId)
        validateSingleLine(deviceName, "device_name", maxLen = 64)
        validateSingleLine(pubkey, "pubkey", maxLen = 64)
        validateSingleLine(token, "token", maxLen = 128)
        validateNonce(nonce)
        return listOf(
            DOMAIN_PAIR_REQUEST,
            deviceId,
            deviceName,
            pubkey,
            token,
            timestamp.toString(),
            nonce
        ).joinToString("\n")
    }

    fun canonicalPairResponse(
        bridgeId: String,
        deviceId: String,
        pairedAt: Long,
        bridgeName: String,
        bridgeVersion: String,
        runtimes: List<String>
    ): String {
        validateSingleLine(bridgeId, "bridge_id", maxLen = 64)
        validateDeviceId(deviceId)
        validateSingleLine(bridgeName, "bridge_name", maxLen = 64)
        validateSingleLine(bridgeVersion, "bridge_version", maxLen = 64)
        for (rt in runtimes) {
            validateSingleLine(rt, "runtime", maxLen = 32)
            if (rt.contains(',')) {
                throw ProtocolException(ErrorCode.MALFORMED_PAYLOAD, "runtime names must not contain commas.")
            }
        }
        val runtimesCsv = runtimes.sorted().joinToString(",")
        return listOf(
            DOMAIN_PAIR_RESPONSE,
            bridgeId,
            deviceId,
            pairedAt.toString(),
            bridgeName,
            bridgeVersion,
            runtimesCsv
        ).joinToString("\n")
    }

    fun canonicalHttpRequest(
        method: String,
        pathAndQuery: String,
        deviceId: String,
        timestamp: String,
        nonce: String,
        bodySha256: String
    ): String {
        val upperMethod = validateSingleLine(method, "method", maxLen = 16).uppercase()
        validateSingleLine(pathAndQuery, "path_and_query", maxLen = 4096)
        validateDeviceId(deviceId)
        validateSingleLine(timestamp, "timestamp", maxLen = 32)
        validateNonce(nonce)
        validateSingleLine(bodySha256, "body_sha256", maxLen = 64)
        return listOf(
            DOMAIN_HTTP_REQUEST,
            upperMethod,
            pathAndQuery,
            deviceId,
            timestamp,
            nonce,
            bodySha256.lowercase()
        ).joinToString("\n")
    }
}
