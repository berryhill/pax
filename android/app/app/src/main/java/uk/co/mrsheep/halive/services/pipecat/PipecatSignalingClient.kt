package uk.co.mrsheep.halive.services.pipecat

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import uk.co.mrsheep.halive.core.LaneConfig
import uk.co.mrsheep.halive.core.SecretRedactor
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import java.io.IOException
import java.util.Base64
import java.util.concurrent.TimeUnit

/**
 * HTTP signaling, discovery, ICE/TURN, context injection, and single-still image client
 * for `pax-pipecat-server` (Lane 2).
 *
 * Signs outgoing requests with Pax v1 Ed25519 headers (`X-Pax-*`) via [PaxRequestSigner]
 * whenever a device signer is supplied, and supports server-minted short-lived signaling
 * bearer tokens for WebRTC offer / trickle ICE / session sideband calls.
 */
class PipecatSignalingClient(
    sharedHttpClient: OkHttpClient,
    private val requestSignerProvider: () -> PaxRequestSigner? = { null }
) {
    private val httpClient: OkHttpClient = sharedHttpClient.newBuilder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(20, TimeUnit.SECONDS)
        .writeTimeout(20, TimeUnit.SECONDS)
        .build()

    private fun buildRequest(
        method: String,
        url: String,
        jsonBody: JSONObject? = null,
        signalingToken: String? = null,
        preferEd25519: Boolean = true
    ): Request {
        val body = jsonBody?.toString()?.toRequestBody(JSON_MEDIA_TYPE)
            ?: if (method.equals("POST", ignoreCase = true)) {
                "".toRequestBody(null)
            } else {
                null
            }
        val builder = Request.Builder()
            .url(url)
            .header("Accept", "application/json")
            .method(method.uppercase(), body)

        if (!signalingToken.isNullOrBlank()) {
            builder.header("Authorization", "Bearer $signalingToken")
        }

        val raw = builder.build()
        val signer = if (preferEd25519) requestSignerProvider() else null
        return signer?.sign(raw) ?: raw
    }

    private suspend fun executeJson(request: Request): JSONObject = withContext(Dispatchers.IO) {
        httpClient.newCall(request).execute().use { response ->
            val rawBody = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                val safeDetail = SecretRedactor.redact(rawBody.take(300))
                throw IOException("HTTP ${response.code} ${response.message}: $safeDetail")
            }
            if (rawBody.isBlank()) JSONObject() else JSONObject(rawBody)
        }
    }

    suspend fun checkHealth(baseUrl: String): Result<PipecatHealthInfo> = runCatching {
        val root = requireValidUrl(baseUrl)
        val json = executeJson(buildRequest("GET", "$root/health", preferEd25519 = false))
        val execPlane = json.optJSONObject("execution_plane")
        PipecatHealthInfo(
            status = json.optString("status", "unknown"),
            lane = json.optString("lane", "lane2-pipecat"),
            serverVersion = json.optString("server_version", "unknown"),
            pipecatVersion = json.optString("pipecat_version", "unknown"),
            defaultProvider = json.optString("default_provider", json.optString("provider", "gemini_live")),
            defaultModel = json.optString("model", ""),
            defaultVoice = json.optString("voice", ""),
            cameraFps = json.optInt("camera_fps", 1),
            authRequired = json.optBoolean("auth_required", false),
            turnEphemeralEnabled = json.optBoolean("turn_ephemeral_enabled", false),
            connectedBridges = execPlane?.optInt("connected_bridges", 0) ?: 0,
            totalBridges = execPlane?.optInt("total_bridges", 0) ?: 0
        )
    }

    suspend fun fetchProviders(baseUrl: String): Result<List<PipecatProviderInfo>> = runCatching {
        val root = requireValidUrl(baseUrl)
        val json = executeJson(buildRequest("GET", "$root/api/v1/providers", preferEd25519 = false))
        parseProviders(json.optJSONArray("providers"))
    }

    /**
     * Authenticates with `POST /api/v1/ice-config` using Ed25519 `X-Pax-*` headers and
     * returns server ICE/STUN + ephemeral Coturn TURN servers plus a short-lived signaling token.
     */
    suspend fun fetchIceConfig(baseUrl: String): Result<PipecatIceConfigResponse> = runCatching {
        val root = requireValidUrl(baseUrl)
        val json = executeJson(
            buildRequest(
                method = "POST",
                url = "$root/api/v1/ice-config",
                preferEd25519 = true
            )
        )
        val servers = parseIceServers(json.optJSONArray("ice_servers"))
        PipecatIceConfigResponse(
            iceServers = servers,
            turnTtlSeconds = json.optInt("turn_ttl_seconds", 600),
            authRequired = json.optBoolean("auth_required", false),
            authenticatedDeviceId = json.optString("authenticated_device_id", "").takeIf { it.isNotBlank() },
            signalingToken = json.optString("signaling_token", "").takeIf { it.isNotBlank() },
            signalingTokenExpiresAt = if (json.has("signaling_token_expires_at")) {
                json.optLong("signaling_token_expires_at")
            } else {
                null
            }
        )
    }

    suspend fun fetchLatestActiveSessionId(
        baseUrl: String,
        signalingToken: String? = null
    ): Result<String?> = runCatching {
        val root = requireValidUrl(baseUrl)
        val json = executeJson(
            buildRequest(
                method = "GET",
                url = "$root/api/v1/sessions",
                signalingToken = signalingToken,
                preferEd25519 = true
            )
        )
        val sessions = json.optJSONArray("sessions") ?: return@runCatching null
        for (i in sessions.length() - 1 downTo 0) {
            val item = sessions.optJSONObject(i) ?: continue
            val endedAt = item.opt("ended_at")
            val isActive = endedAt == null || endedAt == JSONObject.NULL
            val sid = item.optString("session_id", "").trim()
            if (isActive && sid.isNotEmpty()) {
                return@runCatching sid
            }
        }
        null
    }

    suspend fun injectContext(
        baseUrl: String,
        sessionId: String,
        text: String,
        role: String = "developer",
        runLlm: Boolean = true,
        signalingToken: String? = null,
        provenance: Map<String, String>? = null
    ): Result<Boolean> = runCatching {
        val root = requireValidUrl(baseUrl)
        val payload = JSONObject().apply {
            put("text", text)
            put("role", role)
            put("run_llm", runLlm)
            if (!provenance.isNullOrEmpty()) {
                val provObj = JSONObject()
                provenance.forEach { (k, v) -> provObj.put(k, v) }
                put("provenance", provObj)
            }
        }
        val json = executeJson(
            buildRequest(
                method = "POST",
                url = "$root/api/v1/sessions/$sessionId/context",
                jsonBody = payload,
                signalingToken = signalingToken,
                preferEd25519 = true
            )
        )
        json.optBoolean("injected", false)
    }

    suspend fun sendImage(
        baseUrl: String,
        sessionId: String,
        jpegBytes: ByteArray,
        caption: String? = null,
        runLlm: Boolean = true,
        mode: String = "still",
        source: String? = null,
        captureId: String? = null,
        signalingToken: String? = null
    ): Result<Boolean> = runCatching {
        val root = requireValidUrl(baseUrl)
        val encoded = Base64.getEncoder().encodeToString(jpegBytes)
        val payload = JSONObject().apply {
            put("image_base64", encoded)
            put("mime_type", "image/jpeg")
            if (!caption.isNullOrBlank()) put("caption", caption)
            put("run_llm", runLlm)
            put("mode", mode)
            if (!source.isNullOrBlank()) put("source", source)
            if (!captureId.isNullOrBlank()) put("capture_id", captureId)
        }
        val json = executeJson(
            buildRequest(
                method = "POST",
                url = "$root/api/v1/sessions/$sessionId/image",
                jsonBody = payload,
                signalingToken = signalingToken,
                preferEd25519 = true
            )
        )
        json.optBoolean("injected", false)
    }

    suspend fun interruptSpeech(
        baseUrl: String,
        sessionId: String,
        signalingToken: String? = null
    ): Result<Boolean> = runCatching {
        val root = requireValidUrl(baseUrl)
        val json = executeJson(
            buildRequest(
                method = "POST",
                url = "$root/api/v1/sessions/$sessionId/interrupt",
                signalingToken = signalingToken,
                preferEd25519 = true
            )
        )
        json.optBoolean("interrupted", false)
    }

    private fun requireValidUrl(baseUrl: String): String {
        val normalized = LaneConfig.normalizeServerUrl(baseUrl)
        require(LaneConfig.isValidServerUrl(normalized)) {
            "Invalid Pipecat server URL: must start with http:// or https://"
        }
        return normalized
    }

    companion object {
        private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()

        internal fun parseProviders(array: JSONArray?): List<PipecatProviderInfo> {
            if (array == null) return emptyList()
            val list = mutableListOf<PipecatProviderInfo>()
            for (i in 0 until array.length()) {
                val obj = array.optJSONObject(i) ?: continue
                val supportedArr = obj.optJSONArray("supported_models")
                val supportedModels = mutableListOf<String>()
                if (supportedArr != null) {
                    for (m in 0 until supportedArr.length()) {
                        supportedArr.optString(m, "").trim().takeIf { it.isNotEmpty() }?.let(supportedModels::add)
                    }
                }
                val capsObj = obj.optJSONObject("capabilities")
                val capabilities = PipecatProviderCapabilities(
                    supportsVideoStream = capsObj?.optBoolean("supports_video_stream", false) ?: false,
                    supportsSingleImage = capsObj?.optBoolean("supports_single_image", false) ?: false,
                    supportsNativeTools = capsObj?.optBoolean("supports_native_tools", false) ?: false,
                    supportsContextInjection = capsObj?.optBoolean("supports_context_injection", false) ?: false,
                    maxRecommendedFps = capsObj?.optInt("max_recommended_fps", 1) ?: 1
                )
                list.add(
                    PipecatProviderInfo(
                        providerId = obj.optString("provider_id", ""),
                        displayName = obj.optString("display_name", obj.optString("provider_id", "")),
                        configured = obj.optBoolean("configured", false),
                        defaultModel = obj.optString("default_model", ""),
                        defaultVoice = obj.optString("default_voice", ""),
                        supportedModels = supportedModels,
                        capabilities = capabilities
                    )
                )
            }
            return list
        }

        internal fun parseIceServers(array: JSONArray?): List<PipecatIceServerSpec> {
            if (array == null) return emptyList()
            val result = mutableListOf<PipecatIceServerSpec>()
            for (i in 0 until array.length()) {
                val obj = array.optJSONObject(i) ?: continue
                val urls = mutableListOf<String>()
                when (val rawUrls = obj.opt("urls")) {
                    is String -> rawUrls.trim().takeIf { it.isNotEmpty() }?.let(urls::add)
                    is JSONArray -> {
                        for (u in 0 until rawUrls.length()) {
                            rawUrls.optString(u, "").trim().takeIf { it.isNotEmpty() }?.let(urls::add)
                        }
                    }
                }
                if (urls.isNotEmpty()) {
                    result.add(
                        PipecatIceServerSpec(
                            urls = urls,
                            username = obj.optString("username", "").takeIf { it.isNotBlank() },
                            credential = obj.optString("credential", "").takeIf { it.isNotBlank() }
                        )
                    )
                }
            }
            return result
        }
    }
}
