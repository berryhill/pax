package uk.co.mrsheep.halive.services.bridge

import android.content.Context
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONException
import org.json.JSONObject
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.DeviceIdentity
import uk.co.mrsheep.halive.core.DeviceIdentityStore
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import java.io.IOException
import java.nio.charset.StandardCharsets
import java.util.concurrent.TimeUnit

data class PairCompleteConfirmation(
    val bridgeId: String,
    val deviceId: String,
    val pairedAt: Long,
    val bridgeName: String,
    val bridgeVersion: String,
    val runtimes: List<String>,
    val signature: String
)

data class PairingResult(
    val bridge: FleetConfig.PairedBridge,
    val confirmation: PairCompleteConfirmation,
    val discoveredAgents: List<BridgeAgent> = emptyList(),
    val bootstrapGeminiKeySaved: Boolean = false
)

/**
 * Mutual QR pairing client implementing docs/qr-onboarding-protocol.md §§3–4.
 *
 * Flow:
 * 1. Parse and validate the scanned/pasted `pax://pair?d=...` URI or raw compact JSON.
 * 2. Reject invalid, malformed, identity-mismatched, or expired payloads locally.
 * 3. Sign and send `POST {url}/pair/complete` with the device's persistent Ed25519 key.
 * 4. Verify the bridge's Ed25519 confirmation signature against the QR-scanned `pubkey`
 *    BEFORE persisting anything (MITM / impersonation protection).
 * 5. Persist the paired bridge in encrypted multi-bridge storage, automatically enabling
 *    all returned runtimes (defaulting to AGY + Hermes) and discovering available profiles.
 * 6. Optionally save `bootstrap.gemini_api_key` ONLY when no Gemini API key is already stored.
 */
class BridgePairingClient(
    sharedHttpClient: OkHttpClient,
    private val clockEpochSeconds: () -> Long = { System.currentTimeMillis() / 1000L },
    private val nonceGenerator: () -> String = PaxRequestSigner::generateNonce
) {
    private val client: OkHttpClient = sharedHttpClient.newBuilder()
        .followRedirects(false)
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .writeTimeout(15, TimeUnit.SECONDS)
        .build()

    private val jsonMediaType = "application/json; charset=utf-8".toMediaType()

    /**
     * Parses a QR URI or raw compact JSON pairing payload and enforces local pre-flight checks,
     * including expiration against [clockEpochSeconds].
     */
    fun parseAndValidatePayload(raw: String): PaxAuthProtocol.PairingPayload {
        val payload = PaxAuthProtocol.decodePairingUri(raw)
        val now = clockEpochSeconds()
        if (payload.exp <= now) {
            throw PaxAuthProtocol.ProtocolException(
                PaxAuthProtocol.ErrorCode.PAIRING_TOKEN_EXPIRED,
                "Pairing QR code has expired. Generate a fresh QR code on the bridge."
            )
        }
        return payload
    }

    /**
     * Builds the signed JSON body for `POST /pair/complete`.
     */
    fun buildPairCompleteRequestJson(
        payload: PaxAuthProtocol.PairingPayload,
        identity: DeviceIdentity,
        timestampSeconds: Long = clockEpochSeconds(),
        nonce: String = nonceGenerator()
    ): String {
        val canonical = PaxAuthProtocol.canonicalPairRequest(
            deviceId = identity.deviceId,
            deviceName = identity.deviceName,
            pubkey = identity.publicKeyB64Url,
            token = payload.token,
            timestamp = timestampSeconds,
            nonce = nonce
        )
        val signature = PaxAuthProtocol.ed25519Sign(
            seedBytes = identity.seedBytes,
            message = canonical.toByteArray(StandardCharsets.UTF_8)
        )
        return JSONObject()
            .put("v", PaxAuthProtocol.PROTOCOL_VERSION)
            .put("device_id", identity.deviceId)
            .put("device_name", identity.deviceName)
            .put("pubkey", identity.publicKeyB64Url)
            .put("token", payload.token)
            .put("timestamp", timestampSeconds)
            .put("nonce", nonce)
            .put("client_type", PaxAuthProtocol.DEFAULT_CLIENT_TYPE)
            .put("signature", signature)
            .toString()
    }

    /**
     * Parses and cryptographically verifies the bridge's `POST /pair/complete` response
     * against the QR-scanned public key and expected device/bridge IDs.
     */
    fun verifyPairCompleteResponse(
        payload: PaxAuthProtocol.PairingPayload,
        expectedDeviceId: String,
        responseBody: String
    ): PairCompleteConfirmation {
        val obj = try {
            JSONObject(responseBody)
        } catch (e: JSONException) {
            throw PaxAuthProtocol.ProtocolException(
                PaxAuthProtocol.ErrorCode.MALFORMED_PAYLOAD,
                "Invalid JSON in pairing confirmation response: ${e.message}"
            )
        }

        val versionAny = obj.opt("v")
        if (versionAny !is Number || versionAny is Double || versionAny is Float) {
            throw PaxAuthProtocol.ProtocolException(
                PaxAuthProtocol.ErrorCode.MALFORMED_PAYLOAD,
                "Pairing response 'v' must be an integer."
            )
        }
        val version = versionAny.toInt()
        if (version != PaxAuthProtocol.PROTOCOL_VERSION) {
            throw PaxAuthProtocol.ProtocolException(
                PaxAuthProtocol.ErrorCode.UNSUPPORTED_VERSION,
                "Unsupported pairing response version: $version."
            )
        }

        val bridgeId = obj.optString("bridge_id", "")
        val deviceId = obj.optString("device_id", "")
        val pairedAtAny = obj.opt("paired_at")
        if (pairedAtAny !is Number || pairedAtAny is Double || pairedAtAny is Float) {
            throw PaxAuthProtocol.ProtocolException(
                PaxAuthProtocol.ErrorCode.MALFORMED_PAYLOAD,
                "Pairing response 'paired_at' must be an integer."
            )
        }
        val pairedAt = pairedAtAny.toLong()
        val bridgeName = obj.optString("bridge_name", "")
        val bridgeVersion = obj.optString("bridge_version", "")
        val signature = obj.optString("signature", "")
        val runtimesArr = obj.optJSONArray("runtimes")
            ?: throw PaxAuthProtocol.ProtocolException(
                PaxAuthProtocol.ErrorCode.MALFORMED_PAYLOAD,
                "Pairing response missing 'runtimes' array."
            )
        val runtimes = List(runtimesArr.length()) { idx -> runtimesArr.getString(idx) }

        if (bridgeId != payload.bridgeId || deviceId != expectedDeviceId) {
            throw PaxAuthProtocol.ProtocolException(
                PaxAuthProtocol.ErrorCode.BRIDGE_IDENTITY_MISMATCH,
                "Bridge confirmation identity mismatch (expected bridge=${payload.bridgeId}, device=$expectedDeviceId)."
            )
        }

        val canonical = PaxAuthProtocol.canonicalPairResponse(
            bridgeId = bridgeId,
            deviceId = deviceId,
            pairedAt = pairedAt,
            bridgeName = bridgeName,
            bridgeVersion = bridgeVersion,
            runtimes = runtimes
        )
        val qrPubkeyBytes = PaxAuthProtocol.b64UrlDecode(payload.pubkey)
        val valid = PaxAuthProtocol.ed25519Verify(
            pubkeyBytes = qrPubkeyBytes,
            message = canonical.toByteArray(StandardCharsets.UTF_8),
            signatureB64Url = signature
        )
        if (!valid) {
            throw PaxAuthProtocol.ProtocolException(
                PaxAuthProtocol.ErrorCode.BRIDGE_IDENTITY_MISMATCH,
                "Bridge confirmation Ed25519 signature did not match QR public key."
            )
        }

        return PairCompleteConfirmation(
            bridgeId = bridgeId,
            deviceId = deviceId,
            pairedAt = pairedAt,
            bridgeName = bridgeName,
            bridgeVersion = bridgeVersion,
            runtimes = runtimes,
            signature = signature
        )
    }

    /**
     * Full end-to-end mutual pairing flow backed by Android encrypted storage (`DeviceIdentityStore`,
     * `FleetConfig`, `GeminiConfig`, and `HAGeminiApp`).
     */
    suspend fun pairWithPayload(
        context: Context,
        rawPayload: String,
        setActive: Boolean = true,
        discoverProfiles: Boolean = true
    ): Result<PairingResult> {
        val appContext = context.applicationContext
        val identity = DeviceIdentityStore.getOrCreate(appContext)
        return pair(
            rawPayload = rawPayload,
            identity = identity,
            setActive = setActive,
            discoverProfiles = discoverProfiles,
            saveBridge = { bridge, activate ->
                val saved = FleetConfig.upsertPairedBridge(appContext, bridge, setActive = activate)
                (appContext as? HAGeminiApp)?.reloadFleetConfig()
                saved
            },
            saveBootstrapGeminiKey = { key ->
                GeminiConfig.saveBootstrapApiKeyIfUnset(appContext, key)
            },
            discoverAgents = { bridge, signer ->
                val bridgeClient = FleetBridgeClient(
                    sharedHttpClient = client,
                    baseUrlProvider = { bridge.url },
                    bearerTokenProvider = { null },
                    requestSignerProvider = { signer }
                )
                bridgeClient.listAgents().getOrDefault(emptyList())
            }
        )
    }

    /**
     * Testable core pairing routine with injected persistence and agent-discovery hooks.
     */
    internal suspend fun pair(
        rawPayload: String,
        identity: DeviceIdentity,
        setActive: Boolean = true,
        discoverProfiles: Boolean = true,
        saveBridge: (FleetConfig.PairedBridge, Boolean) -> FleetConfig.PairedBridge,
        saveBootstrapGeminiKey: (String?) -> Boolean,
        discoverAgents: suspend (FleetConfig.PairedBridge, PaxRequestSigner) -> List<BridgeAgent> = { _, _ -> emptyList() }
    ): Result<PairingResult> = withContext(Dispatchers.IO) {
        runCatching {
            // 1. Parse & pre-flight validate QR payload (including expiration & bridge_id fingerprint)
            val payload = parseAndValidatePayload(rawPayload)

            // 2. Build signed registration request (no X-Pax-* headers on /pair/complete)
            val requestBodyJson = buildPairCompleteRequestJson(payload, identity)
            val request = Request.Builder()
                .url("${payload.url}/pair/complete")
                .header("Content-Type", "application/json")
                .post(requestBodyJson.toRequestBody(jsonMediaType))
                .build()

            // 3. Execute POST /pair/complete
            val responseBody = client.newCall(request).execute().use { response ->
                val body = response.body?.string().orEmpty()
                if (!response.isSuccessful) {
                    throw parseBridgeError(response.code, body)
                }
                body
            }

            // 4. Verify bridge Ed25519 confirmation signature against QR pubkey BEFORE persisting
            val confirmation = verifyPairCompleteResponse(
                payload = payload,
                expectedDeviceId = identity.deviceId,
                responseBody = responseBody
            )

            // 5. Default to onboarding both AGY and Hermes runtimes and all discovered profiles
            val effectiveRuntimes = confirmation.runtimes
                .map { it.trim() }
                .filter { it.isNotEmpty() }
                .distinct()
                .ifEmpty { FleetConfig.DEFAULT_RUNTIMES }

            val initialBridge = FleetConfig.PairedBridge(
                bridgeId = confirmation.bridgeId,
                name = confirmation.bridgeName.ifBlank { payload.name },
                url = payload.url,
                bridgePubkey = payload.pubkey,
                pairedAt = confirmation.pairedAt,
                runtimes = effectiveRuntimes,
                enabledRuntimes = effectiveRuntimes,
                bridgeVersion = confirmation.bridgeVersion
            )

            // Best-effort profile/agent discovery on the newly paired bridge using Ed25519 signing
            val discoveredAgents = if (discoverProfiles) {
                val signer = PaxRequestSigner(
                    deviceId = identity.deviceId,
                    seedBytes = identity.seedBytes,
                    clockEpochSeconds = clockEpochSeconds,
                    nonceGenerator = nonceGenerator
                )
                runCatching { discoverAgents(initialBridge, signer) }.getOrDefault(emptyList())
            } else {
                emptyList()
            }

            val discoveredProfileNames = discoveredAgents
                .flatMap { agent ->
                    listOfNotNull(
                        agent.profile?.takeIf { it.isNotBlank() },
                        agent.name.takeIf { it.isNotBlank() }
                    )
                }
                .distinct()

            val finalBridge = saveBridge(
                initialBridge.copy(discoveredProfiles = discoveredProfileNames),
                setActive
            )

            // 6. Optional initial-bootstrap Gemini API key (never overwrites an existing stored key)
            val bootstrapKey = payload.bootstrap?.get("gemini_api_key")
            val bootstrapSaved = saveBootstrapGeminiKey(bootstrapKey)

            PairingResult(
                bridge = finalBridge,
                confirmation = confirmation,
                discoveredAgents = discoveredAgents,
                bootstrapGeminiKeySaved = bootstrapSaved
            )
        }
    }

    private fun parseBridgeError(httpCode: Int, responseBody: String): Exception {
        try {
            val root = JSONObject(responseBody)
            val errObj = root.optJSONObject("error")
            if (errObj != null) {
                val code = errObj.optString("code", "").trim()
                val message = errObj.optString("message", "").trim()
                if (code.isNotEmpty()) {
                    return PaxAuthProtocol.ProtocolException(
                        code = code,
                        message = message.ifEmpty { "Bridge pairing error ($code, HTTP $httpCode)" }
                    )
                }
            }
        } catch (_: Exception) {
            // Fall through to generic IOException
        }
        return IOException("Bridge pairing failed (HTTP $httpCode): ${responseBody.take(300)}")
    }
}
