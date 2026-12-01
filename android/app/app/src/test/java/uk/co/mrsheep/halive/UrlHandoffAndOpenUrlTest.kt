package uk.co.mrsheep.halive

import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.control.UiCommandBus
import uk.co.mrsheep.halive.services.bridge.BridgeHealthResult
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryItem
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryStatus
import uk.co.mrsheep.halive.services.bridge.BridgeSkillDetail
import uk.co.mrsheep.halive.services.bridge.BridgeSkillSummary
import uk.co.mrsheep.halive.services.control.AppControlRuntime
import uk.co.mrsheep.halive.services.control.LocalUiControlToolProvider
import uk.co.mrsheep.halive.services.control.PhoneUrlLauncher
import uk.co.mrsheep.halive.services.control.RedactedSettingsSnapshot
import uk.co.mrsheep.halive.services.mcp.FleetLink
import uk.co.mrsheep.halive.services.mcp.FleetUpdateNotification
import uk.co.mrsheep.halive.services.mcp.parseFleetLinks

class UrlHandoffAndOpenUrlTest {

    private class UrlTestRuntime : AppControlRuntime {
        override val uiCommandBus = UiCommandBus()
        val openedUrls = mutableListOf<String>()
        var nextError: Throwable? = null

        override fun getKnownSecrets(): List<String> = emptyList()
        override fun getLogs(): List<LogEntry> = emptyList()
        override fun triggerBargeIn(): Boolean = true
        override fun sendQuickMessage(text: String): Boolean = true
        override fun archiveTranscript(): Boolean = true

        override fun openUrlOnPhone(url: String): Result<String> {
            nextError?.let { return Result.failure(it) }
            openedUrls.add(url)
            return Result.success(url)
        }

        override suspend fun getMemoryStatus() = Result.success(BridgeMemoryStatus(true, 0))
        override suspend fun setBridgeMemoryEnabled(enabled: Boolean) = Result.success(BridgeMemoryStatus(enabled, 0))
        override suspend fun listMemoryItems(query: String, limit: Int) = Result.success(emptyList<BridgeMemoryItem>())
        override suspend fun forgetMemoryItem(itemId: String) = Result.success(true)
        override suspend fun listSkills(query: String?, locality: String?) = Result.success(emptyList<BridgeSkillSummary>())
        override suspend fun inspectSkill(skillName: String) = Result.failure<BridgeSkillDetail>(IllegalStateException("unused"))
        override fun listProfiles(): List<Profile> = emptyList()
        override fun getActiveProfileId(): String? = null
        override suspend fun createProfile(name: String, voice: String?, model: String?, systemPrompt: String?, thinkingLevel: String?) = Profile.createDefault()
        override suspend fun updateProfile(profile: Profile, name: String?, voice: String?, model: String?, systemPrompt: String?, thinkingLevel: String?, allowInterruptions: Boolean?, transcriptionLogging: Boolean?, autoStartChat: Boolean?, toolFilterMode: uk.co.mrsheep.halive.core.ToolFilterMode?, skillActivationMode: uk.co.mrsheep.halive.core.SkillActivationMode?) = profile
        override suspend fun duplicateProfile(profileId: String, newName: String) = Profile.createDefault()
        override suspend fun deleteProfile(profileId: String) = false
        override suspend fun toggleProfileSkill(profile: Profile, skillName: String, mode: String) = profile
        override fun getSettingsSnapshot() = RedactedSettingsSnapshot(
            themeMode = "dark", pairedBridgesCount = 1, enabledBridgesCount = 1, enabledBridgeNames = listOf("ws1"),
            bridgeAuthConfigured = true, geminiKeyConfigured = true, haConfigured = false,
            wakeWordEnabled = false, wakeWordMode = "off", cameraResolution = "720p",
            cameraFrameRate = "1", dummyToolsEnabled = false, saveReceivedAudio = false,
            incognitoMode = false, quickMessagesCount = 0
        )
        override fun updateWakeWordSettings(enabled: Boolean?, mode: String?) = "ok"
        override fun updateCameraSettings(resolution: String?, frameRate: String?) = "ok"
        override fun manageQuickMessages(action: String, label: String?, message: String?, id: String?) = Result.success("ok")
        override suspend fun testBridgeConnection() = Result.success(BridgeHealthResult(true, "ok", 1L))
        override fun toggleDebugOption(option: String, enabled: Boolean) = Result.success("ok")
    }

    @Test
    fun validateHttpUrlAcceptsHttpAndHttpsAndRejectsUnsafeSchemes() {
        val tailscale = "https://devbox.tail1234.ts.net:8443/reports/doc?id=7#top"
        assertEquals(tailscale, PhoneUrlLauncher.validateHttpUrl("  $tailscale  ").getOrThrow())
        assertEquals("http://localhost:3000/app", PhoneUrlLauncher.validateHttpUrl("http://localhost:3000/app").getOrThrow())

        assertTrue(PhoneUrlLauncher.validateHttpUrl("javascript:alert(1)").isFailure)
        assertTrue(PhoneUrlLauncher.validateHttpUrl("file:///etc/passwd").isFailure)
        assertTrue(PhoneUrlLauncher.validateHttpUrl("intent://scan/#Intent;end").isFailure)
        assertTrue(PhoneUrlLauncher.validateHttpUrl("https://").isFailure)
        assertTrue(PhoneUrlLauncher.validateHttpUrl("https://example.com/has space").isFailure)
        assertTrue(PhoneUrlLauncher.validateHttpUrl("   ").isFailure)
    }

    @Test
    fun openUrlLocalToolValidatesAndDispatchesToRuntime() = runBlocking {
        val runtime = UrlTestRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)
        val openUrl = tools["open_url"]!!

        val badScheme = openUrl.execute("open_url", mapOf("url" to JsonPrimitive("file:///data/local/tmp")))
        assertTrue(badScheme.isError == true)
        assertTrue(runtime.openedUrls.isEmpty())

        val target = "https://preview.tail1234.ts.net/app/42"
        val ok = openUrl.execute("open_url", mapOf("url" to JsonPrimitive(target)))
        assertFalse(ok.isError == true)
        assertEquals(listOf(target), runtime.openedUrls)
        assertTrue(ok.content.first().text!!.contains(target))
    }

    @Test
    fun fleetUpdateNotificationParsesLinksAndFormatsForVoiceWithoutDuplication() {
        val json = Json { ignoreUnknownKeys = true }
        val element = json.parseToJsonElement(
            """
            [
              {"url": "https://preview.tail1234.ts.net/spec", "label": "Design Spec"},
              {"url": "javascript:alert(1)", "label": "Bad"},
              {"url": "https://preview.tail1234.ts.net/spec", "label": "Duplicate"}
            ]
            """.trimIndent()
        )
        val links = parseFleetLinks(element)
        assertEquals(listOf(FleetLink("https://preview.tail1234.ts.net/spec", "Design Spec")), links)

        val withoutInlineBlock = FleetUpdateNotification(
            jobId = "job-1",
            handle = "S7",
            agent = "hermes",
            status = "completed",
            title = "Share doc",
            branch = null,
            conversationId = null,
            summary = "Shared a link.",
            links = links
        )
        val voice = withoutInlineBlock.formatForVoice()
        assertTrue(voice.contains("[Links for tools"))
        assertTrue(voice.contains("https://preview.tail1234.ts.net/spec"))

        val withInlineBlock = withoutInlineBlock.copy(
            summary = "Shared a link. [Links for tools — do not read URLs aloud: Design Spec -> https://preview.tail1234.ts.net/spec]"
        )
        val voiceDedup = withInlineBlock.formatForVoice()
        assertEquals(1, voiceDedup.split("[Links for tools").size - 1)
        assertEquals("Shared a link.", withInlineBlock.displaySummary())
    }
}
