package uk.co.mrsheep.halive

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.ProfileExportImport
import uk.co.mrsheep.halive.core.ProfileSource
import uk.co.mrsheep.halive.core.SkillActivationMode
import uk.co.mrsheep.halive.core.ToolFilterMode
import uk.co.mrsheep.halive.services.SharedProfile
import uk.co.mrsheep.halive.services.bridge.BridgeSkillSummary
import uk.co.mrsheep.halive.ui.skills.SkillsUiFormatter

class ProfileSchemaRoundTripTest {

    @Test
    fun jsonExportImportPreservesAllLegacyAndSkillPinningFields() {
        val original = Profile(
            id = "prof-1",
            name = "Field Specialist",
            systemPrompt = "Be concise and cite tools.",
            personality = "Calm and analytical",
            backgroundInfo = "Uses local phone harness",
            initialMessageToAgent = "Ready for shift.",
            model = "gemini-3.1-flash-live-preview",
            voice = "Charon",
            includeLiveContext = true,
            toolFilterMode = ToolFilterMode.SELECTED,
            selectedToolNames = setOf("web_search", "reddit_browse", "dispatch_task"),
            allowedModelCameras = setOf("camera.front_door"),
            enableTranscription = true,
            autoStartChat = true,
            interruptable = false,
            enableAffectiveDialog = true,
            enableProactivity = true,
            thinkingLevel = "medium",
            pinnedSkills = setOf("phone-vision-inspector", "transcript-memory-analyst"),
            disabledSkills = setOf("spotify-control"),
            skillActivationMode = SkillActivationMode.PINNED_ONLY,
            source = ProfileSource.SHARED,
            lastModified = "2026-12-01T12:00:00Z",
            modifiedBy = "mobile",
            schemaVersion = 2
        )

        val exportedJson = ProfileExportImport.exportProfiles(listOf(original))
        val importResult = ProfileExportImport.importProfiles(exportedJson, existingProfiles = emptyList()).getOrThrow()
        assertEquals(1, importResult.profiles.size)

        val restored = importResult.profiles.first()
        assertEquals(original.name, restored.name)
        assertEquals(original.systemPrompt, restored.systemPrompt)
        assertEquals(original.personality, restored.personality)
        assertEquals(original.backgroundInfo, restored.backgroundInfo)
        assertEquals(original.initialMessageToAgent, restored.initialMessageToAgent)
        assertEquals(original.model, restored.model)
        assertEquals(original.voice, restored.voice)
        assertEquals(original.includeLiveContext, restored.includeLiveContext)
        assertEquals(original.toolFilterMode, restored.toolFilterMode)
        assertEquals(original.selectedToolNames, restored.selectedToolNames)
        assertEquals(original.allowedModelCameras, restored.allowedModelCameras)
        assertEquals(original.enableTranscription, restored.enableTranscription)
        assertEquals(original.autoStartChat, restored.autoStartChat)
        assertEquals(original.interruptable, restored.interruptable)
        assertEquals(original.enableAffectiveDialog, restored.enableAffectiveDialog)
        assertEquals(original.enableProactivity, restored.enableProactivity)
        assertEquals(original.thinkingLevel, restored.thinkingLevel)
        assertEquals(original.pinnedSkills, restored.pinnedSkills)
        assertEquals(original.disabledSkills, restored.disabledSkills)
        assertEquals(original.skillActivationMode, restored.skillActivationMode)
    }

    @Test
    fun haSharedFormatAndFromSharedRoundTripPreservesMetadataAndSkills() {
        val original = Profile(
            id = "shared-42",
            name = "Home Ops",
            systemPrompt = "Manage home & fleet.",
            personality = "Warm",
            backgroundInfo = "Two-story house",
            initialMessageToAgent = "Hello",
            model = "gemini-2.5-flash-native-audio",
            voice = "Aoede",
            includeLiveContext = true,
            toolFilterMode = ToolFilterMode.SELECTED,
            selectedToolNames = setOf("HassTurnOn", "manage_skills"),
            allowedModelCameras = setOf("camera.porch"),
            enableTranscription = true,
            autoStartChat = false,
            interruptable = true,
            enableAffectiveDialog = true,
            enableProactivity = true,
            thinkingLevel = "high",
            pinnedSkills = setOf("app-ui-control", "fleet-coordinator"),
            disabledSkills = setOf("deep-research"),
            skillActivationMode = SkillActivationMode.ALL,
            source = ProfileSource.SHARED,
            lastModified = "2026-12-01T14:00:00Z",
            modifiedBy = "ha-sync",
            schemaVersion = 2
        )

        val sharedMap = original.toSharedFormat()
        assertEquals(listOf("app-ui-control", "fleet-coordinator"), sharedMap["pinned_skills"])
        assertEquals(listOf("deep-research"), sharedMap["disabled_skills"])
        assertEquals("ALL", sharedMap["skill_activation_mode"])
        assertEquals(true, sharedMap["enable_affective_dialog"])
        assertEquals(true, sharedMap["enable_proactivity"])

        val sharedDto = SharedProfile(
            id = original.id,
            name = original.name,
            systemPrompt = original.systemPrompt,
            personality = original.personality,
            backgroundInfo = original.backgroundInfo,
            model = original.model,
            voice = original.voice,
            toolFilterMode = original.toolFilterMode.name,
            selectedTools = original.selectedToolNames.toList(),
            allowedModelCameras = original.allowedModelCameras.toList(),
            includeLiveContext = original.includeLiveContext,
            enableTranscription = original.enableTranscription,
            autoStartChat = original.autoStartChat,
            initialMessage = original.initialMessageToAgent,
            interruptable = original.interruptable,
            enableAffectiveDialog = original.enableAffectiveDialog,
            enableProactivity = original.enableProactivity,
            thinkingLevel = original.thinkingLevel,
            pinnedSkills = original.pinnedSkills.toList(),
            disabledSkills = original.disabledSkills.toList(),
            skillActivationMode = original.skillActivationMode.name,
            lastModified = original.lastModified,
            modifiedBy = original.modifiedBy,
            schemaVersion = original.schemaVersion
        )

        val roundTripped = Profile.fromShared(sharedDto)
        assertEquals(ProfileSource.SHARED, roundTripped.source)
        assertEquals(original.lastModified, roundTripped.lastModified)
        assertEquals(original.modifiedBy, roundTripped.modifiedBy)
        assertEquals(original.schemaVersion, roundTripped.schemaVersion)
        assertEquals(original.pinnedSkills, roundTripped.pinnedSkills)
        assertEquals(original.disabledSkills, roundTripped.disabledSkills)
        assertEquals(original.skillActivationMode, roundTripped.skillActivationMode)
        assertEquals(original.enableAffectiveDialog, roundTripped.enableAffectiveDialog)
        assertEquals(original.enableProactivity, roundTripped.enableProactivity)
    }

    @Test
    fun skillsUiFormatterComputesBadgesHealthAndActivationState() {
        val profile = Profile(
            name = "Pax",
            pinnedSkills = setOf("phone-vision-inspector"),
            disabledSkills = setOf("spotify-control")
        )
        val vision = BridgeSkillSummary(
            name = "phone-vision-inspector",
            description = "Camera inspection",
            locality = "on-device",
            defaultActive = false,
            ready = true
        )
        val spotify = BridgeSkillSummary(
            name = "spotify-control",
            description = "Music control",
            locality = "local-bridge",
            defaultActive = false,
            ready = false,
            missingMcp = listOf("ddg-search")
        )
        val ui = BridgeSkillSummary(
            name = "app-ui-control",
            description = "Voice UI",
            locality = "on-device",
            defaultActive = true,
            ready = true
        )

        assertEquals("Pinned", SkillsUiFormatter.activationStateLabel(vision, profile))
        assertEquals("Disabled", SkillsUiFormatter.activationStateLabel(spotify, profile))
        assertEquals("Default", SkillsUiFormatter.activationStateLabel(ui, profile))
        assertEquals("ON-DEVICE", SkillsUiFormatter.localityBadge(vision.locality))
        assertEquals("Ready", SkillsUiFormatter.dependencyHealthLabel(vision))
        assertTrue(SkillsUiFormatter.dependencyHealthLabel(spotify).contains("ddg-search"))

        val onDeviceOnly = SkillsUiFormatter.filterSkills(listOf(vision, spotify, ui), localityFilter = "on-device")
        assertEquals(2, onDeviceOnly.size)
    }
}
