package uk.co.mrsheep.halive.core

import android.content.Context
import android.content.SharedPreferences
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.net.URI

/**
 * Encrypted multi-bridge configuration registry for Pax Fleet MCP bridges.
 *
 * Persists an arbitrary list of Ed25519-paired bridges (`bridge_id`, `name`, `url`,
 * `bridge_pubkey`, `paired_at`, `runtimes`, `enabledRuntimes`, `discoveredProfiles`)
 * plus active bridge selection in Android KeyStore-backed EncryptedSharedPreferences,
 * while preserving Local Termux loopback support and legacy Bearer-token compatibility.
 */
object FleetConfig {
    const val LOCAL_TERMUX_URL = "http://127.0.0.1:8765"
    const val LOCAL_TERMUX_BRIDGE_ID = "local_termux"
    val DEFAULT_RUNTIMES: List<String> = listOf("agy", "hermes")

    private const val PREFS_NAME = "fleet_mcp_secure_config"
    private const val KEY_BASE_URL = "fleet_base_url"
    private const val KEY_BEARER_TOKEN = "fleet_bearer_token"
    private const val KEY_ACTIVE_PROFILE = "fleet_active_profile"
    private const val KEY_LOCAL_URL = "fleet_local_termux_url"
    private const val KEY_LOCAL_TOKEN = "fleet_local_termux_token"
    private const val KEY_REMOTE_URL = "fleet_remote_host_url"
    private const val KEY_REMOTE_TOKEN = "fleet_remote_host_token"
    private const val KEY_PAIRED_BRIDGES_JSON = "fleet_paired_bridges_json"
    private const val KEY_ACTIVE_BRIDGE_ID = "fleet_active_bridge_id"

    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
    }

    enum class EndpointProfile {
        LOCAL_TERMUX,
        REMOTE_HOST
    }

    data class SavedEndpoint(
        val url: String,
        val bearerToken: String
    )

    @Serializable
    data class PairedBridge(
        val bridgeId: String,
        val name: String,
        val url: String,
        val bridgePubkey: String,
        val pairedAt: Long,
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

    // ---- Multi-bridge registry API ----

    fun getPairedBridges(context: Context): List<PairedBridge> {
        val raw = getPrefs(context).getString(KEY_PAIRED_BRIDGES_JSON, null)
            ?.takeIf { it.isNotBlank() }
            ?: return emptyList()
        return try {
            json.decodeFromString<List<PairedBridge>>(raw)
        } catch (_: Exception) {
            emptyList()
        }
    }

    fun getPairedBridge(context: Context, bridgeId: String): PairedBridge? {
        return getPairedBridges(context).firstOrNull { it.bridgeId == bridgeId }
    }

    fun getActiveBridgeId(context: Context): String? {
        return getPrefs(context).getString(KEY_ACTIVE_BRIDGE_ID, null)?.takeIf { it.isNotBlank() }
    }

    fun getActiveBridge(context: Context): PairedBridge? {
        val activeId = getActiveBridgeId(context) ?: return null
        if (activeId == LOCAL_TERMUX_BRIDGE_ID) return null
        return getPairedBridge(context, activeId)
    }

    fun findBridgeByUrl(context: Context, url: String?): PairedBridge? {
        val normalized = normalizeUrl(url) ?: return null
        return getPairedBridges(context).firstOrNull { normalizeUrl(it.url) == normalized }
    }

    fun isActiveBridgeEd25519Paired(context: Context): Boolean {
        return getActiveBridge(context)?.bridgePubkey?.isNotBlank() == true
    }

    /**
     * Inserts or updates a paired bridge entry in encrypted storage.
     * When [setActive] is true, switches the active bridge selection and syncs legacy URL/profile keys.
     */
    fun upsertPairedBridge(
        context: Context,
        bridge: PairedBridge,
        setActive: Boolean = true
    ): PairedBridge {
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
        val normalized = bridge.copy(
            name = bridge.name.trim(),
            url = bridge.url.trim().trimEnd('/'),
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

        val editor = getPrefs(context).edit()
            .putString(KEY_PAIRED_BRIDGES_JSON, json.encodeToString(current))

        if (setActive) {
            applyActiveBridgeToEditor(editor, normalized)
        }
        editor.apply()
        return normalized
    }

    /**
     * Switches the active bridge to [bridgeId] (either a paired bridge ID or [LOCAL_TERMUX_BRIDGE_ID]).
     * Returns true if the target existed and was activated.
     */
    fun setActiveBridge(context: Context, bridgeId: String): Boolean {
        val prefs = getPrefs(context)
        if (bridgeId == LOCAL_TERMUX_BRIDGE_ID) {
            val local = getProfileEndpoint(context, EndpointProfile.LOCAL_TERMUX)
            val localUrl = local.url.ifBlank { LOCAL_TERMUX_URL }.trim().trimEnd('/')
            prefs.edit()
                .putString(KEY_ACTIVE_BRIDGE_ID, LOCAL_TERMUX_BRIDGE_ID)
                .putString(KEY_ACTIVE_PROFILE, EndpointProfile.LOCAL_TERMUX.name)
                .putString(KEY_BASE_URL, localUrl)
                .putString(KEY_BEARER_TOKEN, local.bearerToken)
                .putString(KEY_LOCAL_URL, localUrl)
                .apply()
            return true
        }

        val target = getPairedBridge(context, bridgeId) ?: return false
        val editor = prefs.edit()
        applyActiveBridgeToEditor(editor, target)
        editor.apply()
        return true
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
     * Removes a paired bridge by [bridgeId]. If it was active, falls back to the first remaining
     * paired bridge (or clears the active remote endpoint if none remain).
     */
    fun removePairedBridge(context: Context, bridgeId: String): Boolean {
        val current = getPairedBridges(context)
        val remaining = current.filterNot { it.bridgeId == bridgeId }
        if (remaining.size == current.size) return false

        val prefs = getPrefs(context)
        val wasActive = getActiveBridgeId(context) == bridgeId
        val editor = prefs.edit()
            .putString(KEY_PAIRED_BRIDGES_JSON, json.encodeToString(remaining))

        if (wasActive) {
            val next = remaining.firstOrNull()
            if (next != null) {
                applyActiveBridgeToEditor(editor, next)
            } else {
                editor.remove(KEY_ACTIVE_BRIDGE_ID)
                    .remove(KEY_BASE_URL)
                    .remove(KEY_BEARER_TOKEN)
            }
        }
        editor.apply()
        return true
    }

    private fun applyActiveBridgeToEditor(
        editor: SharedPreferences.Editor,
        bridge: PairedBridge
    ) {
        val profile = if (isLoopbackUrl(bridge.url)) {
            EndpointProfile.LOCAL_TERMUX
        } else {
            EndpointProfile.REMOTE_HOST
        }
        editor.putString(KEY_ACTIVE_BRIDGE_ID, bridge.bridgeId)
            .putString(KEY_BASE_URL, bridge.url)
            .putString(KEY_BEARER_TOKEN, bridge.bearerToken)
            .putString(KEY_ACTIVE_PROFILE, profile.name)
        when (profile) {
            EndpointProfile.LOCAL_TERMUX -> {
                editor.putString(KEY_LOCAL_URL, bridge.url)
                editor.putString(KEY_LOCAL_TOKEN, bridge.bearerToken)
            }
            EndpointProfile.REMOTE_HOST -> {
                editor.putString(KEY_REMOTE_URL, bridge.url)
                editor.putString(KEY_REMOTE_TOKEN, bridge.bearerToken)
            }
        }
    }

    // ---- Existing endpoint / compatibility API ----

    fun saveConfig(context: Context, baseUrl: String, bearerToken: String?) {
        val profile = if (isLoopbackUrl(baseUrl)) {
            EndpointProfile.LOCAL_TERMUX
        } else {
            EndpointProfile.REMOTE_HOST
        }
        saveProfileConfig(context, profile, baseUrl, bearerToken)
    }

    fun saveProfileConfig(
        context: Context,
        profile: EndpointProfile,
        baseUrl: String,
        bearerToken: String?
    ) {
        val normalizedUrl = baseUrl.trim().trimEnd('/')
        val normalizedToken = bearerToken?.trim().orEmpty()
        val editor = getPrefs(context).edit()
            .putString(KEY_BASE_URL, normalizedUrl)
            .putString(KEY_BEARER_TOKEN, normalizedToken)
            .putString(KEY_ACTIVE_PROFILE, profile.name)
        when (profile) {
            EndpointProfile.LOCAL_TERMUX -> {
                editor.putString(KEY_LOCAL_URL, normalizedUrl)
                editor.putString(KEY_LOCAL_TOKEN, normalizedToken)
                val matchingPaired = findBridgeByUrl(context, normalizedUrl)
                editor.putString(
                    KEY_ACTIVE_BRIDGE_ID,
                    matchingPaired?.bridgeId ?: LOCAL_TERMUX_BRIDGE_ID
                )
            }
            EndpointProfile.REMOTE_HOST -> {
                editor.putString(KEY_REMOTE_URL, normalizedUrl)
                editor.putString(KEY_REMOTE_TOKEN, normalizedToken)
                val matchingPaired = findBridgeByUrl(context, normalizedUrl)
                if (matchingPaired != null) {
                    editor.putString(KEY_ACTIVE_BRIDGE_ID, matchingPaired.bridgeId)
                } else {
                    editor.remove(KEY_ACTIVE_BRIDGE_ID)
                }
            }
        }
        editor.apply()
    }

    fun getActiveProfile(context: Context): EndpointProfile {
        val saved = getPrefs(context).getString(KEY_ACTIVE_PROFILE, null)
        return if (saved == EndpointProfile.REMOTE_HOST.name) {
            EndpointProfile.REMOTE_HOST
        } else if (saved == EndpointProfile.LOCAL_TERMUX.name) {
            EndpointProfile.LOCAL_TERMUX
        } else if (isLoopbackUrl(getBaseUrl(context))) {
            EndpointProfile.LOCAL_TERMUX
        } else {
            EndpointProfile.REMOTE_HOST
        }
    }

    fun getProfileEndpoint(context: Context, profile: EndpointProfile): SavedEndpoint {
        val prefs = getPrefs(context)
        return when (profile) {
            EndpointProfile.LOCAL_TERMUX -> SavedEndpoint(
                url = prefs.getString(KEY_LOCAL_URL, null)?.takeIf { it.isNotBlank() }
                    ?: LOCAL_TERMUX_URL,
                bearerToken = prefs.getString(KEY_LOCAL_TOKEN, null).orEmpty()
            )
            EndpointProfile.REMOTE_HOST -> SavedEndpoint(
                url = prefs.getString(KEY_REMOTE_URL, null).orEmpty(),
                bearerToken = prefs.getString(KEY_REMOTE_TOKEN, null).orEmpty()
            )
        }
    }

    fun getBaseUrl(context: Context): String? {
        return getActiveBridge(context)?.url?.takeIf { it.isNotBlank() }
            ?: getPrefs(context).getString(KEY_BASE_URL, null)?.takeIf { it.isNotBlank() }
    }

    fun getBearerToken(context: Context): String? {
        val activeBridge = getActiveBridge(context)
        if (activeBridge != null) {
            return activeBridge.bearerToken.takeIf { it.isNotBlank() }
        }
        return getPrefs(context).getString(KEY_BEARER_TOKEN, null)?.takeIf { it.isNotBlank() }
    }

    fun incognito(context: Context) = getPrefs(context).getBoolean("incognito", false)
    fun setIncognito(context: Context, enabled: Boolean) {
        getPrefs(context).edit().putBoolean("incognito", enabled).apply()
    }

    fun hasBearerToken(context: Context): Boolean {
        return !getBearerToken(context).isNullOrBlank()
    }

    fun isConfigured(context: Context): Boolean {
        return !getBaseUrl(context).isNullOrBlank() || getActiveBridge(context) != null
    }

    fun clearConfig(context: Context) {
        getPrefs(context).edit()
            .remove(KEY_BASE_URL)
            .remove(KEY_BEARER_TOKEN)
            .remove(KEY_ACTIVE_PROFILE)
            .remove(KEY_ACTIVE_BRIDGE_ID)
            .remove(KEY_PAIRED_BRIDGES_JSON)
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

    private fun normalizeUrl(url: String?): String? {
        val trimmed = url?.trim()?.trimEnd('/') ?: return null
        return trimmed.takeIf { it.isNotEmpty() }
    }
}
