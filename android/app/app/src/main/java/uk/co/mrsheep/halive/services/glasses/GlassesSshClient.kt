package uk.co.mrsheep.halive.services.glasses

import com.jcraft.jsch.ChannelSftp
import com.jcraft.jsch.HostKey
import com.jcraft.jsch.HostKeyRepository
import com.jcraft.jsch.JSch
import com.jcraft.jsch.Session
import com.jcraft.jsch.SftpException
import com.jcraft.jsch.UserInfo
import uk.co.mrsheep.halive.core.GlassesSshConfig
import uk.co.mrsheep.halive.core.GlassesSshSettings
import java.io.Closeable
import java.io.File
import java.io.FileInputStream
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.util.Base64

/**
 * Outcome of an atomic SSH/SFTP pair upload.
 */
sealed class SshDeliveryResult {
    data class Delivered(
        val captureId: String,
        val remoteImagePath: String,
        val remoteCaptionPath: String
    ) : SshDeliveryResult()

    data class Failed(
        val captureId: String,
        val reason: String,
        val retryable: Boolean
    ) : SshDeliveryResult()
}

/**
 * Strict SHA-256 SSH host-key pin verifier.
 *
 * Computes `SHA256:<unpadded-base64>` from the server's raw SSH host key bytes and
 * compares in constant time against the user-pinned fingerprint.
 * Unknown, blank, or mismatched host keys are always rejected.
 */
object HostKeyVerifier {
    fun computeSha256Fingerprint(hostKeyBytes: ByteArray): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(hostKeyBytes)
        val b64 = Base64.getEncoder().withoutPadding().encodeToString(digest)
        return "SHA256:$b64"
    }

    fun matchesPinnedFingerprint(hostKeyBytes: ByteArray, pinnedFingerprint: String): Boolean {
        val expected = GlassesSshConfig.normalizeFingerprint(pinnedFingerprint)
        if (expected.isBlank() || !expected.startsWith("SHA256:")) {
            return false
        }
        val actual = computeSha256Fingerprint(hostKeyBytes)
        return MessageDigest.isEqual(
            actual.toByteArray(StandardCharsets.UTF_8),
            expected.toByteArray(StandardCharsets.UTF_8)
        )
    }
}

/**
 * Minimal SFTP transport abstraction for clean JVM unit testing of atomic staging,
 * rename, verification, and interrupted transfer recovery.
 */
interface SftpTransport : Closeable {
    fun ensureDirectory(remoteDir: String)
    fun uploadFile(localFile: File, remotePath: String)
    fun rename(fromPath: String, toPath: String)
    fun existsAndNonEmpty(remotePath: String): Boolean
    fun deleteIfExists(remotePath: String)
}

interface SftpTransportFactory {
    fun connect(settings: GlassesSshSettings): SftpTransport
}

/**
 * Production [SftpTransportFactory] powered by `com.github.mwiede:jsch`
 * (supports Ed25519, RSA, ECDSA on Android minSdk 26) with strict host-key pinning.
 */
class JSchSftpTransportFactory(
    private val connectTimeoutMs: Int = 15_000
) : SftpTransportFactory {

    override fun connect(settings: GlassesSshSettings): SftpTransport {
        require(settings.isComplete()) { "SSH configuration is incomplete" }

        val jsch = JSch()
        val keyBytes = settings.privateKeyPem.toByteArray(StandardCharsets.UTF_8)
        val passphraseBytes = settings.passphrase.takeIf { it.isNotEmpty() }
            ?.toByteArray(StandardCharsets.UTF_8)
        jsch.addIdentity("pax-glasses", keyBytes, null, passphraseBytes)

        // Enforce strict host-key verification against the pinned SHA-256 fingerprint
        jsch.hostKeyRepository = PinnedHostKeyRepository(
            expectedHost = settings.host,
            pinnedFingerprint = settings.pinnedHostKeyFingerprint
        )

        val session: Session = jsch.getSession(settings.username, settings.host, settings.port)
        session.setConfig("StrictHostKeyChecking", "yes")
        session.setConfig("PreferredAuthentications", "publickey")
        session.connect(connectTimeoutMs)

        val channel = session.openChannel("sftp") as ChannelSftp
        channel.connect(connectTimeoutMs)
        return JSchSftpTransport(session, channel)
    }

    private class PinnedHostKeyRepository(
        private val expectedHost: String,
        private val pinnedFingerprint: String
    ) : HostKeyRepository {
        override fun check(host: String?, key: ByteArray?): Int {
            if (host.isNullOrBlank() || key == null || key.isEmpty()) {
                return HostKeyRepository.NOT_INCLUDED
            }
            return if (HostKeyVerifier.matchesPinnedFingerprint(key, pinnedFingerprint)) {
                HostKeyRepository.OK
            } else {
                HostKeyRepository.CHANGED
            }
        }

        override fun add(hostkey: HostKey?, ui: UserInfo?) {
            // Never auto-trust new host keys
        }

        override fun remove(host: String?, type: String?) {}
        override fun remove(host: String?, type: String?, key: ByteArray?) {}
        override fun getKnownHostsRepositoryID(): String = "pax-pinned:$expectedHost"
        override fun getHostKey(): Array<HostKey> = emptyArray()
        override fun getHostKey(host: String?, type: String?): Array<HostKey> = emptyArray()
    }

    private class JSchSftpTransport(
        private val session: Session,
        private val channel: ChannelSftp
    ) : SftpTransport {

        override fun ensureDirectory(remoteDir: String) {
            val normalized = remoteDir.trim().trimEnd('/')
            if (normalized.isEmpty()) return
            val parts = normalized.split('/').filter { it.isNotEmpty() }
            var current = if (normalized.startsWith("/")) "" else "."
            for (part in parts) {
                current = if (current == ".") part else "$current/$part"
                try {
                    val attrs = channel.stat(current)
                    if (!attrs.isDir) {
                        throw IllegalStateException("Remote path exists and is not a directory: $current")
                    }
                } catch (_: SftpException) {
                    channel.mkdir(current)
                }
            }
        }

        override fun uploadFile(localFile: File, remotePath: String) {
            FileInputStream(localFile).use { input ->
                channel.put(input, remotePath, ChannelSftp.OVERWRITE)
            }
        }

        override fun rename(fromPath: String, toPath: String) {
            // Remove any stale final file with the same captureId before rename for idempotency
            deleteIfExists(toPath)
            channel.rename(fromPath, toPath)
        }

        override fun existsAndNonEmpty(remotePath: String): Boolean {
            return try {
                val attrs = channel.stat(remotePath)
                !attrs.isDir && attrs.size > 0L
            } catch (_: SftpException) {
                false
            }
        }

        override fun deleteIfExists(remotePath: String) {
            try {
                channel.rm(remotePath)
            } catch (_: SftpException) {
                // Ignore if absent
            }
        }

        override fun close() {
            runCatching { channel.disconnect() }
            runCatching { session.disconnect() }
        }
    }
}

/**
 * Uploads `<captureId>.jpg` and `<captureId>.txt` atomically over authenticated SSH/SFTP (#48).
 *
 * Protocol:
 * 1. Stage both files in `<remoteInboxPath>/.tmp/<captureId>.{jpg,txt}.part`.
 * 2. Verify both staged `.part` files exist and are non-empty on the remote host.
 * 3. Rename both into `<remoteInboxPath>/<captureId>.jpg` and `<remoteInboxPath>/<captureId>.txt`.
 * 4. Confirm both final files exist and are non-empty before returning [SshDeliveryResult.Delivered].
 * 5. On any error, clean up staged `.part` files (and rollback partial final rename) so
 *    downstream consumers never observe a partial pair.
 */
class AtomicGlassesSshUploader(
    private val transportFactory: SftpTransportFactory = JSchSftpTransportFactory()
) {
    fun uploadPair(
        settings: GlassesSshSettings?,
        captureId: String,
        localImageFile: File,
        localCaptionFile: File
    ): SshDeliveryResult {
        if (settings == null || !settings.isComplete()) {
            return SshDeliveryResult.Failed(
                captureId = captureId,
                reason = "Fleet SSH inbox is not configured or missing pinned host key.",
                retryable = false
            )
        }
        if (!localImageFile.exists() || localImageFile.length() == 0L) {
            return SshDeliveryResult.Failed(
                captureId = captureId,
                reason = "Local image file missing or empty for $captureId.",
                retryable = false
            )
        }
        if (!localCaptionFile.exists() || localCaptionFile.length() == 0L) {
            return SshDeliveryResult.Failed(
                captureId = captureId,
                reason = "Local caption file missing or empty for $captureId.",
                retryable = false
            )
        }

        val inbox = settings.remoteInboxPath.trim().trimEnd('/')
        val tmpDir = "$inbox/.tmp"
        val stagedImg = "$tmpDir/$captureId.jpg.part"
        val stagedTxt = "$tmpDir/$captureId.txt.part"
        val finalImg = "$inbox/$captureId.jpg"
        val finalTxt = "$inbox/$captureId.txt"

        var transport: SftpTransport? = null
        var renamedImage = false
        try {
            transport = transportFactory.connect(settings)
            transport.ensureDirectory(inbox)
            transport.ensureDirectory(tmpDir)

            // Step 1: Stage both .part files
            transport.uploadFile(localImageFile, stagedImg)
            transport.uploadFile(localCaptionFile, stagedTxt)

            // Step 2: Confirm both staged transfers completed
            if (!transport.existsAndNonEmpty(stagedImg) || !transport.existsAndNonEmpty(stagedTxt)) {
                cleanupStaged(transport, stagedImg, stagedTxt)
                return SshDeliveryResult.Failed(
                    captureId = captureId,
                    reason = "Staged upload verification failed for $captureId.",
                    retryable = true
                )
            }

            // Step 3: Atomically rename staged pair into final inbox paths
            transport.rename(stagedImg, finalImg)
            renamedImage = true
            transport.rename(stagedTxt, finalTxt)

            // Step 4: Confirm both final files exist before reporting delivered
            val bothFinalPresent = transport.existsAndNonEmpty(finalImg) &&
                transport.existsAndNonEmpty(finalTxt)
            if (!bothFinalPresent) {
                // Roll back so partial pair is never exposed
                runCatching { transport.deleteIfExists(finalImg) }
                runCatching { transport.deleteIfExists(finalTxt) }
                return SshDeliveryResult.Failed(
                    captureId = captureId,
                    reason = "Final pair confirmation failed for $captureId.",
                    retryable = true
                )
            }

            return SshDeliveryResult.Delivered(
                captureId = captureId,
                remoteImagePath = finalImg,
                remoteCaptionPath = finalTxt
            )
        } catch (e: SecurityException) {
            return SshDeliveryResult.Failed(
                captureId = captureId,
                reason = "SSH host-key verification failed: ${e.message}",
                retryable = false
            )
        } catch (e: Exception) {
            val message = e.message.orEmpty()
            val isHostKeyError = message.contains("HostKey", ignoreCase = true) ||
                message.contains("UnknownHostKey", ignoreCase = true)
            transport?.let { t ->
                cleanupStaged(t, stagedImg, stagedTxt)
                if (renamedImage) {
                    // Roll back partial final exposure
                    runCatching { t.deleteIfExists(finalImg) }
                }
            }
            return SshDeliveryResult.Failed(
                captureId = captureId,
                reason = "SSH transfer failed: ${message.ifBlank { e.javaClass.simpleName }}",
                retryable = !isHostKeyError
            )
        } finally {
            runCatching { transport?.close() }
        }
    }

    private fun cleanupStaged(transport: SftpTransport, stagedImg: String, stagedTxt: String) {
        runCatching { transport.deleteIfExists(stagedImg) }
        runCatching { transport.deleteIfExists(stagedTxt) }
    }
}
