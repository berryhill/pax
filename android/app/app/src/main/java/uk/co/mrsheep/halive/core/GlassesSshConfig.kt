package uk.co.mrsheep.halive.core

import android.content.Context
import android.content.SharedPreferences

/**
 * Encrypted configuration for authenticated SSH/SFTP handoff of Meta glasses
 * captures to the shared fleet inbox.
 *
 * Uses [EncryptedPrefsFactory] (KeyStore-backed AES256-GCM) matching [FleetConfig]
 * so SSH private keys and host-key pins are never written to plaintext storage.
 */
data class GlassesSshSettings(
    val host: String,
    val port: Int = 22,
    val username: String,
    val remoteInboxPath: String,
    val privateKeyPem: String,
    val pinnedHostKeyFingerprint: String,
    val passphrase: String = ""
) {
    fun isComplete(): Boolean {
        return host.isNotBlank() &&
            port in 1..65535 &&
            username.isNotBlank() &&
            remoteInboxPath.isNotBlank() &&
            privateKeyPem.isNotBlank() &&
            pinnedHostKeyFingerprint.isNotBlank()
    }
}

object GlassesSshConfig {
    private const val PREFS_NAME = "glasses_ssh_secure_config"
    private const val KEY_HOST = "ssh_host"
    private const val KEY_PORT = "ssh_port"
    private const val KEY_USERNAME = "ssh_username"
    private const val KEY_REMOTE_INBOX = "ssh_remote_inbox_path"
    private const val KEY_PRIVATE_KEY = "ssh_private_key_pem"
    private const val KEY_HOST_FINGERPRINT = "ssh_pinned_host_key_fingerprint"
    private const val KEY_PASSPHRASE = "ssh_private_key_passphrase"

    const val DEFAULT_PORT = 22

    @Volatile
    private var cachedPrefs: SharedPreferences? = null

    private fun getPrefs(context: Context): SharedPreferences {
        return cachedPrefs ?: synchronized(this) {
            cachedPrefs ?: EncryptedPrefsFactory.create(context, PREFS_NAME).also {
                cachedPrefs = it
            }
        }
    }

    fun saveSettings(context: Context, settings: GlassesSshSettings) {
        val normalizedInbox = settings.remoteInboxPath.trim().trimEnd('/')
        getPrefs(context).edit()
            .putString(KEY_HOST, settings.host.trim())
            .putInt(KEY_PORT, settings.port.coerceIn(1, 65535))
            .putString(KEY_USERNAME, settings.username.trim())
            .putString(KEY_REMOTE_INBOX, normalizedInbox)
            .putString(KEY_PRIVATE_KEY, settings.privateKeyPem.trim())
            .putString(KEY_HOST_FINGERPRINT, normalizeFingerprint(settings.pinnedHostKeyFingerprint))
            .putString(KEY_PASSPHRASE, settings.passphrase)
            .apply()
    }

    fun getSettings(context: Context): GlassesSshSettings? {
        val prefs = getPrefs(context)
        val host = prefs.getString(KEY_HOST, null)?.trim().orEmpty()
        val username = prefs.getString(KEY_USERNAME, null)?.trim().orEmpty()
        val inbox = prefs.getString(KEY_REMOTE_INBOX, null)?.trim().orEmpty()
        val privateKey = prefs.getString(KEY_PRIVATE_KEY, null)?.trim().orEmpty()
        val fingerprint = prefs.getString(KEY_HOST_FINGERPRINT, null)?.trim().orEmpty()
        if (host.isBlank() && username.isBlank() && inbox.isBlank() && privateKey.isBlank()) {
            return null
        }
        return GlassesSshSettings(
            host = host,
            port = prefs.getInt(KEY_PORT, DEFAULT_PORT),
            username = username,
            remoteInboxPath = inbox,
            privateKeyPem = privateKey,
            pinnedHostKeyFingerprint = fingerprint,
            passphrase = prefs.getString(KEY_PASSPHRASE, null).orEmpty()
        )
    }

    fun isConfigured(context: Context): Boolean {
        return getSettings(context)?.isComplete() == true
    }

    fun getPrivateKeyForRedaction(context: Context): String? {
        return runCatching {
            getPrefs(context).getString(KEY_PRIVATE_KEY, null)?.takeIf { it.isNotBlank() }
        }.getOrNull()
    }

    fun clear(context: Context) {
        getPrefs(context).edit()
            .remove(KEY_HOST)
            .remove(KEY_PORT)
            .remove(KEY_USERNAME)
            .remove(KEY_REMOTE_INBOX)
            .remove(KEY_PRIVATE_KEY)
            .remove(KEY_HOST_FINGERPRINT)
            .remove(KEY_PASSPHRASE)
            .apply()
    }

    fun normalizeFingerprint(raw: String): String {
        val trimmed = raw.trim()
        if (trimmed.startsWith("SHA256:", ignoreCase = true)) {
            return "SHA256:" + trimmed.substring(7).trim().trimEnd('=')
        }
        return trimmed
    }
}
