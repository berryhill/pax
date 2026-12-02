package uk.co.mrsheep.halive

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import uk.co.mrsheep.halive.services.bridge.PaxAuthProtocol
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import uk.co.mrsheep.halive.services.glasses.CaptureDeliveryStatus
import uk.co.mrsheep.halive.services.glasses.DeliveryAttemptOutcome
import uk.co.mrsheep.halive.services.glasses.GlassesBridgeTarget
import uk.co.mrsheep.halive.services.glasses.GlassesBridgeUploader
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureStore
import uk.co.mrsheep.halive.services.glasses.GlassesDeliveryResult
import uk.co.mrsheep.halive.services.glasses.GlassesOutboxProcessor
import java.io.IOException
import java.nio.charset.StandardCharsets

class GlassesBridgeDeliveryTest {

    @get:Rule
    val tempFolder = TemporaryFolder()

    private data class RecordedUpload(
        val method: String,
        val path: String,
        val id: String?,
        val filename: String?,
        val sha256: String?,
        val caption: String?,
        val body: ByteArray,
        val deviceId: String?,
        val timestamp: String?,
        val nonce: String?,
        val signature: String?,
        val canonicalSignatureValid: Boolean
    )

    private val testSeed = ByteArray(32) { idx -> (idx + 7).toByte() }
    private val testPubKey = PaxAuthProtocol.ed25519KeyPairFromSeed(testSeed).publicKey
    private val testDeviceId = PaxAuthProtocol.deriveDeviceId(testPubKey)

    private fun testSigner(nowEpoch: Long = 1_760_000_000L): PaxRequestSigner = PaxRequestSigner(
        deviceId = testDeviceId,
        seedBytes = testSeed,
        clockEpochSeconds = { nowEpoch }
    )

    private class FakeBridgeServer(
        private val pubKey: ByteArray,
        private val responder: (Request, ByteArray) -> Response
    ) {
        val uploads = mutableListOf<RecordedUpload>()

        fun client(): OkHttpClient = OkHttpClient.Builder()
            .addInterceptor { chain ->
                val req = chain.request()
                val buf = Buffer()
                req.body?.writeTo(buf)
                val bodyBytes = buf.readByteArray()

                val devId = req.header(PaxAuthProtocol.HEADER_DEVICE_ID)
                val ts = req.header(PaxAuthProtocol.HEADER_TIMESTAMP)
                val nonce = req.header(PaxAuthProtocol.HEADER_NONCE)
                val sig = req.header(PaxAuthProtocol.HEADER_SIGNATURE)

                val sigValid = if (devId != null && ts != null && nonce != null && sig != null) {
                    val canonical = PaxAuthProtocol.canonicalHttpRequest(
                        method = req.method,
                        pathAndQuery = PaxAuthProtocol.normalizePathAndQuery(
                            path = req.url.encodedPath,
                            query = req.url.encodedQuery
                        ),
                        deviceId = devId,
                        timestamp = ts,
                        nonce = nonce,
                        bodySha256 = PaxAuthProtocol.bodySha256Hex(bodyBytes)
                    )
                    PaxAuthProtocol.ed25519Verify(
                        pubkeyBytes = pubKey,
                        message = canonical.toByteArray(StandardCharsets.UTF_8),
                        signatureB64Url = sig
                    )
                } else {
                    false
                }

                uploads.add(
                    RecordedUpload(
                        method = req.method,
                        path = req.url.encodedPath,
                        id = req.url.queryParameter("id"),
                        filename = req.url.queryParameter("filename"),
                        sha256 = req.url.queryParameter("sha256"),
                        caption = req.url.queryParameter("caption"),
                        body = bodyBytes,
                        deviceId = devId,
                        timestamp = ts,
                        nonce = nonce,
                        signature = sig,
                        canonicalSignatureValid = sigValid
                    )
                )
                responder(req, bodyBytes)
            }
            .build()
    }

    private fun jsonResponse(req: Request, code: Int, body: String): Response =
        Response.Builder()
            .request(req)
            .protocol(Protocol.HTTP_1_1)
            .code(code)
            .message(if (code in 200..299) "OK" else "Error")
            .body(body.toResponseBody("application/json; charset=utf-8".toMediaType()))
            .build()

    @Test
    fun `ed25519 signed bridge upload sends sha256, caption, and raw jpeg bytes`() {
        val cacheDir = tempFolder.newFolder("upload_ok")
        val store = GlassesCaptureStore(cacheDir)
        val jpeg = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0x33, 0x44, 0xFF.toByte(), 0xD9.toByte())
        val expectedSha = PaxAuthProtocol.bodySha256Hex(jpeg)
        val caption = "Look at this checkout layout"
        store.saveProcessedCapture("cap_http_1", jpeg, caption)

        val server = FakeBridgeServer(testPubKey) { req, body ->
            val actualSha = PaxAuthProtocol.bodySha256Hex(body)
            jsonResponse(
                req,
                201,
                """
                {
                  "id": "cap_http_1",
                  "filename": "cap_http_1.jpg",
                  "caption_filename": "cap_http_1.txt",
                  "sha256": "$actualSha",
                  "size_bytes": ${body.size},
                  "stored_at": "2026-12-02T17:10:00Z",
                  "bridge_id": "brg_workstation",
                  "bridge_name": "Workstation"
                }
                """.trimIndent()
            )
        }

        val uploader = GlassesBridgeUploader(server.client())
        val target = GlassesBridgeTarget(
            bridgeId = "brg_workstation",
            bridgeName = "Workstation",
            baseUrl = "http://100.64.0.10:8765",
            requestSigner = testSigner()
        )

        val result = uploader.uploadPair(
            targets = listOf(target),
            captureId = "cap_http_1",
            localImageFile = store.imageFile("cap_http_1"),
            localCaptionFile = store.captionFile("cap_http_1")
        )

        assertTrue(result is GlassesDeliveryResult.Delivered)
        val delivered = result as GlassesDeliveryResult.Delivered
        assertEquals("cap_http_1", delivered.captureId)
        assertEquals("Workstation", delivered.bridgeName)
        assertEquals("cap_http_1.jpg", delivered.remoteFilename)
        assertEquals("cap_http_1.txt", delivered.remoteCaptionFilename)
        assertEquals(expectedSha, delivered.sha256)
        assertEquals(jpeg.size.toLong(), delivered.sizeBytes)

        assertEquals(1, server.uploads.size)
        val rec = server.uploads[0]
        assertEquals("POST", rec.method)
        assertEquals("/api/v1/media/upload", rec.path)
        assertEquals("cap_http_1", rec.id)
        assertEquals("cap_http_1.jpg", rec.filename)
        assertEquals(expectedSha, rec.sha256)
        assertEquals(caption, rec.caption)
        assertEquals(testDeviceId, rec.deviceId)
        assertTrue("Ed25519 signature over path, query, and body must verify", rec.canonicalSignatureValid)
    }

    @Test
    fun `sha256 response mismatch is rejected as retryable failure`() {
        val cacheDir = tempFolder.newFolder("sha_mismatch")
        val store = GlassesCaptureStore(cacheDir)
        store.saveProcessedCapture("cap_sha_1", byteArrayOf(1, 2, 3, 4), "caption")

        val server = FakeBridgeServer(testPubKey) { req, body ->
            jsonResponse(
                req,
                201,
                """{"id":"cap_sha_1","filename":"cap_sha_1.jpg","sha256":"${"0".repeat(64)}","size_bytes":${body.size},"stored_at":"2026-12-02T17:10:00Z"}"""
            )
        }
        val uploader = GlassesBridgeUploader(server.client())
        val target = GlassesBridgeTarget(
            bridgeId = "brg_1",
            bridgeName = "Workstation",
            baseUrl = "https://workstation.example.ts.net:8765",
            requestSigner = testSigner()
        )

        val result = uploader.uploadPair(
            targets = listOf(target),
            captureId = "cap_sha_1",
            localImageFile = store.imageFile("cap_sha_1"),
            localCaptionFile = store.captionFile("cap_sha_1")
        )
        assertTrue(result is GlassesDeliveryResult.Failed)
        val failed = result as GlassesDeliveryResult.Failed
        assertTrue(failed.retryable)
        assertTrue(failed.reason.contains("SHA-256", ignoreCase = true))
    }

    @Test
    fun `multi-bridge failover uploads to second paired bridge when first bridge is unreachable`() {
        val cacheDir = tempFolder.newFolder("failover_cache")
        val store = GlassesCaptureStore(cacheDir)
        val jpeg = byteArrayOf(7, 8, 9, 10)
        val expectedSha = PaxAuthProtocol.bodySha256Hex(jpeg)
        store.saveProcessedCapture("cap_failover_1", jpeg, "failover test")

        val server = FakeBridgeServer(testPubKey) { req, body ->
            if (req.url.host == "100.64.0.1") {
                throw IOException("Connection refused to offline bridge")
            }
            jsonResponse(
                req,
                201,
                """{"id":"cap_failover_1","filename":"cap_failover_1.jpg","caption_filename":"cap_failover_1.txt","sha256":"$expectedSha","size_bytes":${body.size},"stored_at":"2026-12-02T17:10:00Z","bridge_id":"brg_laptop","bridge_name":"Laptop"}"""
            )
        }

        val uploader = GlassesBridgeUploader(server.client())
        val targets = listOf(
            GlassesBridgeTarget("brg_offline", "Workstation", "http://100.64.0.1:8765", requestSigner = testSigner()),
            GlassesBridgeTarget("brg_laptop", "Laptop", "http://100.64.0.2:8765", requestSigner = testSigner())
        )

        val result = uploader.uploadPair(
            targets = targets,
            captureId = "cap_failover_1",
            localImageFile = store.imageFile("cap_failover_1"),
            localCaptionFile = store.captionFile("cap_failover_1")
        )
        assertTrue(result is GlassesDeliveryResult.Delivered)
        val delivered = result as GlassesDeliveryResult.Delivered
        assertEquals("Laptop", delivered.bridgeName)
        assertEquals(2, server.uploads.size)
    }

    @Test
    fun `missing bridges and 401 auth rejection fail cleanly as non-retryable`() {
        val cacheDir = tempFolder.newFolder("auth_fail")
        val store = GlassesCaptureStore(cacheDir)
        store.saveProcessedCapture("cap_auth_1", byteArrayOf(1, 2, 3), "caption")

        val server = FakeBridgeServer(testPubKey) { req, _ ->
            jsonResponse(req, 401, """{"error":{"code":"DEVICE_REVOKED","message":"Revoked"}}""")
        }
        val uploader = GlassesBridgeUploader(server.client())

        // No paired bridges
        val noTargets = uploader.uploadPair(
            targets = emptyList(),
            captureId = "cap_auth_1",
            localImageFile = store.imageFile("cap_auth_1"),
            localCaptionFile = store.captionFile("cap_auth_1")
        )
        assertTrue(noTargets is GlassesDeliveryResult.Failed)
        assertFalse((noTargets as GlassesDeliveryResult.Failed).retryable)

        // 401 rejected
        val unauth = uploader.uploadPair(
            targets = listOf(GlassesBridgeTarget("brg_1", "Box", "http://100.64.0.9:8765", requestSigner = testSigner())),
            captureId = "cap_auth_1",
            localImageFile = store.imageFile("cap_auth_1"),
            localCaptionFile = store.captionFile("cap_auth_1")
        )
        assertTrue(unauth is GlassesDeliveryResult.Failed)
        assertFalse((unauth as GlassesDeliveryResult.Failed).retryable)
    }

    @Test
    fun `idempotent offline retry delivers same captureId once and cleans up local cache immediately`() {
        val cacheDir = tempFolder.newFolder("retry_cache")
        val store = GlassesCaptureStore(cacheDir)
        var nowMs = 1_700_000_000_000L
        val jpeg = byteArrayOf(9, 8, 7)
        val expectedSha = PaxAuthProtocol.bodySha256Hex(jpeg)
        store.saveProcessedCapture("cap_retry_99", jpeg, "offline test", nowMs = nowMs)

        var offline = true
        val server = FakeBridgeServer(testPubKey) { req, body ->
            if (offline) {
                throw IOException("Connection timed out")
            }
            jsonResponse(
                req,
                201,
                """{"id":"cap_retry_99","filename":"cap_retry_99.jpg","caption_filename":"cap_retry_99.txt","sha256":"$expectedSha","size_bytes":${body.size},"stored_at":"2026-12-02T17:10:00Z","bridge_id":"brg_1","bridge_name":"Workstation"}"""
            )
        }

        val confirmedIds = mutableListOf<String>()
        val processor = GlassesOutboxProcessor(
            store = store,
            uploader = GlassesBridgeUploader(server.client()),
            targetsProvider = {
                listOf(GlassesBridgeTarget("brg_1", "Workstation", "http://100.64.0.10:8765", requestSigner = testSigner()))
            },
            clockMs = { nowMs },
            onDeliveryConfirmed = { id, _, _ -> confirmedIds.add(id) }
        )

        // Attempt 1: bridge offline -> RetryLater, local cache retained
        val firstAttempt = processor.processCapture("cap_retry_99")
        assertTrue(firstAttempt is DeliveryAttemptOutcome.RetryLater)
        assertEquals(1, (firstAttempt as DeliveryAttemptOutcome.RetryLater).retryCount)
        assertTrue(store.captureDir("cap_retry_99").exists())
        assertEquals(CaptureDeliveryStatus.FAILED, store.readRecord("cap_retry_99")?.status)
        assertTrue(confirmedIds.isEmpty())

        // Attempt 2: bridge restored -> Delivered and local cache cleaned up immediately
        offline = false
        nowMs += 60_000L
        val secondAttempt = processor.processCapture("cap_retry_99")
        assertTrue(secondAttempt is DeliveryAttemptOutcome.Delivered)
        assertEquals("cap_retry_99", (secondAttempt as DeliveryAttemptOutcome.Delivered).captureId)
        assertEquals("Workstation", secondAttempt.bridgeName)
        assertEquals(listOf("cap_retry_99"), confirmedIds)
        assertFalse(store.captureDir("cap_retry_99").exists())
        assertNull(store.readRecord("cap_retry_99"))

        // Attempt 3: idempotent no-op
        val thirdAttempt = processor.processCapture("cap_retry_99")
        assertTrue(thirdAttempt is DeliveryAttemptOutcome.AlreadyCompleted)
        assertEquals(2, server.uploads.size)
    }

    @Test
    fun `expired undelivered captures are purged automatically after retry TTL`() {
        val cacheDir = tempFolder.newFolder("ttl_cache")
        val store = GlassesCaptureStore(cacheDir)
        var nowMs = 1_700_000_000_000L
        store.saveProcessedCapture(
            captureId = "cap_old_1",
            jpegBytes = byteArrayOf(1, 2, 3),
            caption = "will expire",
            nowMs = nowMs,
            ttlMs = GlassesCaptureStore.DEFAULT_RETRY_TTL_MS
        )
        assertNotNull(store.readRecord("cap_old_1"))

        val server = FakeBridgeServer(testPubKey) { req, _ -> jsonResponse(req, 201, "{}") }
        val processor = GlassesOutboxProcessor(
            store = store,
            uploader = GlassesBridgeUploader(server.client()),
            targetsProvider = {
                listOf(GlassesBridgeTarget("brg_1", "Workstation", "http://100.64.0.10:8765", requestSigner = testSigner()))
            },
            clockMs = { nowMs }
        )

        nowMs += GlassesCaptureStore.DEFAULT_RETRY_TTL_MS + 1_000L
        val outcome = processor.processCapture("cap_old_1")
        assertTrue(outcome is DeliveryAttemptOutcome.AlreadyCompleted || outcome is DeliveryAttemptOutcome.ExpiredAndPurged)
        assertFalse(store.captureDir("cap_old_1").exists())
        assertTrue("Expired capture must not be uploaded", server.uploads.isEmpty())
    }
}
