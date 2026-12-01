package uk.co.mrsheep.halive.services.control

import android.content.Context
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.CameraConfig
import uk.co.mrsheep.halive.core.CameraFrameRate
import uk.co.mrsheep.halive.core.CameraResolution
import uk.co.mrsheep.halive.core.DebugConfig
import uk.co.mrsheep.halive.core.DummyToolsConfig
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.GlassesSshConfig
import uk.co.mrsheep.halive.core.HAConfig
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.PerformanceMode
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.QuickMessage
import uk.co.mrsheep.halive.core.QuickMessageConfig
import uk.co.mrsheep.halive.core.SecureTokenStorage
import uk.co.mrsheep.halive.core.SkillActivationMode
import uk.co.mrsheep.halive.core.ThemeConfig
import uk.co.mrsheep.halive.core.ToolFilterMode
import uk.co.mrsheep.halive.core.WakeWordConfig
import uk.co.mrsheep.halive.core.control.UiCommandBus
import uk.co.mrsheep.halive.services.bridge.BridgeHealthResult
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryItem
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryStatus
import uk.co.mrsheep.halive.services.bridge.BridgeSkillDetail
import uk.co.mrsheep.halive.services.bridge.BridgeSkillSummary
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureOutcome
import uk.co.mrsheep.halive.services.transcript.PhoneTranscriptBackupExporter
import java.util.UUID

/**
 * Android-backed [AppControlRuntime] bridging [LocalUiControlToolProvider] to
 * [HAGeminiApp], encrypted configs, [FleetBridgeClient], and [LiveSessionService].
 */
class AndroidAppControlRuntime(
    private val context: Context,
    private val logsProvider: () -> List<LogEntry>,
    private val sendTextAction: (String) -> Unit,
    private val archiveAction: () -> Boolean
) : AppControlRuntime {

    private val app: HAGeminiApp
        get() = context.applicationContext as HAGeminiApp

    private val bridgeClient: FleetBridgeClient
        get() = FleetBridgeClient.fromContext(context)

    override val uiCommandBus: UiCommandBus
        get() = app.uiCommandBus

    override fun getKnownSecrets(): List<String> {
        val oauth = runCatching { SecureTokenStorage(context).getTokens() }.getOrNull()
        return buildList {
            GeminiConfig.getApiKey(context)?.takeIf { it.isNotBlank() }?.let { add(it) }
            addAll(FleetConfig.getAllBearerTokens(context))
            GlassesSshConfig.getPrivateKeyForRedaction(context)?.let { add(it) }
            oauth?.accessToken?.takeIf { it.isNotBlank() }?.let { add(it) }
            oauth?.refreshToken?.takeIf { it.isNotBlank() }?.let { add(it) }
        }
    }

    override fun getLogs(): List<LogEntry> = logsProvider()

    override fun triggerBargeIn(): Boolean {
        sendTextAction("Hold on.")
        return true
    }

    override fun sendQuickMessage(text: String): Boolean {
        sendTextAction(text)
        return true
    }

    override fun archiveTranscript(): Boolean = archiveAction()

    override fun openUrlOnPhone(url: String): Result<String> = PhoneUrlLauncher.open(context, url)

    override suspend fun captureGlassesPhoto(caption: String?): GlassesCaptureOutcome =
        app.glassesCaptureCoordinator.requestCapture(spokenCaption = caption, source = "local_tool")

    override suspend fun backupLocalDatabase(share: Boolean): Result<LocalDatabaseBackupResult> =
        PhoneTranscriptBackupExporter.exportBackup(context, share = share)

    override suspend fun getMemoryStatus(): Result<BridgeMemoryStatus> =
        bridgeClient.getMemorySettings()

    override suspend fun setBridgeMemoryEnabled(enabled: Boolean): Result<BridgeMemoryStatus> =
        bridgeClient.setMemoryEnabled(enabled)

    override suspend fun listMemoryItems(query: String, limit: Int): Result<List<BridgeMemoryItem>> =
        bridgeClient.listMemoryItems(query = query, limit = limit)

    override suspend fun forgetMemoryItem(itemId: String): Result<Boolean> =
        bridgeClient.forgetMemoryItem(itemId)

    override suspend fun listSkills(query: String?, locality: String?): Result<List<BridgeSkillSummary>> = runCatching {
        val clients = app.getEnabledBridgeClients().map { it.second }
        if (clients.isEmpty()) {
            return@runCatching bridgeClient.listSkills(query = query, locality = locality).getOrThrow()
        }
        val results = coroutineScope {
            clients.map { c -> async { c.listSkills(query = query, locality = locality) } }.awaitAll()
        }
        val merged = results.flatMap { it.getOrDefault(emptyList()) }
        if (merged.isEmpty() && results.all { it.isFailure }) {
            throw results.first().exceptionOrNull() ?: IllegalStateException("All bridges failed listing skills")
        }
        merged
    }

    override suspend fun inspectSkill(skillName: String): Result<BridgeSkillDetail> = runCatching {
        val clients = app.getEnabledBridgeClients().map { it.second }
        if (clients.isEmpty()) {
            return@runCatching bridgeClient.getSkill(skillName).getOrThrow()
        }
        var lastError: Throwable? = null
        for (client in clients) {
            val res = client.getSkill(skillName)
            if (res.isSuccess) return@runCatching res.getOrThrow()
            lastError = res.exceptionOrNull()
        }
        throw lastError ?: IllegalStateException("Skill '$skillName' not found on any enabled bridge")
    }

    override fun listProfiles(): List<Profile> = app.profileService.getAllProfiles()

    override fun getActiveProfileId(): String? = app.profileService.getActiveProfileId()

    override suspend fun createProfile(
        name: String,
        voice: String?,
        model: String?,
        systemPrompt: String?,
        thinkingLevel: String?
    ): Profile {
        val base = Profile.createDefault().copy(
            id = UUID.randomUUID().toString(),
            name = name.trim()
        )
        val profile = base.copy(
            voice = voice ?: base.voice,
            model = model ?: base.model,
            systemPrompt = systemPrompt ?: base.systemPrompt,
            thinkingLevel = thinkingLevel ?: base.thinkingLevel
        )
        return app.profileService.createProfile(profile)
    }

    override suspend fun updateProfile(
        profile: Profile,
        name: String?,
        voice: String?,
        model: String?,
        systemPrompt: String?,
        thinkingLevel: String?,
        allowInterruptions: Boolean?,
        transcriptionLogging: Boolean?,
        autoStartChat: Boolean?,
        toolFilterMode: ToolFilterMode?,
        skillActivationMode: SkillActivationMode?
    ): Profile {
        val updated = profile.copy(
            name = name ?: profile.name,
            voice = voice ?: profile.voice,
            model = model ?: profile.model,
            systemPrompt = systemPrompt ?: profile.systemPrompt,
            thinkingLevel = thinkingLevel ?: profile.thinkingLevel,
            interruptable = allowInterruptions ?: profile.interruptable,
            enableTranscription = transcriptionLogging ?: profile.enableTranscription,
            autoStartChat = autoStartChat ?: profile.autoStartChat,
            toolFilterMode = toolFilterMode ?: profile.toolFilterMode,
            skillActivationMode = skillActivationMode ?: profile.skillActivationMode
        )
        return app.profileService.updateProfile(updated)
    }

    override suspend fun duplicateProfile(profileId: String, newName: String): Profile =
        app.profileService.duplicateProfile(profileId, newName)

    override suspend fun deleteProfile(profileId: String): Boolean =
        app.profileService.deleteProfile(profileId)

    override suspend fun toggleProfileSkill(profile: Profile, skillName: String, mode: String): Profile {
        val cleaned = skillName.trim()
        val (pinned, disabled) = when (mode.lowercase()) {
            "pin" -> (profile.pinnedSkills + cleaned) to (profile.disabledSkills - cleaned)
            "disable" -> (profile.pinnedSkills - cleaned) to (profile.disabledSkills + cleaned)
            else -> (profile.pinnedSkills - cleaned) to (profile.disabledSkills - cleaned)
        }
        return app.profileService.updateProfile(
            profile.copy(pinnedSkills = pinned, disabledSkills = disabled)
        )
    }

    override fun getSettingsSnapshot(): RedactedSettingsSnapshot {
        val wake = WakeWordConfig.getSettings(context)
        val cam = CameraConfig.getSettings(context)
        val qm = QuickMessageConfig(context)
        val wakeModeLabel = when {
            wake.threshold >= 0.58f -> "battery_saver"
            wake.threshold <= 0.47f -> "performance"
            else -> "balanced"
        }
        val paired = FleetConfig.getPairedBridges(context)
        val enabled = paired.filter { it.enabled }
        return RedactedSettingsSnapshot(
            themeMode = ThemeConfig.getThemeMode(context).name.lowercase(),
            pairedBridgesCount = paired.size,
            enabledBridgesCount = enabled.size,
            enabledBridgeNames = enabled.map { it.name.ifBlank { it.bridgeId } },
            bridgeAuthConfigured = paired.any { it.bridgePubkey.isNotBlank() || it.bearerToken.isNotBlank() },
            geminiKeyConfigured = GeminiConfig.isConfigured(context),
            haConfigured = HAConfig.isConfigured(context),
            wakeWordEnabled = wake.enabled,
            wakeWordMode = wakeModeLabel,
            cameraResolution = cam.resolution.name.lowercase(),
            cameraFrameRate = cam.frameRate.name.lowercase(),
            dummyToolsEnabled = DummyToolsConfig.isEnabled(context),
            saveReceivedAudio = DebugConfig.isSaveReceivedAudioEnabled(context),
            incognitoMode = FleetConfig.incognito(context),
            quickMessagesCount = qm.getQuickMessages().size
        )
    }

    override fun updateWakeWordSettings(enabled: Boolean?, mode: String?): String {
        val current = WakeWordConfig.getSettings(context)
        val perfMode = when (mode?.trim()?.lowercase()) {
            "battery_saver", "battery" -> PerformanceMode.BATTERY_SAVER
            "balanced" -> PerformanceMode.BALANCED
            "performance", "fast" -> PerformanceMode.PERFORMANCE
            else -> null
        }
        val next = current.copy(
            enabled = enabled ?: current.enabled,
            threshold = perfMode?.getThreshold() ?: current.threshold,
            threadCount = perfMode?.getThreadCount() ?: current.threadCount,
            executionMode = perfMode?.getExecutionMode() ?: current.executionMode,
            optimizationLevel = perfMode?.getOptimizationLevel() ?: current.optimizationLevel
        )
        WakeWordConfig.saveSettings(context, next)
        uiCommandBus.updateState { it.copy(wakeWordEnabled = next.enabled) }
        return "wake_word enabled=${next.enabled}, mode=${perfMode?.name?.lowercase() ?: "unchanged"}"
    }

    override fun updateCameraSettings(resolution: String?, frameRate: String?): String {
        val current = CameraConfig.getSettings(context)
        val nextRes = when (resolution?.trim()?.lowercase()) {
            "low", "512", "512p" -> CameraResolution.LOW
            "medium", "768", "768p" -> CameraResolution.MEDIUM
            "high", "1024", "1024p" -> CameraResolution.HIGH
            else -> current.resolution
        }
        val nextFps = when (frameRate?.trim()?.lowercase()) {
            "very_slow", "0.2", "0.2fps" -> CameraFrameRate.VERY_SLOW
            "slow", "0.5", "0.5fps" -> CameraFrameRate.SLOW
            "normal", "1", "1fps" -> CameraFrameRate.NORMAL
            else -> current.frameRate
        }
        val updated = current.copy(resolution = nextRes, frameRate = nextFps)
        CameraConfig.saveSettings(context, updated)
        return "camera resolution=${updated.resolution.displayName}, frameRate=${updated.frameRate.displayName}"
    }

    override fun manageQuickMessages(
        action: String,
        label: String?,
        message: String?,
        id: String?
    ): Result<String> = runCatching {
        val qm = QuickMessageConfig(context)
        when (action.lowercase()) {
            "list" -> qm.getQuickMessages().joinToString("; ") { "${it.id}: ${it.label} (${if (it.enabled) "on" else "off"})" }
                .ifBlank { "No quick messages configured." }
            "add" -> {
                val lbl = label?.trim().takeUnless { it.isNullOrBlank() }
                    ?: throw IllegalArgumentException("label is required for add")
                val msg = message?.trim().takeUnless { it.isNullOrBlank() }
                    ?: throw IllegalArgumentException("message is required for add")
                val newId = id?.trim()?.takeIf { it.isNotBlank() } ?: "qm_${UUID.randomUUID().toString().take(8)}"
                qm.addQuickMessage(QuickMessage(id = newId, label = lbl, message = msg, enabled = true))
                "Added quick message '$lbl' (id=$newId)"
            }
            "remove", "delete" -> {
                val targetId = id?.trim().takeUnless { it.isNullOrBlank() }
                    ?: throw IllegalArgumentException("id is required for remove")
                qm.deleteQuickMessage(targetId)
                "Removed quick message '$targetId'"
            }
            else -> throw IllegalArgumentException("Unsupported action '$action'. Use list, add, or remove.")
        }
    }

    private fun FleetConfig.PairedBridge.toBridgeStatusSummary(): BridgeStatusSummary =
        BridgeStatusSummary(
            bridgeId = bridgeId,
            name = name.ifBlank { bridgeId },
            url = url,
            enabled = enabled,
            authType = if (bridgePubkey.isNotBlank()) "ed25519" else if (bearerToken.isNotBlank()) "bearer" else "loopback",
            runtimes = runtimes,
            enabledRuntimes = enabledRuntimes.ifEmpty { runtimes }
        )

    override fun listBridges(): List<BridgeStatusSummary> {
        return FleetConfig.getPairedBridges(context).map { it.toBridgeStatusSummary() }
    }

    override fun setBridgeEnabled(bridgeQuery: String, enabled: Boolean): Result<BridgeStatusSummary> = runCatching {
        val target = FleetConfig.findBridgeByIdOrName(context, bridgeQuery)
            ?: throw IllegalArgumentException("Paired bridge '$bridgeQuery' not found.")
        val updated = FleetConfig.setBridgeEnabled(context, target.bridgeId, enabled)
            ?: throw IllegalStateException("Could not update bridge '${target.name}'.")
        app.reloadFleetConfig()
        updated.toBridgeStatusSummary()
    }

    override fun renameBridge(bridgeQuery: String, newName: String): Result<BridgeStatusSummary> = runCatching {
        val target = FleetConfig.findBridgeByIdOrName(context, bridgeQuery)
            ?: throw IllegalArgumentException("Paired bridge '$bridgeQuery' not found.")
        val updated = FleetConfig.renamePairedBridge(context, target.bridgeId, newName)
            ?: throw IllegalArgumentException("Invalid bridge name '$newName'.")
        app.reloadFleetConfig()
        updated.toBridgeStatusSummary()
    }

    override fun toggleBridgeRuntime(bridgeQuery: String, runtime: String, enabled: Boolean): Result<BridgeStatusSummary> = runCatching {
        val target = FleetConfig.findBridgeByIdOrName(context, bridgeQuery)
            ?: throw IllegalArgumentException("Paired bridge '$bridgeQuery' not found.")
        val updated = FleetConfig.setBridgeRuntimeEnabled(context, target.bridgeId, runtime, enabled).getOrThrow()
        app.reloadFleetConfig()
        updated.toBridgeStatusSummary()
    }

    override suspend fun testBridgeConnection(): Result<BridgeHealthResult> =
        bridgeClient.testHealth()

    override suspend fun testAllBridges(): List<Pair<BridgeStatusSummary, Result<BridgeHealthResult>>> = coroutineScope {
        val pairs = app.getEnabledBridgeClients()
        pairs.map { (bridge, client) ->
            async {
                bridge.toBridgeStatusSummary() to client.testHealth()
            }
        }.awaitAll()
    }

    override fun toggleDebugOption(option: String, enabled: Boolean): Result<String> = runCatching {
        when (option.lowercase()) {
            "dummy_tools" -> {
                DummyToolsConfig.setEnabled(context, enabled)
                uiCommandBus.updateState { it.copy(dummyToolsEnabled = enabled) }
                "dummy_tools=$enabled"
            }
            "save_received_audio" -> {
                DebugConfig.setSaveReceivedAudioEnabled(context, enabled)
                "save_received_audio=$enabled"
            }
            else -> throw IllegalArgumentException("Unknown debug option '$option'. Use dummy_tools or save_received_audio.")
        }
    }
}
