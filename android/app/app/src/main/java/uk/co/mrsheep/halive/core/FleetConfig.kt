package uk.co.mrsheep.halive.core

import android.content.Context
import android.content.SharedPreferences
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.net.URI
import java.util.UUID

/**
 * Encrypted multi-bridge configuration registry for Pax Fleet MCP bridges.
 *
 * Persists an arbitrary list of Ed25519-paired or manual-URL bridges (`bridge_id`, `name`, `url`,
 * `bridge_pubkey`, `paired_at`, `enabled`, `runtimes`, `enabledRuntimes`, `discoveredProfiles`)
 * in Android KeyStore-backed EncryptedSharedPreferences.
 *
 * All enabled bridges connect simultaneously — there is no single "active" bridge or manual
 * "Switch" concept. Legacy single-bridge keys (`KEY_BASE_URL`, `KEY_REMOTE_URL`, `KEY_LOCAL_URL`)
 * are migrated automatically on first read so existing installs upgrade seamlessly.
 */
object FleetConfig {
    const val LOCAL_LOOPBACK_URL = "http://127.0.0.1:8765"
    const val LOCAL_LOOPBACK_BRIDGE_ID = "local_loopback"
    internal const val LEGACY_LOCAL_BRIDGE_ID = "local_termux"
    @Deprecated("Termux-on-Android bridge hosting is deprecated; use LOCAL_LOOPBACK_URL for local dev.", ReplaceWith("LOCAL_LOOPBACK_URL"))
    const val LOCAL_TERMUX_URL = LOCAL_LOOPBACK_URL
    @Deprecated("Termux-on-Android bridge hosting is deprecated; kept for legacy config compatibility.")
    const val LOCAL_TERMUX_BRIDGE_ID = LEGACY_LOCAL_BRIDGE_ID
    val DEFAULT_RUNTIMES: List<String> = listOf("agy", "hermes")

    private const val PREFS_NAME = "fleet_mcp_secure_config"
    internal const val KEY_BASE_URL = "fleet_base_url"
    internal const val KEY_BEARER_TOKEN = "fleet_bearer_token"
    internal const val KEY_ACTIVE_PROFILE = "fleet_active_profile"
    internal const val KEY_LOCAL_URL = "fleet_local_termux_url"
    internal const val KEY_LOCAL_TOKEN = "fleet_local_termux_token"
    internal const val KEY_REMOTE_URL = "fleet_remote_host_url"
    internal const val KEY_REMOTE_TOKEN = "fleet_remote_host_token"
    private const val KEY_PAIRED_BRIDGES_JSON = "fleet_paired_bridges_json"
    private const val KEY_ACTIVE_BRIDGE_ID = "fleet_active_bridge_id"
    private const val KEY_MULTI_BRIDGE_MIGRATED = "fleet_multi_bridge_migrated_v1"

    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
    }

    @Serializable
    data class PairedBridge(
        val bridgeId: String,
        val name: String,
        val url: String,
        val bridgePubkey: String,
        val pairedAt: Long,
        val enabled: Boolean = true,
        val runtimes: List<String> = DEFAULT_RUNTIMES,
        val enabledRuntimes: List<String> = runtimes,
        val bridgeVersion: String = "",
        val discoveredProfiles: List<String> = emptyList(),
        val bearerToken: String = ""
    )

    @Volatile
    private var cachedPrefs: SharedPreferences? = null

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
        }
    }

    /**
     * One-time migration from legacy single-bridge preferences (`KEY_BASE_URL`, `KEY_REMOTE_URL`,
     * `KEY_LOCAL_URL`) into the multi-bridge `PairedBridge` registry.
     */
    internal fun migrateLegacyConfigIfNeeded(context: Context) {
        val prefs = getPrefs(context)
        if (prefs.getBoolean(KEY_MULTI_BRIDGE_MIGRATED, false)) return

        val rawExisting = prefs.getString(KEY_PAIRED_BRIDGES_JSON, null)?.takeIf { it.isNotBlank() }
        val existing: MutableList<PairedBridge> = if (rawExisting != null) {
            try {
                json.decodeFromString<List<PairedBridge>>(rawExisting).toMutableList()
            } catch (_: Exception) {
                mutableListOf()
            }
        } else {
            mutableListOf()
        }

        val knownUrls = existing.mapNotNull { normalizeUrl(it.url) }.toMutableSet()
        val now = System.currentTimeMillis() / 1000L

        fun maybeMigrate(url: String?, token: String?, fallbackName: String, forcedId: String? = null) {
            val cleanUrl = normalizeUrl(url) ?: return
            if (!isValidUrl(cleanUrl)) return
            if (!knownUrls.add(cleanUrl)) return
            val id = forcedId ?: if (isLoopbackUrl(cleanUrl)) {
                LOCAL_LOOPBACK_BRIDGE_ID
            } else {
                "manual_${UUID.randomUUID().toString().replace("-", "").take(12)}"
            }
            val displayName = fallbackName.ifBlank { deriveNameFromUrl(cleanUrl) }
            existing.add(
                PairedBridge(
                    bridgeId = id,
                    name = displayName,
                    url = cleanUrl,
                    bridgePubkey = "",
                    pairedAt = now,
                    enabled = true,
                    runtimes = DEFAULT_RUNTIMES,
                    enabledRuntimes = DEFAULT_RUNTIMES,
                    bearerToken = token?.trim().orEmpty()
                )
            )
        }

        val legacyBaseUrl = prefs.getString(KEY_BASE_URL, null)
        val legacyBaseToken = prefs.getString(KEY_BEARER_TOKEN, null)
        if (!legacyBaseUrl.isNullOrBlank()) {
            val name = deriveNameFromUrl(legacyBaseUrl)
            maybeMigrate(legacyBaseUrl, legacyBaseToken, name)
        }

        val legacyRemoteUrl = prefs.getString(KEY_REMOTE_URL, null)
        val legacyRemoteToken = prefs.getString(KEY_REMOTE_TOKEN, null)
        if (!legacyRemoteUrl.isNullOrBlank()) {
            maybeMigrate(legacyRemoteUrl, legacyRemoteToken, deriveNameFromUrl(legacyRemoteUrl))
        }

        val legacyLocalUrl = prefs.getString(KEY_LOCAL_URL, null)
        val legacyLocalToken = prefs.getString(KEY_LOCAL_TOKEN, null)
        if (!legacyLocalUrl.isNullOrBlank()) {
            maybeMigrate(legacyLocalUrl, legacyLocalToken, "Local Bridge", forcedId = LEGACY_LOCAL_BRIDGE_ID)
        }

        val editor = prefs.edit()
            .putBoolean(KEY_MULTI_BRIDGE_MIGRATED, true)
            .remove(KEY_ACTIVE_BRIDGE_ID)
            .remove(KEY_ACTIVE_PROFILE)
        if (existing.isNotEmpty()) {
            editor.putString(KEY_PAIRED_BRIDGES_JSON, json.encodeToString(existing))
        }
        editor.apply()
    }

    // ---- Multi-bridge registry API ----

    fun getPairedBridges(context: Context): List<PairedBridge> {
        migrateLegacyConfigIfNeeded(context)
        val raw = getPrefs(context).getString(KEY_PAIRED_BRIDGES_JSON, null)
            ?.takeIf { it.isNotBlank() }
            ?: return emptyList()
        return try {
            json.decodeFromString<List<PairedBridge>>(raw)
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun getEnabledBridges(context: Context): List<PairedBridge> {
        return getPairedBridges(context).filter { it.enabled && it.url.isNotBlank() }
    }

    fun getPairedBridge(context: Context, bridgeId: String): PairedBridge? {
        return getPairedBridges(context).firstOrNull { it.bridgeId == bridgeId }
    }

    fun findBridgeByUrl(context: Context, url: String?): PairedBridge? {
        val normalized = normalizeUrl(url) ?: return null
        return getPairedBridges(context).firstOrNull { normalizeUrl(it.url) == normalized }
    }

    fun findBridgeByIdOrName(context: Context, query: String): PairedBridge? {
        val needle = query.trim()
        if (needle.isEmpty()) return null
        val bridges = getPairedBridges(context)
        return bridges.firstOrNull { it.bridgeId.equals(needle, ignoreCase = true) }
            ?: bridges.firstOrNull { it.name.equals(needle, ignoreCase = true) }
            ?: bridges.firstOrNull { it.name.contains(needle, ignoreCase = true) }
    }

    /**
     * Inserts or updates a paired bridge entry in encrypted storage.
     */
    fun upsertPairedBridge(
        context: Context,
        bridge: PairedBridge
    ): PairedBridge {
        migrateLegacyConfigIfNeeded(context)
        val normalizedRuntimes = bridge.runtimes
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .distinct()
            .ifEmpty { DEFAULT_RUNTIMES }
        val normalizedEnabled = bridge.enabledRuntimes
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .distinct()
            .ifEmpty { normalizedRuntimes }
        val normalizedUrl = bridge.url.trim().trimEnd('/')
        val normalized = bridge.copy(
            name = bridge.name.trim().ifBlank { deriveNameFromUrl(normalizedUrl) },
            url = normalizedUrl,
            runtimes = normalizedRuntimes,
            enabledRuntimes = normalizedEnabled,
            discoveredProfiles = bridge.discoveredProfiles
                .map { it.trim() }
                .filter { it.isNotEmpty() }
                .distinct(),
            bearerToken = bridge.bearerToken.trim()
        )

        val current = getPairedBridges(context).toMutableList()
        val existingIdx = current.indexOfFirst { it.bridgeId == normalized.bridgeId }
        if (existingIdx >= 0) {
            current[existingIdx] = normalized
        } else {
            current.add(normalized)
        }

        getPrefs(context).edit()
            .putString(KEY_PAIRED_BRIDGES_JSON, json.encodeToString(current))
            .putBoolean(KEY_MULTI_BRIDGE_MIGRATED, true)
            .apply()
        return normalized
    }

    /**
     * Enables or disables a paired bridge by [bridgeId].
     * Returns the updated [PairedBridge], or null if [bridgeId] was not found.
     */
    fun setBridgeEnabled(context: Context, bridgeId: String, enabled: Boolean): PairedBridge? {
        val current = getPairedBridges(context).toMutableList()
        val idx = current.indexOfFirst { it.bridgeId == bridgeId }
        if (idx < 0) return null
        val updated = current[idx].copy(enabled = enabled)
        current[idx] = updated
        getPrefs(context).edit()
            .putString(KEY_PAIRED_BRIDGES_JSON, json.encodeToString(current))
            .apply()
        return updated
    }

    /**
     * Adds or updates a manual-URL bridge entry (non-QR, optional Bearer token).
     */
    fun addManualBridge(
        context: Context,
        name: String,
        baseUrl: String,
        bearerToken: String? = null
    ): PairedBridge {
        val cleanUrl = baseUrl.trim().trimEnd('/')
        val existingByUrl = findBridgeByUrl(context, cleanUrl)
        val bridgeId = existingByUrl?.bridgeId ?: if (isLoopbackUrl(cleanUrl)) {
            LOCAL_LOOPBACK_BRIDGE_ID
        } else {
            "manual_${UUID.randomUUID().toString().replace("-", "").take(12)}"
        }
        val cleanName = name.trim().ifBlank {
            existingByUrl?.name?.takeIf { it.isNotBlank() }
                ?: deriveNameFromUrl(cleanUrl)
        }
        val bridge = PairedBridge(
            bridgeId = bridgeId,
            name = cleanName,
            url = cleanUrl,
            bridgePubkey = existingByUrl?.bridgePubkey.orEmpty(),
            pairedAt = existingByUrl?.pairedAt ?: (System.currentTimeMillis() / 1000L),
            enabled = true,
            runtimes = existingByUrl?.runtimes ?: DEFAULT_RUNTIMES,
            enabledRuntimes = existingByUrl?.enabledRuntimes ?: DEFAULT_RUNTIMES,
            bridgeVersion = existingByUrl?.bridgeVersion.orEmpty(),
            discoveredProfiles = existingByUrl?.discoveredProfiles ?: emptyList(),
            bearerToken = bearerToken?.trim().orEmpty()
        )
        return upsertPairedBridge(context, bridge)
    }

    /**
     * Renames an existing paired bridge by [bridgeId].
     * Returns the updated [PairedBridge], or null if [bridgeId] was not found or [newName] is blank.
     */
    fun renamePairedBridge(context: Context, bridgeId: String, newName: String): PairedBridge? {
        val trimmed = newName.trim()
        if (trimmed.isEmpty()) return null
        val current = getPairedBridges(context).toMutableList()
        val idx = current.indexOfFirst { it.bridgeId == bridgeId }
        if (idx < 0) return null
        val updated = current[idx].copy(name = trimmed)
        current[idx] = updated
        getPrefs(context).edit()
            .putString(KEY_PAIRED_BRIDGES_JSON, json.encodeToString(current))
            .apply()
        return updated
    }

    /**
     * Enables or disables a specific runtime (e.g., "agy", "hermes") on a paired bridge.
     * Prevents disabling the last remaining enabled runtime; use [setBridgeEnabled] to disable
     * the bridge entirely.
     */
    fun setBridgeRuntimeEnabled(
        context: Context,
        bridgeId: String,
        runtime: String,
        enabled: Boolean
    ): Result<PairedBridge> = runCatching {
        val cleanedRuntime = runtime.trim().lowercase()
        require(cleanedRuntime.isNotEmpty()) { "Runtime name cannot be empty." }
        val current = getPairedBridges(context).toMutableList()
        val idx = current.indexOfFirst { it.bridgeId == bridgeId }
        require(idx >= 0) { "Paired bridge '$bridgeId' not found." }
        val existing = current[idx]
        val baseRuntimes = existing.runtimes.map { it.trim().lowercase() }.filter { it.isNotEmpty() }.distinct()
            .ifEmpty { DEFAULT_RUNTIMES }
        val currentEnabled = existing.enabledRuntimes.map { it.trim().lowercase() }.filter { it.isNotEmpty() }.distinct()
            .ifEmpty { baseRuntimes }
        val nextRuntimes = if (enabled && cleanedRuntime !in baseRuntimes) {
            baseRuntimes + cleanedRuntime
        } else {
            baseRuntimes
        }
        val nextEnabled = if (enabled) {
            (currentEnabled + cleanedRuntime).distinct()
        } else {
            val remaining = currentEnabled.filterNot { it == cleanedRuntime }
            require(remaining.isNotEmpty()) {
                "Cannot disable the last enabled runtime ('$cleanedRuntime') on '${existing.name}'. Disable the bridge instead."
            }
            remaining
        }
        val updated = existing.copy(
            runtimes = nextRuntimes,
            enabledRuntimes = nextEnabled
        )
        current[idx] = updated
        getPrefs(context).edit()
            .putString(KEY_PAIRED_BRIDGES_JSON, json.encodeToString(current))
            .apply()
        updated
    }

    /**
     * Removes a paired bridge by [bridgeId].
     */
    fun removePairedBridge(context: Context, bridgeId: String): Boolean {
        val current = getPairedBridges(context)
        val remaining = current.filterNot { it.bridgeId == bridgeId }
        if (remaining.size == current.size) return false

        getPrefs(context).edit()
            .putString(KEY_PAIRED_BRIDGES_JSON, json.encodeToString(remaining))
            .apply()
        return true
    }

    // ---- Compatibility helpers ----

    /**
     * Saves a manual bridge URL + optional Bearer token into the multi-bridge registry.
     */
    fun saveConfig(context: Context, baseUrl: String, bearerToken: String?) {
        addManualBridge(
            context = context,
            name = deriveNameFromUrl(baseUrl),
            baseUrl = baseUrl,
            bearerToken = bearerToken
        )
    }

    fun getBaseUrl(context: Context): String? {
        return getEnabledBridges(context).firstOrNull()?.url?.takeIf { it.isNotBlank() }
            ?: getPairedBridges(context).firstOrNull()?.url?.takeIf { it.isNotBlank() }
    }

    fun getBearerToken(context: Context): String? {
        val primary = getEnabledBridges(context).firstOrNull() ?: getPairedBridges(context).firstOrNull()
        return primary?.bearerToken?.takeIf { it.isNotBlank() }
    }

    fun getAllBearerTokens(context: Context): List<String> {
        return getPairedBridges(context)
            .mapNotNull { it.bearerToken.takeIf { token -> token.isNotBlank() } }
            .distinct()
    }

    fun incognito(context: Context) = getPrefs(context).getBoolean("incognito", false)
    fun setIncognito(context: Context, enabled: Boolean) {
        getPrefs(context).edit().putBoolean("incognito", enabled).apply()
    }

    fun hasBearerToken(context: Context): Boolean {
        return getPairedBridges(context).any { it.bearerToken.isNotBlank() }
    }

    fun isConfigured(context: Context): Boolean {
        return getPairedBridges(context).isNotEmpty()
    }

    fun hasEnabledBridges(context: Context): Boolean {
        return getEnabledBridges(context).isNotEmpty()
    }

    fun clearConfig(context: Context) {
        getPrefs(context).edit()
            .remove(KEY_BASE_URL)
            .remove(KEY_BEARER_TOKEN)
            .remove(KEY_ACTIVE_PROFILE)
            .remove(KEY_LOCAL_URL)
            .remove(KEY_LOCAL_TOKEN)
            .remove(KEY_REMOTE_URL)
            .remove(KEY_REMOTE_TOKEN)
            .remove(KEY_ACTIVE_BRIDGE_ID)
            .remove(KEY_PAIRED_BRIDGES_JSON)
            .remove(KEY_MULTI_BRIDGE_MIGRATED)
            .apply()
    }

    fun isValidUrl(url: String): Boolean {
        val normalized = url.trim()
        return normalized.startsWith("http://") || normalized.startsWith("https://")
    }

    fun isLoopbackUrl(url: String?): Boolean {
        val normalized = url?.trim().orEmpty()
        if (normalized.isBlank()) return false
        val host = try {
            URI(normalized).host?.lowercase()
        } catch (_: Exception) {
            null
        } ?: return false
        return host == "127.0.0.1" || host == "localhost" || host == "::1" || host == "[::1]"
    }

    internal fun deriveNameFromUrl(url: String): String {
        return try {
            val host = URI(url.trim()).host?.takeIf { it.isNotBlank() }
            if (host == null) url.trim()
            else if (host == "127.0.0.1" || host == "localhost" || host == "::1") "Local Bridge"
            else host.substringBefore(".")
        } catch (_: Exception) {
            url.trim()
        }
    }

    private fun normalizeUrl(url: String?): String? {
        val trimmed = url?.trim()?.trimEnd('/') ?: return null
        return trimmed.takeIf { it.isNotEmpty() }
    }
}
