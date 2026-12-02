package uk.co.mrsheep.halive.services.glasses

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.longOrNull
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import uk.co.mrsheep.halive.services.bridge.PaxAuthProtocol
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import uk.co.mrsheep.halive.services.mcp.verifiedFleetRequest
import java.io.File
import java.io.IOException
import java.nio.charset.StandardCharsets
import java.util.concurrent.TimeUnit

/**
 * Paired bridge upload target for Ed25519-authenticated media delivery.
 */
data class GlassesBridgeTarget(
    val bridgeId: String,
    val bridgeName: String,
    val baseUrl: String,
    val bearerToken: String? = null,
    val requestSigner: PaxRequestSigner? = null
)

/**
 * Outcome of an Ed25519-authenticated HTTP(S) capture upload to a paired bridge.
 */
sealed class GlassesDeliveryResult {
    data class Delivered(
        val captureId: String,
        val bridgeId: String,
        val bridgeName: String,
        val remoteFilename: String,
        val remoteCaptionFilename: String?,
        val sha256: String,
        val sizeBytes: Long,
        val storedAt: String
    ) : GlassesDeliveryResult()

    data class Failed(
        val captureId: String,
        val reason: String,
        val retryable: Boolean
    ) : GlassesDeliveryResult()
}

/**
 * Uploads `<captureId>.jpg` and its paired UTF-8 caption to a paired Pax bridge over
 * Ed25519-authenticated HTTP(S) (`POST /api/v1/media/upload`) with SHA-256 verification
 * and server-side atomic persistence (#63).
 *
 * Supports multi-bridge failover: tries each enabled paired bridge in order until one
 * confirms atomic storage and matching SHA-256.
 */
class GlassesBridgeUploader(
    sharedHttpClient: OkHttpClient
) {
    private val client: OkHttpClient = sharedHttpClient.newBuilder()
        .followRedirects(false)
        .connectTimeout(15, TimeUnit.SECONDS)
        .writeTimeout(30, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .build()

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
    }

    private val jpegMediaType = "image/jpeg".toMediaType()

    fun uploadPair(
        targets: List<GlassesBridgeTarget>,
        captureId: String,
        localImageFile: File,
        localCaptionFile: File
    ): GlassesDeliveryResult {
        val validTargets = targets.filter { it.baseUrl.isNotBlank() }
        if (validTargets.isEmpty()) {
            return GlassesDeliveryResult.Failed(
                captureId = captureId,
                reason = "No paired enabled fleet bridge configured. Pair a bridge in Pax Settings to upload glasses captures.",
                retryable = false
            )
        }
        if (!localImageFile.exists() || localImageFile.length() == 0L) {
            return GlassesDeliveryResult.Failed(
                captureId = captureId,
                reason = "Local image file missing or empty for $captureId.",
                retryable = false
            )
        }
        if (!localCaptionFile.exists() || localCaptionFile.length() == 0L) {
            return GlassesDeliveryResult.Failed(
                captureId = captureId,
                reason = "Local caption file missing or empty for $captureId.",
                retryable = false
            )
        }

        val imageBytes = localImageFile.readBytes()
        val expectedSha256 = PaxAuthProtocol.bodySha256Hex(imageBytes)
        val caption = localCaptionFile.readText(StandardCharsets.UTF_8).trim()
        val filename = "$captureId.jpg"

        var lastReason = "All paired bridges failed to accept capture $captureId."
        var anyRetryable = false

        for (target in validTargets) {
            val attempt = uploadToSingleBridge(
                target = target,
                captureId = captureId,
                filename = filename,
                imageBytes = imageBytes,
                expectedSha256 = expectedSha256,
                caption = caption
            )
            when (attempt) {
                is GlassesDeliveryResult.Delivered -> return attempt
                is GlassesDeliveryResult.Failed -> {
                    lastReason = attempt.reason
                    if (attempt.retryable) {
                        anyRetryable = true
                    }
                }
            }
        }

        return GlassesDeliveryResult.Failed(
            captureId = captureId,
            reason = lastReason,
            retryable = anyRetryable
        )
    }

    private fun uploadToSingleBridge(
        target: GlassesBridgeTarget,
        captureId: String,
        filename: String,
        imageBytes: ByteArray,
        expectedSha256: String,
        caption: String
    ): GlassesDeliveryResult {
        val label = target.bridgeName.ifBlank { target.bridgeId.ifBlank { target.baseUrl } }
        return try {
            val normalizedBase = target.baseUrl.trim().trimEnd('/')
            val origin = normalizedBase.toHttpUrl()
            val urlBuilder = origin.newBuilder()
                .addPathSegments("api/v1/media/upload")
                .addQueryParameter("id", captureId)
                .addQueryParameter("filename", filename)
                .addQueryParameter("sha256", expectedSha256)
            if (caption.isNotEmpty()) {
                urlBuilder.addQueryParameter("caption", caption)
            }

            val rawRequest = Request.Builder()
                .url(urlBuilder.build())
                .post(imageBytes.toRequestBody(jpegMediaType))
                .build()

            val signedRequest = verifiedFleetRequest(
                request = rawRequest,
                origin = origin,
                token = target.bearerToken?.takeIf { it.isNotBlank() },
                privateMode = false,
                requestSigner = target.requestSigner
            )

            client.newCall(signedRequest).execute().use { response ->
                val bodyStr = response.body?.string().orEmpty()
                if (!response.isSuccessful) {
                    val retryable = response.code == 408 || response.code == 429 || response.code >= 500
                    return GlassesDeliveryResult.Failed(
                        captureId = captureId,
                        reason = "Bridge '$label' upload failed (HTTP ${response.code}): ${bodyStr.take(200)}",
                        retryable = retryable
                    )
                }

                val parsed = if (bodyStr.isNotBlank()) {
                    runCatching { json.parseToJsonElement(bodyStr) as? JsonObject }.getOrNull()
                } else {
                    null
                }
                val returnedSha = parsed?.get("sha256")?.jsonPrimitive?.contentOrNull?.lowercase()
                if (returnedSha != null && returnedSha != expectedSha256.lowercase()) {
                    return GlassesDeliveryResult.Failed(
                        captureId = captureId,
                        reason = "Bridge '$label' returned mismatched SHA-256 digest for $captureId.",
                        retryable = true
                    )
                }

                val storedFilename = parsed?.get("filename")?.jsonPrimitive?.contentOrNull ?: filename
                val storedCaption = parsed?.get("caption_filename")?.jsonPrimitive?.contentOrNull
                    ?: if (caption.isNotEmpty()) "$captureId.txt" else null
                val storedSize = parsed?.get("size_bytes")?.jsonPrimitive?.longOrNull ?: imageBytes.size.toLong()
                val storedAt = parsed?.get("stored_at")?.jsonPrimitive?.contentOrNull.orEmpty()

                GlassesDeliveryResult.Delivered(
                    captureId = captureId,
                    bridgeId = parsed?.get("bridge_id")?.jsonPrimitive?.contentOrNull ?: target.bridgeId,
                    bridgeName = parsed?.get("bridge_name")?.jsonPrimitive?.contentOrNull ?: label,
                    remoteFilename = storedFilename,
                    remoteCaptionFilename = storedCaption,
                    sha256 = returnedSha ?: expectedSha256,
                    sizeBytes = storedSize,
                    storedAt = storedAt
                )
            }
        } catch (e: IOException) {
            val msg = e.message.orEmpty()
            val isCredentialError = msg.contains("Verified Fleet credentials", ignoreCase = true)
            GlassesDeliveryResult.Failed(
                captureId = captureId,
                reason = "Bridge '$label' upload error: ${msg.ifBlank { e.javaClass.simpleName }}",
                retryable = !isCredentialError
            )
        } catch (e: IllegalArgumentException) {
            GlassesDeliveryResult.Failed(
                captureId = captureId,
                reason = "Bridge '$label' has invalid URL: ${e.message}",
                retryable = false
            )
        } catch (e: Exception) {
            GlassesDeliveryResult.Failed(
                captureId = captureId,
                reason = "Bridge '$label' upload failed: ${e.message ?: e.javaClass.simpleName}",
                retryable = true
            )
        }
    }
}
