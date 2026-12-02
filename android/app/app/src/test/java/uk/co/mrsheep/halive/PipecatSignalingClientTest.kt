package uk.co.mrsheep.halive

import kotlinx.coroutines.runBlocking
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.services.bridge.PaxAuthProtocol
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import uk.co.mrsheep.halive.services.pipecat.PipecatSignalingClient
import java.nio.charset.StandardCharsets
import java.util.Base64

class PipecatSignalingClientTest {

    private val baseUrl = "http://pipecat.test:8766"
    private val capturedHeaders = mutableMapOf<String, Map<String, String>>()
    private val capturedBodies = mutableMapOf<String, String>()

    private fun buildStubHttpClient(): OkHttpClient {
        val jsonMedia = "application/json; charset=utf-8".toMediaType()
        val interceptor = Interceptor { chain ->
            val req = chain.request()
            val path = req.url.encodedPath
            val reqBody = req.body?.let { body ->
                val buf = Buffer()
                body.writeTo(buf)
                buf.readString(StandardCharsets.UTF_8)
            }.orEmpty()

            capturedHeaders[path] = req.headers.names().associate { name ->
                name.lowercase() to req.header(name).orEmpty()
            }
            capturedBodies[path] = reqBody

            val (code, payload) = when {
                path == "/health" -> 200 to """
                    {
                      "status": "ok",
                      "lane": "lane2-pipecat",
                      "server_version": "0.1.0",
                      "pipecat_version": "1.17.0",
                      "default_provider": "gemini_live",
                      "model": "models/gemini-3.1-flash-live-preview",
                      "voice": "Kore",
                      "camera_fps": 2,
                      "auth_required": true,
                      "turn_ephemeral_enabled": true,
                      "execution_plane": {"connected_bridges": 2, "total_bridges": 2}
                    }
                """.trimIndent()
                path == "/api/v1/providers" -> 200 to """
                    {
                      "default_provider": "gemini_live",
                      "providers": [
                        {
                          "provider_id": "gemini_live",
                          "display_name": "Gemini Live",
                          "configured": true,
                          "default_model": "models/gemini-3.1-flash-live-preview",
                          "default_voice": "Kore",
                          "supported_models": ["models/gemini-3.1-flash-live-preview"],
                          "capabilities": {
                            "supports_video_stream": true,
                            "supports_single_image": true,
                            "supports_native_tools": true,
                            "supports_context_injection": true,
                            "max_recommended_fps": 1
                          }
                        }
                      ]
                    }
                """.trimIndent()
                path == "/api/v1/ice-config" -> 200 to """
                    {
                      "ice_servers": [
                        {"urls": "stun:stun.l.google.com:19302"},
                        {"urls": "turn:turn.example.com:3478?transport=udp", "username": "1700000600:dev_pixel_test", "credential": "ephemeral-hmac"}
                      ],
                      "turn_ttl_seconds": 600,
                      "auth_required": true,
                      "authenticated_device_id": "dev_pixel_test",
                      "signaling_token": "pax_sig_v1.payload.mac",
                      "signaling_token_expires_at": 1700000300
                    }
                """.trimIndent()
                path == "/api/v1/sessions" -> 200 to """
                    {
                      "active_sessions": 1,
                      "total_sessions": 2,
                      "sessions": [
                        {"session_id": "old-ended", "ended_at": 1700000001.0},
                        {"session_id": "sess-live-42", "ended_at": null}
                      ]
                    }
                """.trimIndent()
                path.endsWith("/context") -> 200 to """{"session_id":"sess-live-42","injected":true}"""
                path.endsWith("/image") -> 200 to """{"session_id":"sess-live-42","injected":true,"width":32,"height":24}"""
                path.endsWith("/interrupt") -> 200 to """{"session_id":"sess-live-42","interrupted":true,"scope":"speech_only"}"""
                path.startsWith("/fail-secret") -> 500 to """{"detail":"api_key=AIzaSySecretKey1234567890abcdef failed"}"""
                else -> 404 to """{"detail":"not found"}"""
            }

            Response.Builder()
                .request(req)
                .protocol(Protocol.HTTP_1_1)
                .code(code)
                .message(if (code == 200) "OK" else "Error")
                .body(payload.toResponseBody(jsonMedia))
                .build()
        }
        return OkHttpClient.Builder().addInterceptor(interceptor).build()
    }

    @Test
    fun endToEndDiscoverySignedIceConfigContextImageAndInterrupt() = runBlocking {
        val seed = ByteArray(32) { (it + 1).toByte() }
        val signer = PaxRequestSigner(deviceId = "dev_pixel_test", seedBytes = seed)
        val client = PipecatSignalingClient(buildStubHttpClient()) { signer }

        // 1. Health discovery
        val health = client.checkHealth(baseUrl).getOrThrow()
        assertEquals("ok", health.status)
        assertEquals("1.17.0", health.pipecatVersion)
        assertEquals(2, health.connectedBridges)
        assertTrue(health.authRequired)
        assertTrue(health.turnEphemeralEnabled)

        // 2. Provider capability discovery
        val providers = client.fetchProviders(baseUrl).getOrThrow()
        assertEquals(1, providers.size)
        assertEquals("gemini_live", providers[0].providerId)
        assertTrue(providers[0].capabilities.supportsVideoStream)
        assertTrue(providers[0].capabilities.supportsSingleImage)

        // 3. Authenticated ICE/TURN config carries Pax v1 Ed25519 headers
        val ice = client.fetchIceConfig(baseUrl).getOrThrow()
        assertEquals(2, ice.iceServers.size)
        assertEquals("pax_sig_v1.payload.mac", ice.signalingToken)
        assertEquals("dev_pixel_test", ice.authenticatedDeviceId)
        val iceHeaders = capturedHeaders["/api/v1/ice-config"]
        assertNotNull(iceHeaders)
        assertEquals("dev_pixel_test", iceHeaders?.get(PaxAuthProtocol.HEADER_DEVICE_ID.lowercase()))
        assertFalse(iceHeaders?.get(PaxAuthProtocol.HEADER_SIGNATURE.lowercase()).isNullOrBlank())

        // 4. Active session resolution
        val sid = client.fetchLatestActiveSessionId(baseUrl, ice.signalingToken).getOrThrow()
        assertEquals("sess-live-42", sid)

        // 5. Context injection
        val injected = client.injectContext(
            baseUrl = baseUrl,
            sessionId = "sess-live-42",
            text = "Background task completed",
            role = "developer",
            runLlm = true,
            signalingToken = ice.signalingToken,
            provenance = mapOf("source" to "android_fleet_update")
        ).getOrThrow()
        assertTrue(injected)
        assertEquals(
            "Bearer pax_sig_v1.payload.mac",
            capturedHeaders["/api/v1/sessions/sess-live-42/context"]?.get("authorization")
        )
        val ctxJson = JSONObject(capturedBodies["/api/v1/sessions/sess-live-42/context"]!!)
        assertEquals("developer", ctxJson.getString("role"))
        assertEquals("Background task completed", ctxJson.getString("text"))

        // 6. Meta glasses single-still image submission
        val sampleJpeg = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0x01, 0x02, 0xFF.toByte(), 0xD9.toByte())
        val imgOk = client.sendImage(
            baseUrl = baseUrl,
            sessionId = "sess-live-42",
            jpegBytes = sampleJpeg,
            caption = "Read this sign",
            runLlm = true,
            mode = "still",
            source = "meta_glasses",
            captureId = "glasses_abc123",
            signalingToken = ice.signalingToken
        ).getOrThrow()
        assertTrue(imgOk)
        val imgJson = JSONObject(capturedBodies["/api/v1/sessions/sess-live-42/image"]!!)
        assertEquals("still", imgJson.getString("mode"))
        assertEquals("Read this sign", imgJson.getString("caption"))
        assertEquals("meta_glasses", imgJson.getString("source"))
        assertEquals(
            Base64.getEncoder().encodeToString(sampleJpeg),
            imgJson.getString("image_base64")
        )

        // 7. Speech-only barge-in interruption
        val interrupted = client.interruptSpeech(baseUrl, "sess-live-42", ice.signalingToken).getOrThrow()
        assertTrue(interrupted)
    }

    @Test
    fun httpErrorsRedactLeakedSecrets() = runBlocking {
        val client = PipecatSignalingClient(buildStubHttpClient())
        val res = client.checkHealth("$baseUrl/fail-secret")
        assertTrue(res.isFailure)
        val msg = res.exceptionOrNull()?.message.orEmpty()
        assertFalse("Secret should be redacted from error text: $msg", msg.contains("AIzaSySecretKey"))
    }
}
