package uk.co.mrsheep.halive.core

import android.content.Context
import androidx.appcompat.app.AppCompatDelegate

/**
 * Supported application theme modes. Default for Pax v3 is DARK.
 */
enum class ThemeMode {
    DARK,
    LIGHT,
    SYSTEM;

    companion object {
        fun fromString(value: String?): ThemeMode {
            val normalized = value?.trim()?.uppercase() ?: return DARK
            return entries.find { it.name == normalized } ?: DARK
        }
    }
}

/**
 * SharedPreferences-backed theme mode configuration for Pax v3.
 */
object ThemeConfig {
    private const val PREFS_NAME = "pax_theme_prefs"
    private const val KEY_THEME_MODE = "theme_mode"

    fun getThemeMode(context: Context): ThemeMode {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val saved = prefs.getString(KEY_THEME_MODE, ThemeMode.DARK.name)
        return ThemeMode.fromString(saved)
    }

    fun setThemeMode(context: Context, mode: ThemeMode) {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        prefs.edit().putString(KEY_THEME_MODE, mode.name).apply()
        applyTheme(mode)
    }

    fun toggleDarkLight(context: Context): ThemeMode {
        val current = getThemeMode(context)
        val next = if (current == ThemeMode.DARK) ThemeMode.LIGHT else ThemeMode.DARK
        setThemeMode(context, next)
        return next
    }

    fun applyTheme(mode: ThemeMode) {
        val nightMode = when (mode) {
            ThemeMode.DARK -> AppCompatDelegate.MODE_NIGHT_YES
            ThemeMode.LIGHT -> AppCompatDelegate.MODE_NIGHT_NO
            ThemeMode.SYSTEM -> AppCompatDelegate.MODE_NIGHT_FOLLOW_SYSTEM
        }
        try {
            AppCompatDelegate.setDefaultNightMode(nightMode)
        } catch (_: RuntimeException) {
            // Safe fallback in headless JVM unit tests where Android framework is unmocked
        }
    }
}
