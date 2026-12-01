package uk.co.mrsheep.halive

import android.content.Context
import android.content.SharedPreferences
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.mockito.ArgumentMatchers.anyBoolean
import org.mockito.ArgumentMatchers.anyInt
import org.mockito.ArgumentMatchers.anyLong
import org.mockito.ArgumentMatchers.anyString
import org.mockito.Mockito.`when`
import org.mockito.Mockito.mock
import uk.co.mrsheep.halive.core.LiveSessionConfig
import uk.co.mrsheep.halive.core.LiveSessionSettings

class LiveSessionConfigTest {

    @Test
    fun normalizeClampsBoundsAndEnforcesTargetBelowTrigger() {
        val defaults = LiveSessionConfig.normalize(64_000L, 32_000L)
        assertTrue(defaults.compressionEnabled)
        assertEquals(64_000L, defaults.compressionTriggerTokens)
        assertEquals(32_000L, defaults.compressionTargetTokens)

        // Too low values clamp up to safe minimums
        val tooLow = LiveSessionConfig.normalize(1_000L, 500L)
        assertEquals(LiveSessionConfig.MIN_TRIGGER_TOKENS, tooLow.compressionTriggerTokens)
        assertEquals(LiveSessionConfig.MIN_TARGET_TOKENS, tooLow.compressionTargetTokens)

        // Too high values clamp down to safe maximums
        val tooHigh = LiveSessionConfig.normalize(999_000L, 999_000L)
        assertEquals(LiveSessionConfig.MAX_TRIGGER_TOKENS, tooHigh.compressionTriggerTokens)
        assertEquals(LiveSessionConfig.MAX_TARGET_TOKENS, tooHigh.compressionTargetTokens)

        // Target >= trigger is automatically pulled below trigger by MIN_TRIGGER_TARGET_GAP
        val inverted = LiveSessionConfig.normalize(40_000L, 50_000L)
        assertEquals(40_000L, inverted.compressionTriggerTokens)
        assertEquals(40_000L - LiveSessionConfig.MIN_TRIGGER_TARGET_GAP, inverted.compressionTargetTokens)

        // Disabled flag preserved
        val disabled = LiveSessionConfig.normalize(96_000L, 48_000L, compressionEnabled = false)
        assertFalse(disabled.compressionEnabled)
        assertEquals(96_000L, disabled.compressionTriggerTokens)
        assertEquals(48_000L, disabled.compressionTargetTokens)
    }

    @Test
    fun saveLoadAndResetRoundTripViaSharedPreferences() {
        val backing = mutableMapOf<String, Any>()
        val editor = mock(SharedPreferences.Editor::class.java)
        `when`(editor.putBoolean(anyString(), anyBoolean())).thenAnswer { inv ->
            backing[inv.getArgument(0)] = inv.getArgument<Boolean>(1)
            editor
        }
        `when`(editor.putLong(anyString(), anyLong())).thenAnswer { inv ->
            backing[inv.getArgument(0)] = inv.getArgument<Long>(1)
            editor
        }

        val prefs = mock(SharedPreferences::class.java)
        `when`(prefs.edit()).thenReturn(editor)
        `when`(prefs.getBoolean(anyString(), anyBoolean())).thenAnswer { inv ->
            (backing[inv.getArgument(0)] as? Boolean) ?: inv.getArgument(1)
        }
        `when`(prefs.getLong(anyString(), anyLong())).thenAnswer { inv ->
            (backing[inv.getArgument(0)] as? Long) ?: inv.getArgument(1)
        }

        val ctx = mock(Context::class.java)
        `when`(ctx.applicationContext).thenReturn(ctx)
        `when`(ctx.getSharedPreferences(anyString(), anyInt())).thenReturn(prefs)

        // Initial read returns defaults (64k / 32k, enabled)
        val initial = LiveSessionConfig.getSettings(ctx)
        assertEquals(LiveSessionSettings(), initial)

        // Save custom values
        val saved = LiveSessionConfig.saveSettings(
            ctx,
            LiveSessionSettings(
                compressionEnabled = false,
                compressionTriggerTokens = 96_000L,
                compressionTargetTokens = 48_000L
            )
        )
        assertFalse(saved.compressionEnabled)
        assertEquals(96_000L, saved.compressionTriggerTokens)
        assertEquals(48_000L, saved.compressionTargetTokens)

        val reloaded = LiveSessionConfig.getSettings(ctx)
        assertEquals(saved, reloaded)

        // Reset restores defaults
        val reset = LiveSessionConfig.resetToDefaults(ctx)
        assertEquals(LiveSessionSettings(), reset)
        assertEquals(LiveSessionSettings(), LiveSessionConfig.getSettings(ctx))
    }
}
