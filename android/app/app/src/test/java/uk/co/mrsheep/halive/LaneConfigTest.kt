package uk.co.mrsheep.halive

import android.content.Context
import android.content.SharedPreferences
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.mockito.ArgumentMatchers.anyInt
import org.mockito.ArgumentMatchers.anyString
import org.mockito.ArgumentMatchers.nullable
import org.mockito.Mockito.`when`
import org.mockito.Mockito.mock
import uk.co.mrsheep.halive.core.ConversationLane
import uk.co.mrsheep.halive.core.Lane2Settings
import uk.co.mrsheep.halive.core.LaneConfig
import uk.co.mrsheep.halive.services.pipecat.BoundedOutboundQueue
import uk.co.mrsheep.halive.services.pipecat.PipecatIceServerSpec
import uk.co.mrsheep.halive.services.pipecat.PipecatWebRtcConversationService

class LaneConfigTest {

    @After
    fun tearDown() {
        LaneConfig.setPrefsForTesting(null, null)
    }

    private fun createInMemoryPrefs(): SharedPreferences {
        val backing = mutableMapOf<String, Any?>()
        val editor = mock(SharedPreferences.Editor::class.java)
        `when`(editor.putString(anyString(), nullable(String::class.java))).thenAnswer { inv ->
            backing[inv.getArgument(0)] = inv.getArgument<String?>(1)
            editor
        }
        `when`(editor.putInt(anyString(), anyInt())).thenAnswer { inv ->
            backing[inv.getArgument(0)] = inv.getArgument<Int>(1)
            editor
        }
        `when`(editor.remove(anyString())).thenAnswer { inv ->
            backing.remove(inv.getArgument<String>(0))
            editor
        }

        val prefs = mock(SharedPreferences::class.java)
        `when`(prefs.edit()).thenReturn(editor)
        `when`(prefs.getString(anyString(), nullable(String::class.java))).thenAnswer { inv ->
            val key = inv.getArgument<String>(0)
            if (backing.containsKey(key)) backing[key] as? String else inv.getArgument(1)
        }
        `when`(prefs.getInt(anyString(), anyInt())).thenAnswer { inv ->
            (backing[inv.getArgument(0)] as? Int) ?: inv.getArgument(1)
        }
        return prefs
    }

    @Test
    fun defaultsToLane1AndFallsBackSafelyWhenLane2Unconfigured() {
        val prefs = createInMemoryPrefs()
        val securePrefs = createInMemoryPrefs()
        LaneConfig.setPrefsForTesting(prefs, securePrefs)
        val ctx = mock(Context::class.java)

        // Default is always Lane 1
        assertEquals(ConversationLane.LANE_1_GEMINI_DIRECT, LaneConfig.getSelectedLane(ctx))
        assertEquals(ConversationLane.LANE_1_GEMINI_DIRECT, LaneConfig.getEffectiveLane(ctx))
        assertFalse(LaneConfig.isLane2Configured(ctx))
        assertFalse(LaneConfig.isLane2Active(ctx))

        // Selecting Lane 2 without a valid URL still safely resolves to Lane 1
        LaneConfig.setSelectedLane(ctx, ConversationLane.LANE_2_PIPECAT)
        assertEquals(ConversationLane.LANE_2_PIPECAT, LaneConfig.getSelectedLane(ctx))
        assertEquals(ConversationLane.LANE_1_GEMINI_DIRECT, LaneConfig.getEffectiveLane(ctx))
        assertFalse(LaneConfig.isLane2Active(ctx))
    }

    @Test
    fun activatesLane2WhenValidUrlConfiguredAndSeparatesEncryptedTurnCredential() {
        val prefs = createInMemoryPrefs()
        val securePrefs = createInMemoryPrefs()
        LaneConfig.setPrefsForTesting(prefs, securePrefs)
        val ctx = mock(Context::class.java)

        val saved = LaneConfig.saveLane2Settings(
            ctx,
            Lane2Settings(
                serverUrl = "  https://pipecat.example.ts.net:8766/  ",
                providerId = "gemini_live",
                modelName = "models/gemini-3.1-flash-live-preview",
                voiceName = "Kore",
                cameraFps = 99,
                customIceServerUrl = "turn:turn.example.com:3478",
                customIceUsername = "u1",
                customIceCredential = "super-secret-turn-cred"
            )
        )

        assertEquals("https://pipecat.example.ts.net:8766", saved.serverUrl)
        assertEquals(Lane2Settings.MAX_CAMERA_FPS, saved.cameraFps)
        assertTrue(saved.isConfigured)

        // Credential is stored only in secure prefs, never plaintext prefs
        assertEquals("super-secret-turn-cred", securePrefs.getString("lane2_custom_ice_credential", null))
        assertEquals(null, prefs.getString("lane2_custom_ice_credential", null))

        // Switching to Lane 2 activates it cleanly without needing on-device Gemini key
        LaneConfig.setSelectedLane(ctx, ConversationLane.LANE_2_PIPECAT)
        assertTrue(LaneConfig.isLane2Configured(ctx))
        assertTrue(LaneConfig.isLane2Active(ctx))
        assertEquals(ConversationLane.LANE_2_PIPECAT, LaneConfig.getEffectiveLane(ctx))
        assertTrue(LaneConfig.isActiveLaneReady(ctx))

        val reloaded = LaneConfig.getLane2Settings(ctx)
        assertEquals(saved, reloaded)
    }

    @Test
    fun urlValidationRejectsNonHttpSchemesAndWhitespace() {
        assertTrue(LaneConfig.isValidServerUrl("http://192.168.1.50:8766"))
        assertTrue(LaneConfig.isValidServerUrl("https://lane2.example.com"))
        assertFalse(LaneConfig.isValidServerUrl(""))
        assertFalse(LaneConfig.isValidServerUrl("ws://192.168.1.50:8766"))
        assertFalse(LaneConfig.isValidServerUrl("http://"))
        assertFalse(LaneConfig.isValidServerUrl("http://bad host:8766"))
    }

    @Test
    fun boundedOutboundQueueDropsOldestEntriesAtCapacity() {
        val queue = BoundedOutboundQueue<String>(maxSize = 3)
        assertFalse(queue.enqueue("a"))
        assertFalse(queue.enqueue("b"))
        assertFalse(queue.enqueue("c"))
        assertTrue(queue.enqueue("d"))
        assertEquals(3, queue.size())
        assertEquals(listOf("b", "c", "d"), queue.drainAll())
        assertEquals(0, queue.size())
    }

    @Test
    fun mergedIceServersCombinesServerEphemeralTurnAndCustomOverrideWithDefaultFallback() {
        val emptyMerged = PipecatWebRtcConversationService.buildMergedIceServers(
            emptyList(),
            Lane2Settings()
        )
        assertEquals(1, emptyMerged.size)
        assertEquals(listOf("stun:stun.l.google.com:19302"), emptyMerged[0].urls)

        val merged = PipecatWebRtcConversationService.buildMergedIceServers(
            listOf(
                PipecatIceServerSpec(
                    urls = listOf("turn:turn.example.com:3478?transport=udp"),
                    username = "1700000600:dev_1",
                    credential = "hmac-cred"
                )
            ),
            Lane2Settings(
                customIceServerUrl = "stun:custom.example.com:3478, turns:custom.example.com:5349",
                customIceUsername = "custom-u",
                customIceCredential = "custom-p"
            )
        )
        assertEquals(2, merged.size)
        assertEquals("1700000600:dev_1", merged[0].username)
        assertEquals(
            listOf("stun:custom.example.com:3478", "turns:custom.example.com:5349"),
            merged[1].urls
        )
        assertEquals("custom-u", merged[1].username)
        assertEquals("custom-p", merged[1].credential)
    }

    @Test
    fun providerCatalogOrdersVenusFirstAndMergesLiveDiscoveryStatus() {
        val defaults = uk.co.mrsheep.halive.core.Lane2ProviderCatalog.buildSelectorOptions()
        assertEquals(
            listOf("", "realtime_venus", "minicpm_o", "gemini_live"),
            defaults.map { it.providerId }
        )

        val merged = uk.co.mrsheep.halive.core.Lane2ProviderCatalog.buildSelectorOptions(
            discovered = listOf(
                Triple("realtime_venus", "Realtime-Venus Omni (1st Native S2S)", true to "inclusionAI/Realtime-Venus-Omni"),
                Triple("minicpm_o", "MiniCPM-o 4.5 (2nd Native S2S)", false to "openbmb/MiniCPM-o-4_5"),
                Triple("gemini_live", "Google Gemini Live", true to "models/gemini-3.1-flash-live-preview")
            ),
            savedProviderId = "custom_s2s"
        )
        assertEquals(
            listOf("", "realtime_venus", "minicpm_o", "gemini_live", "custom_s2s"),
            merged.map { it.providerId }
        )
        assertTrue(merged[1].displayLabel.contains("Ready"))
        assertTrue(merged[2].displayLabel.contains("Not configured"))
        assertEquals(true, merged[1].configured)
        assertEquals(false, merged[2].configured)
    }
}
