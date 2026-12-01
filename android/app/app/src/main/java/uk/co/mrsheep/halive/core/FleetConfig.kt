package uk.co.mrsheep.halive.core

import android.content.Context
import android.content.SharedPreferences
import android.net.Uri

/**
 * Encrypted configuration storage for the Fleet MCP SSE bridge (URL + static Bearer token),
 * with built-in Local Termux (on-device loopback) and Remote Host endpoint profiles.
 */
object FleetConfig {
    const val LOCAL_TERMUX_URL = "http://127.0.0.1:8765"

    private const val PREFS_NAME = "fleet_mcp_secure_config"
    private const val KEY_BASE_URL = "fleet_base_url"
    private const val KEY_BEARER_TOKEN = "fleet_bearer_token"
    private const val KEY_ACTIVE_PROFILE = "fleet_active_profile"
    private const val KEY_LOCAL_URL = "fleet_local_termux_url"
    private const val KEY_LOCAL_TOKEN = "fleet_local_termux_token"
    private const val KEY_REMOTE_URL = "fleet_remote_host_url"
    private const val KEY_REMOTE_TOKEN = "fleet_remote_host_token"

    enum class EndpointProfile {
        LOCAL_TERMUX,
        REMOTE_HOST
    }

    data class SavedEndpoint(
        val url: String,
        val bearerToken: String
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
            }
            EndpointProfile.REMOTE_HOST -> {
                editor.putString(KEY_REMOTE_URL, normalizedUrl)
                editor.putString(KEY_REMOTE_TOKEN, normalizedToken)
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
        return getPrefs(context).getString(KEY_BASE_URL, null)?.takeIf { it.isNotBlank() }
    }

    fun getBearerToken(context: Context): String? {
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
        return !getBaseUrl(context).isNullOrBlank()
    }

    fun clearConfig(context: Context) {
        getPrefs(context).edit()
            .remove(KEY_BASE_URL)
            .remove(KEY_BEARER_TOKEN)
            .remove(KEY_ACTIVE_PROFILE)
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
            Uri.parse(normalized).host?.lowercase()
        } catch (_: Exception) {
            null
        } ?: return false
        return host == "127.0.0.1" || host == "localhost" || host == "::1"
    }
}
