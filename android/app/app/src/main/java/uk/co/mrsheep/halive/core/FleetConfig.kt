package uk.co.mrsheep.halive.core

import android.content.Context
import android.content.SharedPreferences

/**
 * Encrypted configuration storage for the Fleet MCP SSE bridge (URL + static Bearer token).
 */
object FleetConfig {
    private const val PREFS_NAME = "fleet_mcp_secure_config"
    private const val KEY_BASE_URL = "fleet_base_url"
    private const val KEY_BEARER_TOKEN = "fleet_bearer_token"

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
        val normalizedUrl = baseUrl.trim().trimEnd('/')
        val normalizedToken = bearerToken?.trim().orEmpty()
        getPrefs(context).edit()
            .putString(KEY_BASE_URL, normalizedUrl)
            .putString(KEY_BEARER_TOKEN, normalizedToken)
            .apply()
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
            .apply()
    }

    fun isValidUrl(url: String): Boolean {
        val normalized = url.trim()
        return normalized.startsWith("http://") || normalized.startsWith("https://")
    }
}
