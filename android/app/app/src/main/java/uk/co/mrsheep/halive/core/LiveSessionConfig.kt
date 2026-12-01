package uk.co.mrsheep.halive.core

import android.content.Context

data class LiveSessionSettings(
    val compressionEnabled: Boolean = LiveSessionConfig.DEFAULT_COMPRESSION_ENABLED,
    val compressionTriggerTokens: Long = LiveSessionConfig.DEFAULT_TRIGGER_TOKENS,
    val compressionTargetTokens: Long = LiveSessionConfig.DEFAULT_TARGET_TOKENS
)

/**
 * Runtime-tunable Gemini Live session parameters persisted via SharedPreferences
 * so context window compression thresholds can be adjusted without rebuilding.
 */
object LiveSessionConfig {
    private const val PREFS_NAME = "live_session_config"
    private const val KEY_COMPRESSION_ENABLED = "compression_enabled"
    private const val KEY_COMPRESSION_TRIGGER_TOKENS = "compression_trigger_tokens"
    private const val KEY_COMPRESSION_TARGET_TOKENS = "compression_target_tokens"

    const val DEFAULT_COMPRESSION_ENABLED = true
    const val DEFAULT_TRIGGER_TOKENS = 64_000L
    const val DEFAULT_TARGET_TOKENS = 32_000L

    const val MIN_TRIGGER_TOKENS = 8_000L
    const val MAX_TRIGGER_TOKENS = 120_000L
    const val MIN_TARGET_TOKENS = 4_000L
    const val MAX_TARGET_TOKENS = 100_000L
    const val MIN_TRIGGER_TARGET_GAP = 2_000L

    fun normalize(
        triggerTokens: Long,
        targetTokens: Long,
        compressionEnabled: Boolean = DEFAULT_COMPRESSION_ENABLED
    ): LiveSessionSettings {
        val safeTrigger = triggerTokens.coerceIn(MIN_TRIGGER_TOKENS, MAX_TRIGGER_TOKENS)
        val maxAllowedTarget = minOf(MAX_TARGET_TOKENS, safeTrigger - MIN_TRIGGER_TARGET_GAP)
        val safeTarget = targetTokens.coerceIn(MIN_TARGET_TOKENS, maxAllowedTarget)
        return LiveSessionSettings(
            compressionEnabled = compressionEnabled,
            compressionTriggerTokens = safeTrigger,
            compressionTargetTokens = safeTarget
        )
    }

    fun getSettings(context: Context): LiveSessionSettings {
        val prefs = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val enabled = prefs.getBoolean(KEY_COMPRESSION_ENABLED, DEFAULT_COMPRESSION_ENABLED)
        val rawTrigger = prefs.getLong(KEY_COMPRESSION_TRIGGER_TOKENS, DEFAULT_TRIGGER_TOKENS)
        val rawTarget = prefs.getLong(KEY_COMPRESSION_TARGET_TOKENS, DEFAULT_TARGET_TOKENS)
        return normalize(rawTrigger, rawTarget, enabled)
    }

    fun saveSettings(context: Context, settings: LiveSessionSettings): LiveSessionSettings {
        val normalized = normalize(
            triggerTokens = settings.compressionTriggerTokens,
            targetTokens = settings.compressionTargetTokens,
            compressionEnabled = settings.compressionEnabled
        )
        val prefs = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        prefs.edit()
            .putBoolean(KEY_COMPRESSION_ENABLED, normalized.compressionEnabled)
            .putLong(KEY_COMPRESSION_TRIGGER_TOKENS, normalized.compressionTriggerTokens)
            .putLong(KEY_COMPRESSION_TARGET_TOKENS, normalized.compressionTargetTokens)
            .apply()
        return normalized
    }

    fun resetToDefaults(context: Context): LiveSessionSettings {
        val defaults = LiveSessionSettings()
        return saveSettings(context, defaults)
    }
}
