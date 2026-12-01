package uk.co.mrsheep.halive

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import uk.co.mrsheep.halive.core.GlassesSshSettings
import uk.co.mrsheep.halive.services.glasses.AtomicGlassesSshUploader
import uk.co.mrsheep.halive.services.glasses.CaptureDeliveryStatus
import uk.co.mrsheep.halive.services.glasses.DeliveryAttemptOutcome
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureStore
import uk.co.mrsheep.halive.services.glasses.GlassesOutboxProcessor
import uk.co.mrsheep.halive.services.glasses.HostKeyVerifier
import uk.co.mrsheep.halive.services.glasses.SftpTransport
import uk.co.mrsheep.halive.services.glasses.SftpTransportFactory
import uk.co.mrsheep.halive.services.glasses.SshDeliveryResult
import java.io.File
import java.nio.charset.StandardCharsets

class GlassesSshDeliveryTest {

    @get:Rule
    val tempFolder = TemporaryFolder()

    /**
     * Pure-JVM in-memory SFTP server simulation for deterministic testing of
     * host-key pinning, atomic `.tmp` `.part` staging, rename, rollback, and retries.
     */
    private class InMemorySftpServer(
        val serverHostKeyBytes: ByteArray = "ssh-ed25519-test-server-host-key-bytes".toByteArray()
    ) {
        val files = linkedMapOf<String, ByteArray>()
        val createdDirs = mutableSetOf<String>()
        val operations = mutableListOf<String>()
        var failOnConnect: Exception? = null
        var failOnUploadContaining: String? = null
        var failOnRenameToContaining: String? = null

        fun factory(): SftpTransportFactory = object : SftpTransportFactory {
            override fun connect(settings: GlassesSshSettings): SftpTransport {
                failOnConnect?.let { throw it }
                if (!HostKeyVerifier.matchesPinnedFingerprint(serverHostKeyBytes, settings.pinnedHostKeyFingerprint)) {
                    throw SecurityException("Host key mismatch for ${settings.host}")
                }
                return object : SftpTransport {
                    override fun ensureDirectory(remoteDir: String) {
                        createdDirs.add(remoteDir)
                        operations.add("mkdir:$remoteDir")
                    }

                    override fun uploadFile(localFile: File, remotePath: String) {
                        operations.add("put:$remotePath")
                        failOnUploadContaining?.let { needle ->
                            if (remotePath.contains(needle)) {
                                throw RuntimeException("Simulated network drop uploading $remotePath")
                            }
                        }
                        files[remotePath] = localFile.readBytes()
                    }

                    override fun rename(fromPath: String, toPath: String) {
                        operations.add("rename:$fromPath->$toPath")
                        failOnRenameToContaining?.let { needle ->
                            if (toPath.contains(needle)) {
                                throw RuntimeException("Simulated failure renaming to $toPath")
                            }
                        }
                        val data = files.remove(fromPath)
                            ?: throw IllegalStateException("Missing source file for rename: $fromPath")
                        files[toPath] = data
                    }

                    override fun existsAndNonEmpty(remotePath: String): Boolean {
                        val bytes = files[remotePath]
                        return bytes != null && bytes.isNotEmpty()
                    }

                    override fun deleteIfExists(remotePath: String) {
                        operations.add("rm:$remotePath")
                        files.remove(remotePath)
                    }

                    override fun close() {
                        operations.add("close")
                    }
                }
            }
        }
    }

    private fun testSettings(pinnedFingerprint: String) = GlassesSshSettings(
        host = "192.0.2.10",
        port = 22,
        username = "fleet-inbox",
        remoteInboxPath = "/srv/fleet/glasses-inbox",
        privateKeyPem = "-----BEGIN OPENSSH PRIVATE KEY-----\nTESTKEY\n-----END OPENSSH PRIVATE KEY-----",
        pinnedHostKeyFingerprint = pinnedFingerprint
    )

    @Test
    fun `strict host-key verifier accepts matching SHA256 pin and rejects unknown or mismatched keys`() {
        val serverKey = "test-ed25519-host-key-material".toByteArray()
        val validPin = HostKeyVerifier.computeSha256Fingerprint(serverKey)
        assertTrue(validPin.startsWith("SHA256:"))
        assertTrue(HostKeyVerifier.matchesPinnedFingerprint(serverKey, validPin))
        assertTrue(HostKeyVerifier.matchesPinnedFingerprint(serverKey, "$validPin=="))

        // Unknown / blank / wrong key must be rejected
        assertFalse(HostKeyVerifier.matchesPinnedFingerprint(serverKey, ""))
        assertFalse(HostKeyVerifier.matchesPinnedFingerprint(serverKey, "MD5:aa:bb:cc"))
        assertFalse(HostKeyVerifier.matchesPinnedFingerprint("different-server-key".toByteArray(), validPin))

        // Uploader rejects mismatched host key as non-retryable failure
        val cacheDir = tempFolder.newFolder("hostkey_cache")
        val store = GlassesCaptureStore(cacheDir)
        store.saveProcessedCapture("cap_hk_1", byteArrayOf(1, 2, 3), "caption")

        val server = InMemorySftpServer(serverHostKeyBytes = serverKey)
        val uploader = AtomicGlassesSshUploader(server.factory())
        val wrongPinSettings = testSettings("SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")

        val result = uploader.uploadPair(
            settings = wrongPinSettings,
            captureId = "cap_hk_1",
            localImageFile = store.imageFile("cap_hk_1"),
            localCaptionFile = store.captionFile("cap_hk_1")
        )
        assertTrue(result is SshDeliveryResult.Failed)
        val failed = result as SshDeliveryResult.Failed
        assertFalse(failed.retryable)
        assertTrue(failed.reason.contains("host-key", ignoreCase = true))
        assertTrue(server.files.isEmpty())
    }

    @Test
    fun `atomic pair delivery stages part files before renaming and confirms both final files`() {
        val cacheDir = tempFolder.newFolder("atomic_cache")
        val store = GlassesCaptureStore(cacheDir)
        val jpeg = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0x33, 0xFF.toByte(), 0xD9.toByte())
        val caption = "Look at this checkout layout"
        store.saveProcessedCapture("cap_atomic_1", jpeg, caption)

        val server = InMemorySftpServer()
        val pin = HostKeyVerifier.computeSha256Fingerprint(server.serverHostKeyBytes)
        val uploader = AtomicGlassesSshUploader(server.factory())

        val result = uploader.uploadPair(
            settings = testSettings(pin),
            captureId = "cap_atomic_1",
            localImageFile = store.imageFile("cap_atomic_1"),
            localCaptionFile = store.captionFile("cap_atomic_1")
        )

        assertTrue(result is SshDeliveryResult.Delivered)
        val delivered = result as SshDeliveryResult.Delivered
        assertEquals("/srv/fleet/glasses-inbox/cap_atomic_1.jpg", delivered.remoteImagePath)
        assertEquals("/srv/fleet/glasses-inbox/cap_atomic_1.txt", delivered.remoteCaptionPath)

        // Verify exact staging -> rename ordering
        val putImgIdx = server.operations.indexOf("put:/srv/fleet/glasses-inbox/.tmp/cap_atomic_1.jpg.part")
        val putTxtIdx = server.operations.indexOf("put:/srv/fleet/glasses-inbox/.tmp/cap_atomic_1.txt.part")
        val renImgIdx = server.operations.indexOf("rename:/srv/fleet/glasses-inbox/.tmp/cap_atomic_1.jpg.part->/srv/fleet/glasses-inbox/cap_atomic_1.jpg")
        val renTxtIdx = server.operations.indexOf("rename:/srv/fleet/glasses-inbox/.tmp/cap_atomic_1.txt.part->/srv/fleet/glasses-inbox/cap_atomic_1.txt")
        assertTrue(putImgIdx >= 0 && putTxtIdx > putImgIdx)
        assertTrue(renImgIdx > putTxtIdx && renTxtIdx > renImgIdx)

        // Final inbox has only the complete pair, no leftover .part files
        assertEquals(
            setOf("/srv/fleet/glasses-inbox/cap_atomic_1.jpg", "/srv/fleet/glasses-inbox/cap_atomic_1.txt"),
            server.files.keys
        )
        assertEquals(caption, String(server.files["/srv/fleet/glasses-inbox/cap_atomic_1.txt"]!!, StandardCharsets.UTF_8))
    }

    @Test
    fun `interrupted upload or partial rename never exposes a partial pair in fleet inbox`() {
        val cacheDir = tempFolder.newFolder("partial_cache")
        val store = GlassesCaptureStore(cacheDir)
        store.saveProcessedCapture("cap_partial_1", byteArrayOf(1, 2, 3), "caption one")

        val server = InMemorySftpServer()
        val pin = HostKeyVerifier.computeSha256Fingerprint(server.serverHostKeyBytes)
        val uploader = AtomicGlassesSshUploader(server.factory())

        // Case 1: network drop while uploading .txt.part
        server.failOnUploadContaining = ".txt.part"
        val r1 = uploader.uploadPair(testSettings(pin), "cap_partial_1", store.imageFile("cap_partial_1"), store.captionFile("cap_partial_1"))
        assertTrue(r1 is SshDeliveryResult.Failed && r1.retryable)
        assertTrue("No partial files may remain in inbox", server.files.isEmpty())

        // Case 2: failure renaming second file (.txt) rolls back first renamed file (.jpg)
        server.failOnUploadContaining = null
        server.failOnRenameToContaining = ".txt"
        val r2 = uploader.uploadPair(testSettings(pin), "cap_partial_1", store.imageFile("cap_partial_1"), store.captionFile("cap_partial_1"))
        assertTrue(r2 is SshDeliveryResult.Failed && r2.retryable)
        assertFalse(server.files.containsKey("/srv/fleet/glasses-inbox/cap_partial_1.jpg"))
        assertFalse(server.files.containsKey("/srv/fleet/glasses-inbox/cap_partial_1.txt"))
    }

    @Test
    fun `idempotent offline retry delivers same captureId once and cleans up local cache immediately`() {
        val cacheDir = tempFolder.newFolder("retry_cache")
        val store = GlassesCaptureStore(cacheDir)
        var nowMs = 1_700_000_000_000L
        store.saveProcessedCapture("cap_retry_99", byteArrayOf(9, 8, 7), "offline test", nowMs = nowMs)

        val server = InMemorySftpServer()
        val pin = HostKeyVerifier.computeSha256Fingerprint(server.serverHostKeyBytes)
        val uploader = AtomicGlassesSshUploader(server.factory())
        val confirmedIds = mutableListOf<String>()

        val processor = GlassesOutboxProcessor(
            store = store,
            uploader = uploader,
            settingsProvider = { testSettings(pin) },
            clockMs = { nowMs },
            onDeliveryConfirmed = { id, _, _ -> confirmedIds.add(id) }
        )

        // Attempt 1: fleet unreachable
        server.failOnConnect = RuntimeException("Connection timed out")
        val firstAttempt = processor.processCapture("cap_retry_99")
        assertTrue(firstAttempt is DeliveryAttemptOutcome.RetryLater)
        assertEquals(1, (firstAttempt as DeliveryAttemptOutcome.RetryLater).retryCount)
        assertTrue("Local capture must be retained for retry", store.captureDir("cap_retry_99").exists())
        assertEquals(CaptureDeliveryStatus.FAILED, store.readRecord("cap_retry_99")?.status)
        assertTrue(confirmedIds.isEmpty())

        // Attempt 2: fleet restored -> retries same captureId and succeeds
        server.failOnConnect = null
        nowMs += 60_000L
        val secondAttempt = processor.processCapture("cap_retry_99")
        assertTrue(secondAttempt is DeliveryAttemptOutcome.Delivered)
        assertEquals("cap_retry_99", (secondAttempt as DeliveryAttemptOutcome.Delivered).captureId)
        assertEquals(listOf("cap_retry_99"), confirmedIds)

        // Local cache directory is deleted immediately after confirmed delivery
        assertFalse(store.captureDir("cap_retry_99").exists())
        assertNull(store.readRecord("cap_retry_99"))

        // Re-running delivery for the same captureId is a no-op (idempotent)
        val thirdAttempt = processor.processCapture("cap_retry_99")
        assertTrue(thirdAttempt is DeliveryAttemptOutcome.AlreadyCompleted)
        assertEquals(2, server.files.size) // exactly one .jpg and one .txt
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

        val server = InMemorySftpServer()
        val pin = HostKeyVerifier.computeSha256Fingerprint(server.serverHostKeyBytes)
        val processor = GlassesOutboxProcessor(
            store = store,
            uploader = AtomicGlassesSshUploader(server.factory()),
            settingsProvider = { testSettings(pin) },
            clockMs = { nowMs }
        )

        // Advance clock past 24h retry TTL
        nowMs += GlassesCaptureStore.DEFAULT_RETRY_TTL_MS + 1_000L
        val outcome = processor.processCapture("cap_old_1")
        assertTrue(outcome is DeliveryAttemptOutcome.AlreadyCompleted || outcome is DeliveryAttemptOutcome.ExpiredAndPurged)
        assertFalse(store.captureDir("cap_old_1").exists())
        assertTrue("Expired capture must not be uploaded", server.files.isEmpty())
    }
}
