package uk.co.mrsheep.halive

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.core.Lane2ProviderCatalog
import uk.co.mrsheep.halive.core.LocalProfileRepository
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.SystemPromptConfig

class GeminiModelDefaultsTest {

    @Test
    fun defaultLiveModelIsGemini4Live() {
        assertEquals("gemini-4-live", SystemPromptConfig.DEFAULT_MODEL)
        assertEquals("gemini-4-live", Profile.createDefault().model)

        val geminiLane2 = Lane2ProviderCatalog.BUILTIN_DEFAULTS
            .first { it.providerId == Lane2ProviderCatalog.PROVIDER_GEMINI_LIVE }
        assertEquals("models/gemini-4-live", geminiLane2.defaultModel)
    }

    @Test
    fun supportsThinkingLevelCoversGemini31AndGemini4Live() {
        assertTrue(SystemPromptConfig.supportsThinkingLevel("gemini-4-live"))
        assertTrue(SystemPromptConfig.supportsThinkingLevel("models/gemini-4-live"))
        assertTrue(SystemPromptConfig.supportsThinkingLevel("gemini-4-live-translate"))
        assertTrue(SystemPromptConfig.supportsThinkingLevel("gemini-3.1-flash-live-preview"))
        assertTrue(SystemPromptConfig.supportsThinkingLevel("models/gemini-3.8-live"))

        assertFalse(SystemPromptConfig.supportsThinkingLevel("gemini-2.5-flash-native-audio-preview-12-2025"))
        assertFalse(SystemPromptConfig.supportsThinkingLevel("gemini-live-2.5-flash-preview"))
        assertFalse(SystemPromptConfig.supportsThinkingLevel("unknown-model"))
    }

    @Test
    fun legacyProfileMigrationUpgrades31PreviewOnlyOnceAndPreservesCustomModels() {
        val profiles = listOf(
            Profile.createDefault().copy(id = "p1", name = "Default", model = "gemini-3.1-flash-live-preview"),
            Profile.createDefault().copy(id = "p2", name = "Prefixed", model = "models/gemini-3.1-flash-live-preview"),
            Profile.createDefault().copy(id = "p3", name = "Legacy25", model = "gemini-2.5-flash-native-audio"),
            Profile.createDefault().copy(id = "p4", name = "Already4", model = "gemini-4-live")
        )

        val (migrated, changed) = LocalProfileRepository.migrateLegacyLiveModels(profiles)
        assertTrue(changed)
        assertEquals("gemini-4-live", migrated[0].model)
        assertEquals("gemini-4-live", migrated[1].model)
        assertEquals("gemini-2.5-flash-native-audio", migrated[2].model)
        assertEquals("gemini-4-live", migrated[3].model)

        val (_, changedAgain) = LocalProfileRepository.migrateLegacyLiveModels(migrated)
        assertFalse(changedAgain)
    }
}
