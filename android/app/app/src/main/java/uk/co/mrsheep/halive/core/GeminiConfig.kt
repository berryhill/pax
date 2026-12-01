package uk.co.mrsheep.halive.core

import android.content.Context
import android.content.SharedPreferences

/**
 * Configuration manager for Gemini API credentials.
 * Supports both shared keys (from Home Assistant) and local keys (device-specific).
 */
object GeminiConfig {
    private const val PREFS_NAME = "gemini_secure_config"
    private const val LEGACY_PREFS_NAME = "gemini_config"
    private const val KEY_API_KEY = "gemini_api_key"
    private const val KEY_USE_SHARED = "use_shared_key"
    private const val KEY_SHARED_API_KEY = "shared_gemini_api_key"

    // In-memory cache of shared key (also persisted to prefs)
    private var cachedSharedKey: String? = null

    @Volatile
    private var cachedPrefs: SharedPreferences? = null

    private fun getPrefs(context: Context): SharedPreferences {
        return cachedPrefs ?: synchronized(this) {
            cachedPrefs ?: EncryptedPrefsFactory.create(context, PREFS_NAME).also { encrypted ->
                // One-time migration from legacy plaintext SharedPreferences if present, then wipe legacy
                val legacy = context.applicationContext
                    .getSharedPreferences(LEGACY_PREFS_NAME, Context.MODE_PRIVATE)
                val legacyKey = legacy.getString(KEY_API_KEY, null)
                if (!legacyKey.isNullOrBlank() && encrypted.getString(KEY_API_KEY, null).isNullOrBlank()) {
                    encrypted.edit().putString(KEY_API_KEY, legacyKey).apply()
                    legacy.edit().clear().apply()
                }
                cachedPrefs = encrypted
            }
        }
    }

    internal fun setPrefsForTesting(prefs: SharedPreferences?) {
        synchronized(this) {
            cachedPrefs = prefs
            cachedSharedKey = null
        }
    }

    /**
     * Initialize shared key from persisted storage.
     * Call this on app startup before checking isConfigured().
     */
    fun initialize(context: Context) {
        if (cachedSharedKey == null) {
            cachedSharedKey = getPrefs(context).getString(KEY_SHARED_API_KEY, null)
                ?.takeIf { it.isNotBlank() }
        }
    }

    /**
     * Update the cached shared key from Home Assistant.
     * Called when shared config is fetched from HA.
     * Persists to SharedPreferences so it survives app restart.
     */
    fun updateSharedKey(key: String?, context: Context? = null) {
        cachedSharedKey = key
        // Persist to prefs if context available
        context?.let {
            getPrefs(it).edit()
                .putString(KEY_SHARED_API_KEY, key)
                .apply()
        }
    }

    /**
     * Get the shared key (if cached).
     */
    fun getSharedKey(): String? = cachedSharedKey

    /**
     * Check if a shared key is available.
     */
    fun hasSharedKey(): Boolean = !cachedSharedKey.isNullOrBlank()

    /**
     * Get the effective Gemini API key.
     * Priority: Shared key (if available and enabled) > Local key
     */
    fun getApiKey(context: Context): String? {
        // Ensure shared key is loaded from prefs
        initialize(context)

        val prefs = getPrefs(context)
        val useShared = prefs.getBoolean(KEY_USE_SHARED, true)

        // Prefer shared key if available and user hasn't disabled it
        if (useShared && !cachedSharedKey.isNullOrBlank()) {
            return cachedSharedKey
        }

        // Fall back to local key
        return prefs.getString(KEY_API_KEY, null)?.takeIf { it.isNotBlank() }
    }

    /**
     * Check if currently using the shared key.
     */
    fun isUsingSharedKey(context: Context): Boolean {
        val prefs = getPrefs(context)
        val useShared = prefs.getBoolean(KEY_USE_SHARED, true)
        return useShared && !cachedSharedKey.isNullOrBlank()
    }

    /**
     * Get the local API key (device-specific, shared across all paired bridges).
     */
    fun getLocalApiKey(context: Context): String? {
        return getPrefs(context).getString(KEY_API_KEY, null)?.takeIf { it.isNotBlank() }
    }

    /**
     * Returns true when a non-blank local Gemini API key is persisted in encrypted storage.
     */
    fun hasLocalApiKey(context: Context): Boolean {
        return !getLocalApiKey(context).isNullOrBlank()
    }

    /**
     * Save a local API key (device-specific, reused across all paired bridges).
     * This is the existing saveApiKey behavior and supports key rotation in Settings.
     */
    fun saveApiKey(context: Context, apiKey: String) {
        saveLocalApiKey(context, apiKey)
    }

    /**
     * Save a local API key (device-specific).
     */
    fun saveLocalApiKey(context: Context, apiKey: String?) {
        val normalized = apiKey?.trim()?.takeIf { it.isNotBlank() }
        val editor = getPrefs(context).edit()
        if (normalized == null) {
            editor.remove(KEY_API_KEY)
        } else {
            editor.putString(KEY_API_KEY, normalized)
        }
        editor.apply()
    }

    /**
     * One-time initial-bootstrap helper for QR onboarding (docs/qr-onboarding-protocol.md §3.3).
     * Stores [bootstrapApiKey] in encrypted preferences ONLY when no local Gemini API key is
     * already stored. Never silently overwrites an existing key.
     *
     * @return true if the bootstrap key was saved, false if blank or an existing key was preserved.
     */
    fun saveBootstrapApiKeyIfUnset(context: Context, bootstrapApiKey: String?): Boolean {
        val normalized = bootstrapApiKey?.trim()?.takeIf { it.isNotBlank() } ?: return false
        val prefs = getPrefs(context)
        val existing = prefs.getString(KEY_API_KEY, null)?.takeIf { it.isNotBlank() }
        if (existing != null) {
            return false
        }
        prefs.edit().putString(KEY_API_KEY, normalized).apply()
        return true
    }

    /**
     * Set whether to prefer shared key over local.
     */
    fun setUseSharedKey(context: Context, useShared: Boolean) {
        getPrefs(context).edit()
            .putBoolean(KEY_USE_SHARED, useShared)
            .apply()
    }

    /**
     * Check if user prefers shared key.
     */
    fun prefersSharedKey(context: Context): Boolean {
        return getPrefs(context).getBoolean(KEY_USE_SHARED, true)
    }

    /**
     * Checks if Gemini API key is configured (either shared or local).
     */
    fun isConfigured(context: Context): Boolean {
        return getApiKey(context) != null
    }

    /**
     * Clears all Gemini configuration data (local key only, shared key remains).
     */
    fun clearConfig(context: Context) {
        getPrefs(context).edit()
            .remove(KEY_API_KEY)
            .apply()
    }

    /**
     * Clear cached shared key (call when logging out of HA).
     */
    fun clearSharedKey(context: Context? = null) {
        cachedSharedKey = null
        context?.let {
            getPrefs(it).edit()
                .remove(KEY_SHARED_API_KEY)
                .apply()
        }
    }
}
