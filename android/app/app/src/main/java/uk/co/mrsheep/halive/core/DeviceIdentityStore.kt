package uk.co.mrsheep.halive.core

import android.content.Context
import android.content.SharedPreferences
import android.os.Build
import uk.co.mrsheep.halive.services.bridge.PaxAuthProtocol
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import java.security.SecureRandom

/**
 * Immutable snapshot of this Android device's persistent Ed25519 identity.
 */
data class DeviceIdentity(
    val deviceId: String,
    val deviceName: String,
    val publicKeyB64Url: String,
    val publicKeyBytes: ByteArray,
    val seedBytes: ByteArray
) {
    override fun equals(other: Any?): Boolean {
        if (this === other) return true
        if (other !is DeviceIdentity) return false
        return deviceId == other.deviceId &&
            deviceName == other.deviceName &&
            publicKeyB64Url == other.publicKeyB64Url &&
            publicKeyBytes.contentEquals(other.publicKeyBytes) &&
            seedBytes.contentEquals(other.seedBytes)
    }

    override fun hashCode(): Int {
        var result = deviceId.hashCode()
        result = 31 * result + deviceName.hashCode()
        result = 31 * result + publicKeyB64Url.hashCode()
        result = 31 * result + publicKeyBytes.contentHashCode()
        result = 31 * result + seedBytes.contentHashCode()
        return result
    }

    override fun toString(): String {
        return "DeviceIdentity(deviceId=$deviceId, deviceName=$deviceName, publicKeyB64Url=$publicKeyB64Url, seed=[REDACTED])"
    }
}

/**
 * Generates and persists the Android device's Ed25519 keypair, deterministic `device_id`,
 * and editable `device_name` in Android KeyStore-backed EncryptedSharedPreferences.
 */
object DeviceIdentityStore {
    private const val PREFS_NAME = "pax_device_identity_secure"
    private const val KEY_SEED_B64URL = "ed25519_seed_b64url"
    private const val KEY_PUBKEY_B64URL = "ed25519_pubkey_b64url"
    private const val KEY_DEVICE_ID = "device_id"
    private const val KEY_DEVICE_NAME = "device_name"

    private const val MAX_DEVICE_NAME_LEN = 64
    private const val FALLBACK_DEVICE_NAME = "Android Device"

    private val secureRandom = SecureRandom()

    @Volatile
    private var cachedPrefs: SharedPreferences? = null

    @Volatile
    private var cachedIdentity: DeviceIdentity? = null

    private fun getPrefs(context: Context): SharedPreferences {
        return cachedPrefs ?: synchronized(this) {
            cachedPrefs ?: EncryptedPrefsFactory.create(context, PREFS_NAME).also {
                cachedPrefs = it
            }
        }
    }

    internal fun setPrefsForTesting(prefs: SharedPreferences?) {
        synchronized(this) {
            cachedPrefs = prefs
            cachedIdentity = null
        }
    }

    /**
     * Loads the persisted Ed25519 device identity or generates and persists a new one on first startup.
     */
    fun getOrCreate(context: Context): DeviceIdentity {
        return getOrCreate(getPrefs(context))
    }

    internal fun getOrCreate(
        prefs: SharedPreferences,
        defaultDeviceNameProvider: () -> String = ::defaultDeviceModelName
    ): DeviceIdentity {
        cachedIdentity?.let { cached ->
            if (cachedPrefs === prefs) return cached
        }
        return synchronized(this) {
            cachedIdentity?.let { cached ->
                if (cachedPrefs === prefs) return cached
            }

            val existingSeedB64 = prefs.getString(KEY_SEED_B64URL, null)?.takeIf { it.isNotBlank() }
            val seedBytes: ByteArray = if (existingSeedB64 != null) {
                try {
                    val decoded = PaxAuthProtocol.b64UrlDecode(existingSeedB64)
                    if (decoded.size == 32) decoded else generateRandomSeed()
                } catch (_: Exception) {
                    generateRandomSeed()
                }
            } else {
                generateRandomSeed()
            }

            val keyPair = PaxAuthProtocol.ed25519KeyPairFromSeed(seedBytes)
            val pubkeyB64 = PaxAuthProtocol.b64UrlEncode(keyPair.publicKey)
            val deviceId = PaxAuthProtocol.deriveDeviceId(keyPair.publicKey)

            val savedName = prefs.getString(KEY_DEVICE_NAME, null)
            val deviceName = sanitizeDeviceName(savedName)
                ?: sanitizeDeviceName(defaultDeviceNameProvider())
                ?: FALLBACK_DEVICE_NAME

            val needsPersist = existingSeedB64 == null ||
                prefs.getString(KEY_PUBKEY_B64URL, null) != pubkeyB64 ||
                prefs.getString(KEY_DEVICE_ID, null) != deviceId ||
                prefs.getString(KEY_DEVICE_NAME, null) != deviceName

            if (needsPersist) {
                prefs.edit()
                    .putString(KEY_SEED_B64URL, PaxAuthProtocol.b64UrlEncode(keyPair.seed))
                    .putString(KEY_PUBKEY_B64URL, pubkeyB64)
                    .putString(KEY_DEVICE_ID, deviceId)
                    .putString(KEY_DEVICE_NAME, deviceName)
                    .apply()
            }

            val identity = DeviceIdentity(
                deviceId = deviceId,
                deviceName = deviceName,
                publicKeyB64Url = pubkeyB64,
                publicKeyBytes = keyPair.publicKey,
                seedBytes = keyPair.seed
            )
            if (cachedPrefs === prefs) {
                cachedIdentity = identity
            }
            identity
        }
    }

    fun getDeviceId(context: Context): String = getOrCreate(context).deviceId

    fun getPublicKeyB64Url(context: Context): String = getOrCreate(context).publicKeyB64Url

    fun getDeviceName(context: Context): String = getOrCreate(context).deviceName

    /**
     * Updates the human-readable device name sent during bridge pairing.
     * Strips CR/LF and enforces the protocol 1..64 char limit.
     */
    fun setDeviceName(context: Context, name: String): String {
        return setDeviceName(getPrefs(context), name)
    }

    internal fun setDeviceName(prefs: SharedPreferences, name: String): String {
        val sanitized = sanitizeDeviceName(name)
            ?: throw IllegalArgumentException("Device name must not be blank.")
        synchronized(this) {
            val current = getOrCreate(prefs)
            prefs.edit().putString(KEY_DEVICE_NAME, sanitized).apply()
            val updated = current.copy(deviceName = sanitized)
            if (cachedPrefs === prefs) {
                cachedIdentity = updated
            }
            return sanitized
        }
    }

    fun createRequestSigner(context: Context): PaxRequestSigner {
        val identity = getOrCreate(context)
        return PaxRequestSigner(
            deviceId = identity.deviceId,
            seedBytes = identity.seedBytes
        )
    }

    internal fun sanitizeDeviceName(raw: String?): String? {
        if (raw == null) return null
        val cleaned = raw
            .replace("\r", " ")
            .replace("\n", " ")
            .trim()
            .replace(Regex("\\s+"), " ")
        if (cleaned.isEmpty()) return null
        return cleaned.take(MAX_DEVICE_NAME_LEN)
    }

    private fun generateRandomSeed(): ByteArray {
        val seed = ByteArray(32)
        secureRandom.nextBytes(seed)
        return seed
    }

    private fun defaultDeviceModelName(): String {
        return try {
            val model = Build.MODEL?.trim().orEmpty()
            val manufacturer = Build.MANUFACTURER?.trim().orEmpty()
            when {
                model.isBlank() -> FALLBACK_DEVICE_NAME
                manufacturer.isBlank() || model.startsWith(manufacturer, ignoreCase = true) -> model
                else -> "$manufacturer $model"
            }
        } catch (_: Throwable) {
            FALLBACK_DEVICE_NAME
        }
    }
}
