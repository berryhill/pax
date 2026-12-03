package uk.co.mrsheep.halive.core

import android.content.Context
import android.content.SharedPreferences

/**
 * Explicit session-level conversational lane selection (Epic #79 / WS3 #83).
 *
 * - [LANE_1_GEMINI_DIRECT] is the permanent default and remains completely independent of Lane 2.
 * - [LANE_2_PIPECAT] routes audio, camera video, and single-still captures to an independent
 *   `pax-pipecat-server` over WebRTC without requiring an on-device Gemini API key.
 */
enum class ConversationLane(
    val id: String,
    val displayName: String,
    val shortBadge: String
) {
    LANE_1_GEMINI_DIRECT(
        id = "lane1_gemini_direct",
        displayName = "Lane 1: Gemini Direct",
        shortBadge = "Lane 1 · Gemini"
    ),
    LANE_2_PIPECAT(
        id = "lane2_pipecat",
        displayName = "Lane 2: Pipecat Multi-Model",
        shortBadge = "Lane 2 · Pipecat"
    );

    companion object {
        fun fromId(raw: String?): ConversationLane {
            val cleaned = raw?.trim().orEmpty()
            return entries.firstOrNull { it.id.equals(cleaned, ignoreCase = true) }
                ?: LANE_1_GEMINI_DIRECT
        }
    }
}

/**
 * Configuration model for Lane 2 (Pipecat Multi-Model) thin Android client.
 *
 * Credentials (optional custom TURN credential) are stored in Android KeyStore-backed
 * [EncryptedPrefsFactory] storage; non-secret endpoint settings live in dedicated prefs.
 */
data class Lane2Settings(
    val serverUrl: String = "",
    val providerId: String = "",
    val modelName: String = "",
    val voiceName: String = "",
    val cameraFps: Int = DEFAULT_CAMERA_FPS,
    val customIceServerUrl: String = "",
    val customIceUsername: String = "",
    val customIceCredential: String = ""
) {
    val normalizedServerUrl: String
        get() = LaneConfig.normalizeServerUrl(serverUrl)

    val isConfigured: Boolean
        get() = LaneConfig.isValidServerUrl(normalizedServerUrl)

    companion object {
        const val DEFAULT_CAMERA_FPS = 1
        const val MIN_CAMERA_FPS = 1
        const val MAX_CAMERA_FPS = 15
    }
}

/**
 * Display item for the Lane 2 manual pre-session Primary S2S Model Selector.
 *
 * Enforces manual pre-session selection (1 active speaking model per session; changing requires
 * starting a new session; zero automatic switching or phone-side orchestration).
 */
data class Lane2ProviderOption(
    val providerId: String,
    val displayLabel: String,
    val defaultModel: String = "",
    val configured: Boolean? = null
)

object Lane2ProviderCatalog {
    const val PROVIDER_SERVER_DEFAULT = ""
    const val PROVIDER_REALTIME_VENUS = "realtime_venus"
    const val PROVIDER_MINICPM_O = "minicpm_o"
    const val PROVIDER_GEMINI_LIVE = "gemini_live"

    val BUILTIN_DEFAULTS: List<Lane2ProviderOption> = listOf(
        Lane2ProviderOption(
            providerId = PROVIDER_SERVER_DEFAULT,
            displayLabel = "Server Default (configured on server)"
        ),
        Lane2ProviderOption(
            providerId = PROVIDER_REALTIME_VENUS,
            displayLabel = "Realtime-Venus Omni (1st Native S2S)",
            defaultModel = "inclusionAI/Realtime-Venus-Omni"
        ),
        Lane2ProviderOption(
            providerId = PROVIDER_MINICPM_O,
            displayLabel = "MiniCPM-o 4.5 (2nd Native S2S)",
            defaultModel = "openbmb/MiniCPM-o-4_5"
        ),
        Lane2ProviderOption(
            providerId = PROVIDER_GEMINI_LIVE,
            displayLabel = "Google Gemini Live (Cloud Reference)",
            defaultModel = "models/gemini-3.1-flash-live-preview"
        )
    )

    /**
     * Merge live `GET /api/v1/providers` discovery metadata with built-in presets and any
     * saved custom provider ID, preserving stable Venus-first ordering.
     */
    fun buildSelectorOptions(
        discovered: List<Triple<String, String, Pair<Boolean, String>>> = emptyList(),
        savedProviderId: String = ""
    ): List<Lane2ProviderOption> {
        val byId = LinkedHashMap<String, Lane2ProviderOption>()
        BUILTIN_DEFAULTS.forEach { byId[it.providerId] = it }

        for ((idRaw, displayNameRaw, statusAndModel) in discovered) {
            val id = idRaw.trim()
            if (id.isEmpty()) continue
            val (configured, defaultModel) = statusAndModel
            val baseName = displayNameRaw.trim().ifEmpty {
                byId[id]?.displayLabel ?: id
            }
            val badge = if (configured) "Ready" else "Not configured"
            byId[id] = Lane2ProviderOption(
                providerId = id,
                displayLabel = "$baseName · $badge",
                defaultModel = defaultModel.trim().ifEmpty { byId[id]?.defaultModel.orEmpty() },
                configured = configured
            )
        }

        val cleanedSaved = savedProviderId.trim()
        if (cleanedSaved.isNotEmpty() && !byId.containsKey(cleanedSaved)) {
            byId[cleanedSaved] = Lane2ProviderOption(
                providerId = cleanedSaved,
                displayLabel = "Custom ($cleanedSaved)"
            )
        }
        return byId.values.toList()
    }
}

object LaneConfig {
    private const val PREFS_NAME = "pax_lane_config"
    private const val SECURE_PREFS_NAME = "pax_lane_secure_config"

    private const val KEY_SELECTED_LANE = "selected_lane"
    private const val KEY_SERVER_URL = "lane2_server_url"
    private const val KEY_PROVIDER_ID = "lane2_provider_id"
    private const val KEY_MODEL_NAME = "lane2_model_name"
    private const val KEY_VOICE_NAME = "lane2_voice_name"
    private const val KEY_CAMERA_FPS = "lane2_camera_fps"
    private const val KEY_CUSTOM_ICE_URL = "lane2_custom_ice_url"
    private const val KEY_CUSTOM_ICE_USERNAME = "lane2_custom_ice_username"
    private const val KEY_CUSTOM_ICE_CREDENTIAL = "lane2_custom_ice_credential"

    @Volatile
    private var cachedPrefs: SharedPreferences? = null

    @Volatile
    private var cachedSecurePrefs: SharedPreferences? = null

    private fun getPrefs(context: Context): SharedPreferences {
        return cachedPrefs ?: context.applicationContext
            .getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    }

    private fun getSecurePrefs(context: Context): SharedPreferences {
        return cachedSecurePrefs ?: synchronized(this) {
            cachedSecurePrefs ?: EncryptedPrefsFactory.create(context, SECURE_PREFS_NAME).also {
                cachedSecurePrefs = it
            }
        }
    }

    internal fun setPrefsForTesting(
        prefs: SharedPreferences?,
        securePrefs: SharedPreferences? = prefs
    ) {
        synchronized(this) {
            cachedPrefs = prefs
            cachedSecurePrefs = securePrefs
        }
    }

    fun normalizeServerUrl(raw: String?): String {
        return raw?.trim()?.trimEnd('/') ?: ""
    }

    fun isValidServerUrl(raw: String?): Boolean {
        val normalized = normalizeServerUrl(raw)
        if (normalized.isEmpty()) return false
        val lower = normalized.lowercase()
        val hasScheme = lower.startsWith("http://") || lower.startsWith("https://")
        if (!hasScheme) return false
        val afterScheme = normalized.substringAfter("://")
        return afterScheme.isNotBlank() && !afterScheme.startsWith("/") && !afterScheme.any { it.isWhitespace() }
    }

    fun getSelectedLane(context: Context): ConversationLane {
        val raw = getPrefs(context).getString(KEY_SELECTED_LANE, ConversationLane.LANE_1_GEMINI_DIRECT.id)
        return ConversationLane.fromId(raw)
    }

    fun setSelectedLane(context: Context, lane: ConversationLane) {
        getPrefs(context).edit()
            .putString(KEY_SELECTED_LANE, lane.id)
            .apply()
    }

    fun getLane2Settings(context: Context): Lane2Settings {
        val prefs = getPrefs(context)
        val secure = getSecurePrefs(context)
        val fps = prefs.getInt(KEY_CAMERA_FPS, Lane2Settings.DEFAULT_CAMERA_FPS)
            .coerceIn(Lane2Settings.MIN_CAMERA_FPS, Lane2Settings.MAX_CAMERA_FPS)
        return Lane2Settings(
            serverUrl = normalizeServerUrl(prefs.getString(KEY_SERVER_URL, "")),
            providerId = prefs.getString(KEY_PROVIDER_ID, "").orEmpty().trim(),
            modelName = prefs.getString(KEY_MODEL_NAME, "").orEmpty().trim(),
            voiceName = prefs.getString(KEY_VOICE_NAME, "").orEmpty().trim(),
            cameraFps = fps,
            customIceServerUrl = prefs.getString(KEY_CUSTOM_ICE_URL, "").orEmpty().trim(),
            customIceUsername = prefs.getString(KEY_CUSTOM_ICE_USERNAME, "").orEmpty().trim(),
            customIceCredential = secure.getString(KEY_CUSTOM_ICE_CREDENTIAL, "").orEmpty().trim()
        )
    }

    fun saveLane2Settings(context: Context, settings: Lane2Settings): Lane2Settings {
        val sanitized = settings.copy(
            serverUrl = normalizeServerUrl(settings.serverUrl),
            providerId = settings.providerId.trim(),
            modelName = settings.modelName.trim(),
            voiceName = settings.voiceName.trim(),
            cameraFps = settings.cameraFps.coerceIn(
                Lane2Settings.MIN_CAMERA_FPS,
                Lane2Settings.MAX_CAMERA_FPS
            ),
            customIceServerUrl = settings.customIceServerUrl.trim(),
            customIceUsername = settings.customIceUsername.trim(),
            customIceCredential = settings.customIceCredential.trim()
        )
        getPrefs(context).edit()
            .putString(KEY_SERVER_URL, sanitized.serverUrl)
            .putString(KEY_PROVIDER_ID, sanitized.providerId)
            .putString(KEY_MODEL_NAME, sanitized.modelName)
            .putString(KEY_VOICE_NAME, sanitized.voiceName)
            .putInt(KEY_CAMERA_FPS, sanitized.cameraFps)
            .putString(KEY_CUSTOM_ICE_URL, sanitized.customIceServerUrl)
            .putString(KEY_CUSTOM_ICE_USERNAME, sanitized.customIceUsername)
            .apply()

        val secureEditor = getSecurePrefs(context).edit()
        if (sanitized.customIceCredential.isEmpty()) {
            secureEditor.remove(KEY_CUSTOM_ICE_CREDENTIAL)
        } else {
            secureEditor.putString(KEY_CUSTOM_ICE_CREDENTIAL, sanitized.customIceCredential)
        }
        secureEditor.apply()
        return sanitized
    }

    fun isLane2Configured(context: Context): Boolean {
        return getLane2Settings(context).isConfigured
    }

    /**
     * Returns [ConversationLane.LANE_2_PIPECAT] ONLY when explicitly selected AND configured
     * with a valid Pipecat server URL. Always falls back to [ConversationLane.LANE_1_GEMINI_DIRECT]
     * so Lane 1 remains the safe default with zero Lane 2 dependencies.
     */
    fun getEffectiveLane(context: Context): ConversationLane {
        return if (getSelectedLane(context) == ConversationLane.LANE_2_PIPECAT && isLane2Configured(context)) {
            ConversationLane.LANE_2_PIPECAT
        } else {
            ConversationLane.LANE_1_GEMINI_DIRECT
        }
    }

    fun isLane2Active(context: Context): Boolean {
        return getEffectiveLane(context) == ConversationLane.LANE_2_PIPECAT
    }

    /**
     * Checks whether the currently active lane has the minimum configuration needed
     * to bypass onboarding and start a voice session.
     *
     * - Lane 1 requires both Gemini API key AND Fleet/HA config (unchanged).
     * - Lane 2 requires ONLY a valid Pipecat server URL (no on-device Gemini key required).
     */
    fun isActiveLaneReady(context: Context): Boolean {
        return when (getEffectiveLane(context)) {
            ConversationLane.LANE_2_PIPECAT -> true
            ConversationLane.LANE_1_GEMINI_DIRECT -> {
                GeminiConfig.isConfigured(context) && HAConfig.isConfigured(context)
            }
        }
    }
}
