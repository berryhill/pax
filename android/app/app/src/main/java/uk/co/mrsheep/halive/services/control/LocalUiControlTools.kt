package uk.co.mrsheep.halive.services.control

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.SecretRedactor
import uk.co.mrsheep.halive.core.SkillActivationMode
import uk.co.mrsheep.halive.core.ToolFilterMode
import uk.co.mrsheep.halive.core.control.PaxSheet
import uk.co.mrsheep.halive.core.control.PaxTab
import uk.co.mrsheep.halive.core.control.UiCommand
import uk.co.mrsheep.halive.core.control.UiCommandBus
import uk.co.mrsheep.halive.services.LocalTool
import uk.co.mrsheep.halive.services.bridge.BridgeHealthResult
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryItem
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryStatus
import uk.co.mrsheep.halive.services.bridge.BridgeSkillDetail
import uk.co.mrsheep.halive.services.bridge.BridgeSkillSummary
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureErrorCode
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureOutcome
import uk.co.mrsheep.halive.services.mcp.McpInputSchema
import uk.co.mrsheep.halive.services.mcp.McpProperty
import uk.co.mrsheep.halive.services.mcp.McpTool
import uk.co.mrsheep.halive.services.mcp.ToolCallResult
import uk.co.mrsheep.halive.services.mcp.ToolContent
import uk.co.mrsheep.halive.ui.DebugLogFilter
import uk.co.mrsheep.halive.ui.DebugLogFormatter

data class RedactedSettingsSnapshot(
    val themeMode: String,
    val pairedBridgesCount: Int,
    val enabledBridgesCount: Int,
    val enabledBridgeNames: List<String>,
    val bridgeAuthConfigured: Boolean,
    val geminiKeyConfigured: Boolean,
    val haConfigured: Boolean,
    val wakeWordEnabled: Boolean,
    val wakeWordMode: String,
    val cameraResolution: String,
    val cameraFrameRate: String,
    val dummyToolsEnabled: Boolean,
    val saveReceivedAudio: Boolean,
    val incognitoMode: Boolean,
    val quickMessagesCount: Int
)

data class BridgeStatusSummary(
    val bridgeId: String,
    val name: String,
    val url: String,
    val enabled: Boolean,
    val authType: String,
    val runtimes: List<String> = emptyList(),
    val enabledRuntimes: List<String> = runtimes
)

data class LocalDatabaseBackupResult(
    val fileName: String,
    val exportLocation: String,
    val sizeBytes: Long,
    val snapshotMethod: String,
    val integrityCheck: String,
    val sessionCount: Int,
    val turnCount: Int,
    val shareSheetOpened: Boolean
)

/**
 * Decoupled runtime contract used by [LocalUiControlToolProvider] so all voice UI
 * control tools can execute headlessly when backgrounded and be unit-tested cleanly on JVM.
 */
interface AppControlRuntime {
    val uiCommandBus: UiCommandBus
    fun getKnownSecrets(): List<String>
    fun getLogs(): List<LogEntry>

    // Session & media actions
    fun triggerBargeIn(): Boolean
    fun sendQuickMessage(text: String): Boolean
    fun archiveTranscript(): Boolean
    fun openUrlOnPhone(url: String): Result<String> =
        Result.failure(UnsupportedOperationException("Opening URLs on the phone is not configured in this runtime."))
    suspend fun captureGlassesPhoto(caption: String? = null): GlassesCaptureOutcome =
        GlassesCaptureOutcome.Failed(
            code = GlassesCaptureErrorCode.SDK_UNAVAILABLE,
            errorMessage = "Meta glasses capture is not configured in this runtime.",
            recoveryInstruction = "No photo was taken. Pair your Ray-Ban Meta glasses with this Pixel and try again."
        )

    // Memory & bridge actions
    suspend fun backupLocalDatabase(share: Boolean = false): Result<LocalDatabaseBackupResult> =
        Result.failure(UnsupportedOperationException("Local database backup is not configured in this runtime."))
    suspend fun getMemoryStatus(): Result<BridgeMemoryStatus>
    suspend fun setBridgeMemoryEnabled(enabled: Boolean): Result<BridgeMemoryStatus>
    suspend fun listMemoryItems(query: String, limit: Int): Result<List<BridgeMemoryItem>>
    suspend fun forgetMemoryItem(itemId: String): Result<Boolean>

    // Skills actions
    suspend fun listSkills(query: String?, locality: String?): Result<List<BridgeSkillSummary>>
    suspend fun inspectSkill(skillName: String): Result<BridgeSkillDetail>

    // Profile actions
    fun listProfiles(): List<Profile>
    fun getActiveProfileId(): String?
    suspend fun createProfile(
        name: String,
        voice: String?,
        model: String?,
        systemPrompt: String?,
        thinkingLevel: String?
    ): Profile
    suspend fun updateProfile(
        profile: Profile,
        name: String?,
        voice: String?,
        model: String?,
        systemPrompt: String?,
        thinkingLevel: String?,
        allowInterruptions: Boolean?,
        transcriptionLogging: Boolean?,
        autoStartChat: Boolean?,
        toolFilterMode: ToolFilterMode? = null,
        skillActivationMode: SkillActivationMode? = null
    ): Profile
    suspend fun duplicateProfile(profileId: String, newName: String): Profile
    suspend fun deleteProfile(profileId: String): Boolean
    suspend fun toggleProfileSkill(profile: Profile, skillName: String, mode: String): Profile

    // Settings & diagnostics actions
    fun getSettingsSnapshot(): RedactedSettingsSnapshot
    fun updateWakeWordSettings(enabled: Boolean?, mode: String?): String
    fun updateCameraSettings(resolution: String?, frameRate: String?): String
    fun manageQuickMessages(action: String, label: String?, message: String?, id: String?): Result<String>
    fun listBridges(): List<BridgeStatusSummary> = emptyList()
    fun setBridgeEnabled(bridgeQuery: String, enabled: Boolean): Result<BridgeStatusSummary> =
        Result.failure(UnsupportedOperationException("Multi-bridge toggle is not configured in this runtime."))
    fun renameBridge(bridgeQuery: String, newName: String): Result<BridgeStatusSummary> =
        Result.failure(UnsupportedOperationException("Multi-bridge rename is not configured in this runtime."))
    fun toggleBridgeRuntime(bridgeQuery: String, runtime: String, enabled: Boolean): Result<BridgeStatusSummary> =
        Result.failure(UnsupportedOperationException("Bridge runtime toggle is not configured in this runtime."))
    suspend fun testBridgeConnection(): Result<BridgeHealthResult>
    suspend fun testAllBridges(): List<Pair<BridgeStatusSummary, Result<BridgeHealthResult>>> = emptyList()
    fun toggleDebugOption(option: String, enabled: Boolean): Result<String>
}

/**
 * Modular provider suite for Issue #19: registers domain-scoped local voice UI control
 * tools covering all 6 categories while keeping declarations compact, strictly redacted,
 * and confirmation-gated for destructive/disruptive operations.
 */
object LocalUiControlToolProvider {

    val CONFIRMATION_REQUIRED_TOOLS = setOf(
        "delete_profile",
        "clear_transcript",
        "forget_memory_item",
        "restart_session"
    )

    fun buildAll(runtime: AppControlRuntime): Map<String, LocalTool> = buildMap {
        putAll(navigationTools(runtime))
        putAll(sessionAndMediaTools(runtime))
        putAll(historyAndMemoryTools(runtime))
        putAll(fleetAndRoomTools(runtime))
        putAll(profileAndSkillTools(runtime))
        putAll(settingsAndDiagnosticsTools(runtime))
    }

    // ==================== 1. Inspection & Navigation ====================

    fun navigationTools(runtime: AppControlRuntime): Map<String, LocalTool> = mapOf(
        "get_app_state" to LocalTool(
            definition = McpTool(
                name = "get_app_state",
                description = "Inspect current Pax app UI state (active tab, open sheet, active profile, orb/call state, camera/PiP state, active fleet jobs, wake-word, theme, connected bridges).",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { _, _ ->
                val snap = runtime.uiCommandBus.state.value
                val secrets = runtime.getKnownSecrets()
                okJson(
                    buildJsonObject {
                        put("active_tab", snap.activeTab.name.lowercase())
                        put("open_sheet", snap.openSheet.name.lowercase())
                        put("active_profile_id", snap.activeProfileId ?: "")
                        put("active_profile_name", SecretRedactor.redact(snap.activeProfileName, secrets))
                        put("active_voice", snap.activeVoice)
                        put("active_model", snap.activeModel)
                        put("orb_state", snap.orbState.name.lowercase())
                        put("is_session_active", snap.isSessionActive)
                        put("call_duration_sec", snap.callDurationSec)
                        put("is_camera_enabled", snap.isCameraEnabled)
                        put("camera_facing", snap.cameraFacing.lowercase())
                        put("active_video_source", snap.activeVideoSource)
                        put("active_jobs_count", snap.activeJobsCount)
                        put("wake_word_enabled", snap.wakeWordEnabled)
                        put("enabled_bridges_count", snap.enabledBridgesCount)
                        put("connected_bridges_count", snap.connectedBridgesCount)
                        put(
                            "enabled_bridges",
                            buildJsonArray {
                                snap.enabledBridgeNames.forEach {
                                    add(kotlinx.serialization.json.JsonPrimitive(SecretRedactor.redact(it, secrets)))
                                }
                            }
                        )
                        put(
                            "connected_bridges",
                            buildJsonArray {
                                snap.connectedBridgeNames.forEach {
                                    add(kotlinx.serialization.json.JsonPrimitive(SecretRedactor.redact(it, secrets)))
                                }
                            }
                        )
                        put("theme_mode", snap.themeMode.lowercase())
                        snap.activeSkillName?.let { put("active_skill", it) }
                        put("dummy_tools_enabled", snap.dummyToolsEnabled)
                        put("is_foregrounded", snap.isForegrounded)
                    }.toString()
                )
            }
        ),
        "navigate_ui" to LocalTool(
            definition = McpTool(
                name = "navigate_ui",
                description = "Navigate to a Pax tab (voice, history, fleet, profiles, settings) and/or open a sheet (video_picker, job_detail, profile_editor, memory, debug_logs, skills_inspector, transcript_reader, none).",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "tab" to McpProperty("string", "Target tab: voice, history, fleet, profiles, or settings"),
                        "sheet" to McpProperty("string", "Optional sheet: video_picker, job_detail, profile_editor, memory, debug_logs, skills_inspector, transcript_reader, or none"),
                        "target_id" to McpProperty("string", "Optional item ID for job_detail, profile_editor, or transcript_reader")
                    )
                )
            ),
            execute = { _, args ->
                val tabRaw = args.str("tab")
                val sheetRaw = args.str("sheet")
                val targetId = args.str("target_id")
                if (tabRaw == null && sheetRaw == null) {
                    return@LocalTool errJson("Provide tab and/or sheet.")
                }
                val parsedTab = tabRaw?.let { parseTab(it) }
                if (tabRaw != null && parsedTab == null) {
                    return@LocalTool errJson("Unknown tab '$tabRaw'. Use voice, history, fleet, profiles, or settings.")
                }
                val parsedSheet = sheetRaw?.let { parseSheet(it) }
                if (sheetRaw != null && parsedSheet == null) {
                    return@LocalTool errJson("Unknown sheet '$sheetRaw'.")
                }
                parsedTab?.let {
                    runtime.uiCommandBus.updateState { s -> s.copy(activeTab = it) }
                    runtime.uiCommandBus.emit(UiCommand.NavigateTab(it))
                }
                parsedSheet?.let {
                    if (it == PaxSheet.NONE) {
                        runtime.uiCommandBus.updateState { s -> s.copy(openSheet = PaxSheet.NONE) }
                        runtime.uiCommandBus.emit(UiCommand.CloseSheet)
                    } else {
                        runtime.uiCommandBus.updateState { s -> s.copy(openSheet = it) }
                        runtime.uiCommandBus.emit(UiCommand.OpenSheet(it, targetId))
                    }
                }
                okJson(
                    buildJsonObject {
                        put("ok", true)
                        put("apply_mode", "hot_apply")
                        parsedTab?.let { put("tab", it.name.lowercase()) }
                        parsedSheet?.let { put("sheet", it.name.lowercase()) }
                        targetId?.let { put("target_id", it) }
                    }.toString()
                )
            }
        ),
        "toggle_theme" to LocalTool(
            definition = McpTool(
                name = "toggle_theme",
                description = "Switch or toggle Pax visual theme (dark, light, or system).",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "mode" to McpProperty("string", "Optional theme mode: dark, light, or system")
                    )
                )
            ),
            execute = { _, args ->
                val mode = args.str("mode")?.lowercase()
                if (mode != null && mode !in setOf("dark", "light", "system")) {
                    return@LocalTool errJson("Invalid theme mode '$mode'. Use dark, light, or system.")
                }
                runtime.uiCommandBus.emit(UiCommand.ToggleTheme(mode))
                okJson(
                    buildJsonObject {
                        put("ok", true)
                        put("apply_mode", "hot_apply")
                        put("mode", mode ?: "toggled")
                    }.toString()
                )
            }
        ),
        "open_url" to LocalTool(
            definition = McpTool(
                name = "open_url",
                description = "Open an http or https URL directly on the user's phone in a browser tab (Chrome Custom Tabs with browser fallback). Use when the user asks to open a link on their phone.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "url" to McpProperty("string", "Exact http:// or https:// URL to open on the phone")
                    ),
                    required = listOf("url")
                )
            ),
            execute = { _, args ->
                val rawUrl = args.str("url")
                    ?: return@LocalTool errJson("url is required.")
                val validated = PhoneUrlLauncher.validateHttpUrl(rawUrl).getOrElse { err ->
                    return@LocalTool errJson(err.message ?: "Invalid URL.")
                }
                runtime.openUrlOnPhone(validated).fold(
                    onSuccess = { openedUrl ->
                        okJson(
                            buildJsonObject {
                                put("ok", true)
                                put("apply_mode", "hot_apply")
                                put("url", openedUrl)
                            }.toString()
                        )
                    },
                    onFailure = { err ->
                        errJson("Failed to open URL on phone: ${err.message ?: "unknown error"}")
                    }
                )
            }
        )
    )

    // ==================== 2. Session, Media & Barge-In ====================

    fun sessionAndMediaTools(runtime: AppControlRuntime): Map<String, LocalTool> = mapOf(
        "toggle_camera" to LocalTool(
            definition = McpTool(
                name = "toggle_camera",
                description = "Turn the phone camera preview on or off during a session.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("enabled" to McpProperty("boolean", "true to enable, false to disable; omit to toggle"))
                )
            ),
            execute = { _, args ->
                val enabled = args.bool("enabled")
                runtime.uiCommandBus.emit(UiCommand.ToggleCamera(enabled))
                okJson(buildJsonObject { put("ok", true); put("apply_mode", "hot_apply"); put("requested_enabled", enabled?.toString() ?: "toggle") }.toString())
            }
        ),
        "flip_camera" to LocalTool(
            definition = McpTool(
                name = "flip_camera",
                description = "Flip between front and rear device cameras.",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { _, _ ->
                runtime.uiCommandBus.emit(UiCommand.FlipCamera)
                okJson("""{"ok":true,"apply_mode":"hot_apply","action":"flip_camera"}""")
            }
        ),
        "select_video_source" to LocalTool(
            definition = McpTool(
                name = "select_video_source",
                description = "Select video source: off, front, rear, or a Home Assistant camera entity ID/name.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("source" to McpProperty("string", "off, front, rear, or HA camera name/entity_id")),
                    required = listOf("source")
                )
            ),
            execute = { _, args ->
                val source = args.str("source") ?: return@LocalTool errJson("source is required.")
                runtime.uiCommandBus.emit(UiCommand.SelectVideoSource(source))
                okJson(buildJsonObject { put("ok", true); put("apply_mode", "hot_apply"); put("source", source) }.toString())
            }
        ),
        "trigger_barge_in" to LocalTool(
            definition = McpTool(
                name = "trigger_barge_in",
                description = "Interrupt current model audio playback (barge-in).",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { _, _ ->
                val ok = runtime.triggerBargeIn()
                runtime.uiCommandBus.emit(UiCommand.TriggerBargeIn)
                okJson(buildJsonObject { put("ok", ok); put("apply_mode", "hot_apply") }.toString())
            }
        ),
        "archive_transcript" to LocalTool(
            definition = McpTool(
                name = "archive_transcript",
                description = "Archive the current live conversation transcript into on-device History.",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { _, _ ->
                val ok = runtime.archiveTranscript()
                runtime.uiCommandBus.emit(UiCommand.ArchiveTranscript)
                okJson(buildJsonObject { put("ok", ok); put("apply_mode", "hot_apply"); put("archived", ok) }.toString())
            }
        ),
        "clear_transcript" to LocalTool(
            definition = McpTool(
                name = "clear_transcript",
                description = "Clear the active screen transcript. Requires confirmed=true after user confirmation.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("confirmed" to McpProperty("boolean", "Must be true after explicit user confirmation"))
                )
            ),
            execute = { _, args ->
                if (args.bool("confirmed") != true) {
                    return@LocalTool confirmationRequired("clear_transcript", "Clearing the active transcript requires confirmed=true after asking the user.")
                }
                runtime.uiCommandBus.emit(UiCommand.ClearTranscript)
                okJson("""{"ok":true,"apply_mode":"hot_apply","cleared":true}""")
            }
        ),
        "send_quick_message" to LocalTool(
            definition = McpTool(
                name = "send_quick_message",
                description = "Send a text message or quick-message chip into the active voice session.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("text" to McpProperty("string", "Message text to send")),
                    required = listOf("text")
                )
            ),
            execute = { _, args ->
                val text = args.str("text") ?: return@LocalTool errJson("text is required.")
                val ok = runtime.sendQuickMessage(text)
                runtime.uiCommandBus.emit(UiCommand.SendQuickMessage(text))
                okJson(buildJsonObject { put("ok", ok); put("apply_mode", "hot_apply") }.toString())
            }
        ),
        "restart_session" to LocalTool(
            definition = McpTool(
                name = "restart_session",
                description = "Gracefully restart the live Gemini session. Requires confirmed=true.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("confirmed" to McpProperty("boolean", "Must be true after explicit user confirmation"))
                )
            ),
            execute = { _, args ->
                if (args.bool("confirmed") != true) {
                    return@LocalTool confirmationRequired("restart_session", "Restarting the live session interrupts the call and requires confirmed=true.")
                }
                val cmd = UiCommand.RestartSession
                val reconnect = runtime.uiCommandBus.requiresSessionReconnect(cmd)
                runtime.uiCommandBus.emit(cmd)
                okJson(buildJsonObject { put("ok", true); put("apply_mode", "graceful_reconnect"); put("requires_reconnect", reconnect) }.toString())
            }
        ),
        "capture_glasses_photo" to LocalTool(
            definition = McpTool(
                name = "capture_glasses_photo",
                description = "Capture a single still photo from paired Ray-Ban Meta glasses locally on the Pixel, pair it with an optional spoken caption, and queue it for atomic SSH delivery to the fleet inbox. Works locally even when the fleet bridge is unreachable.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "caption" to McpProperty("string", "Optional spoken caption or context describing what the wearer is looking at")
                    )
                )
            ),
            execute = { _, args ->
                val caption = args.str("caption")
                when (val outcome = runtime.captureGlassesPhoto(caption)) {
                    is GlassesCaptureOutcome.CapturedLocally -> okJson(
                        buildJsonObject {
                            put("ok", true)
                            put("capture_id", outcome.captureId)
                            put("caption", outcome.caption)
                            put("local_status", outcome.localStatus)
                            put("delivery_status", outcome.deliveryStatus)
                            put("deduplicated", outcome.deduplicated)
                            put("spoken_feedback", outcome.spokenFeedback)
                        }.toString()
                    )
                    is GlassesCaptureOutcome.DeduplicatedInFlight -> okJson(
                        buildJsonObject {
                            put("ok", true)
                            put("capture_id", outcome.captureId)
                            put("local_status", outcome.localStatus)
                            put("delivery_status", outcome.deliveryStatus)
                            put("deduplicated", outcome.deduplicated)
                            put("spoken_feedback", outcome.spokenFeedback)
                        }.toString()
                    )
                    is GlassesCaptureOutcome.DeduplicatedRecent -> okJson(
                        buildJsonObject {
                            put("ok", true)
                            put("capture_id", outcome.captureId)
                            put("local_status", outcome.localStatus)
                            put("delivery_status", outcome.deliveryStatus)
                            put("deduplicated", outcome.deduplicated)
                            put("spoken_feedback", outcome.spokenFeedback)
                        }.toString()
                    )
                    is GlassesCaptureOutcome.Failed -> ToolCallResult(
                        isError = true,
                        content = listOf(
                            ToolContent(
                                type = "text",
                                text = buildJsonObject {
                                    put("ok", false)
                                    put("error_code", outcome.code.name.lowercase())
                                    put("error", outcome.errorMessage)
                                    put("local_status", outcome.localStatus)
                                    put("delivery_status", outcome.deliveryStatus)
                                    put("deduplicated", outcome.deduplicated)
                                    put("recovery_instruction", outcome.recoveryInstruction)
                                    put("spoken_feedback", outcome.spokenFeedback)
                                }.toString()
                            )
                        )
                    )
                }
            }
        )
    )

    // ==================== 3. History & Memory ====================

    fun historyAndMemoryTools(runtime: AppControlRuntime): Map<String, LocalTool> = mapOf(
        "open_history_transcript" to LocalTool(
            definition = McpTool(
                name = "open_history_transcript",
                description = "Open a saved phone conversation transcript in the History Reader sheet.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("session_id" to McpProperty("string", "Session ID or 'latest' / 'previous'")),
                    required = listOf("session_id")
                )
            ),
            execute = { _, args ->
                val id = args.str("session_id") ?: return@LocalTool errJson("session_id is required.")
                runtime.uiCommandBus.emit(UiCommand.OpenHistoryTranscript(id))
                okJson(buildJsonObject { put("ok", true); put("apply_mode", "hot_apply"); put("session_id", id) }.toString())
            }
        ),
        "star_transcript" to LocalTool(
            definition = McpTool(
                name = "star_transcript",
                description = "Star or unstar a saved conversation transcript.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "session_id" to McpProperty("string", "Session ID"),
                        "starred" to McpProperty("boolean", "true to star, false to unstar")
                    ),
                    required = listOf("session_id", "starred")
                )
            ),
            execute = { _, args ->
                val id = args.str("session_id") ?: return@LocalTool errJson("session_id is required.")
                val starred = args.bool("starred") ?: return@LocalTool errJson("starred boolean is required.")
                runtime.uiCommandBus.emit(UiCommand.StarTranscript(id, starred))
                okJson(buildJsonObject { put("ok", true); put("session_id", id); put("starred", starred) }.toString())
            }
        ),
        "backup_local_database" to LocalTool(
            definition = McpTool(
                name = "backup_local_database",
                description = "Create an integrity-verified snapshot of the phone's local SQLite transcript database and export it headlessly to Downloads/Pax (optionally opening the Android ShareSheet).",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "share" to McpProperty("boolean", "Optional: set true to also open the Android ShareSheet after saving to Downloads (default false)")
                    )
                )
            ),
            execute = { _, args ->
                val share = args.bool("share") ?: false
                runtime.backupLocalDatabase(share = share).fold(
                    onSuccess = { res ->
                        okJson(
                            buildJsonObject {
                                put("ok", true)
                                put("file_name", res.fileName)
                                put("export_location", res.exportLocation)
                                put("size_bytes", res.sizeBytes)
                                put("snapshot_method", res.snapshotMethod)
                                put("integrity_check", res.integrityCheck)
                                put("session_count", res.sessionCount)
                                put("turn_count", res.turnCount)
                                put("share_sheet_opened", res.shareSheetOpened)
                            }.toString()
                        )
                    },
                    onFailure = { err ->
                        errJson("Failed to back up local transcript database: ${err.message ?: "unknown error"}")
                    }
                )
            }
        ),
        "get_memory_status" to LocalTool(
            definition = McpTool(
                name = "get_memory_status",
                description = "Read Always-On Bridge Memory (SQLite v2) status and item count.",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { _, _ ->
                runtime.getMemoryStatus().fold(
                    onSuccess = { st ->
                        okJson(
                            buildJsonObject {
                                put("memory_enabled", st.enabled)
                                st.recordCount?.let { put("record_count", it) }
                                put("ttl_days", 30)
                                put("redaction_enabled", true)
                            }.toString()
                        )
                    },
                    onFailure = { errJson("Failed reading memory status: ${it.message}") }
                )
            }
        ),
        "toggle_bridge_memory" to LocalTool(
            definition = McpTool(
                name = "toggle_bridge_memory",
                description = "Enable or pause Always-On Bridge Memory (SQLite v2).",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("enabled" to McpProperty("boolean", "true to enable, false to pause")),
                    required = listOf("enabled")
                )
            ),
            execute = { _, args ->
                val enabled = args.bool("enabled") ?: return@LocalTool errJson("enabled boolean is required.")
                runtime.setBridgeMemoryEnabled(enabled).fold(
                    onSuccess = { st -> okJson(buildJsonObject { put("ok", true); put("memory_enabled", st.enabled) }.toString()) },
                    onFailure = { errJson("Failed updating bridge memory: ${it.message}") }
                )
            }
        ),
        "list_memory_items" to LocalTool(
            definition = McpTool(
                name = "list_memory_items",
                description = "List or search saved Always-On Bridge Memory records (secret-redacted).",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "query" to McpProperty("string", "Optional keyword filter"),
                        "limit" to McpProperty("integer", "Max items to return (default 20)")
                    )
                )
            ),
            execute = { _, args ->
                val query = args.str("query").orEmpty()
                val limit = (args.int("limit") ?: 20).coerceIn(1, 50)
                val secrets = runtime.getKnownSecrets()
                runtime.listMemoryItems(query, limit).fold(
                    onSuccess = { items ->
                        okJson(
                            buildJsonObject {
                                put("count", items.size)
                                put(
                                    "items",
                                    buildJsonArray {
                                        for (item in items) {
                                            add(
                                                buildJsonObject {
                                                    put("id", item.id)
                                                    put("kind", item.kind)
                                                    put("text", SecretRedactor.redact(item.text, secrets))
                                                    put("created_at", item.createdAt)
                                                }
                                            )
                                        }
                                    }
                                )
                            }.toString()
                        )
                    },
                    onFailure = { errJson("Failed listing memory items: ${it.message}") }
                )
            }
        ),
        "forget_memory_item" to LocalTool(
            definition = McpTool(
                name = "forget_memory_item",
                description = "Permanently delete a saved bridge memory item by ID. Requires confirmed=true.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "item_id" to McpProperty("string", "Memory item ID to delete"),
                        "confirmed" to McpProperty("boolean", "Must be true after explicit user confirmation")
                    ),
                    required = listOf("item_id")
                )
            ),
            execute = { _, args ->
                val itemId = args.str("item_id") ?: return@LocalTool errJson("item_id is required.")
                if (args.bool("confirmed") != true) {
                    return@LocalTool confirmationRequired("forget_memory_item", "Deleting memory item '$itemId' is permanent and requires confirmed=true.")
                }
                runtime.forgetMemoryItem(itemId).fold(
                    onSuccess = { okJson(buildJsonObject { put("ok", true); put("forgotten", it); put("item_id", itemId) }.toString()) },
                    onFailure = { errJson("Failed forgetting memory item: ${it.message}") }
                )
            }
        )
    )

    // ==================== 4. Fleet & Rooms ====================

    fun fleetAndRoomTools(runtime: AppControlRuntime): Map<String, LocalTool> = mapOf(
        "inspect_fleet_job" to LocalTool(
            definition = McpTool(
                name = "inspect_fleet_job",
                description = "Open the Job Detail bottom sheet on-screen for a background fleet job.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("job_id" to McpProperty("string", "Job or session ID")),
                    required = listOf("job_id")
                )
            ),
            execute = { _, args ->
                val jobId = args.str("job_id") ?: return@LocalTool errJson("job_id is required.")
                runtime.uiCommandBus.emit(UiCommand.InspectFleetJob(jobId))
                okJson(buildJsonObject { put("ok", true); put("apply_mode", "hot_apply"); put("job_id", jobId) }.toString())
            }
        ),
        "open_fleet_room" to LocalTool(
            definition = McpTool(
                name = "open_fleet_room",
                description = "Navigate to the Fleet tab and focus a multi-agent voice room.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("room_id" to McpProperty("string", "Optional room ID"))
                )
            ),
            execute = { _, args ->
                val roomId = args.str("room_id")
                runtime.uiCommandBus.emit(UiCommand.OpenFleetRoom(roomId))
                okJson(buildJsonObject { put("ok", true); put("apply_mode", "hot_apply"); roomId?.let { put("room_id", it) } }.toString())
            }
        ),
        "interrupt_fleet_room" to LocalTool(
            definition = McpTool(
                name = "interrupt_fleet_room",
                description = "Interrupt an active multi-agent voice room turn.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("room_id" to McpProperty("string", "Optional room ID"))
                )
            ),
            execute = { _, args ->
                val roomId = args.str("room_id")
                runtime.uiCommandBus.emit(UiCommand.InterruptFleetRoom(roomId))
                okJson(buildJsonObject { put("ok", true); put("apply_mode", "hot_apply"); roomId?.let { put("room_id", it) } }.toString())
            }
        )
    )

    // ==================== 5. Profiles, Tools & Skills ====================

    fun profileAndSkillTools(runtime: AppControlRuntime): Map<String, LocalTool> = mapOf(
        "list_profiles" to LocalTool(
            definition = McpTool(
                name = "list_profiles",
                description = "List all Pax personality profiles with active indicator, voice, model, and pinned skills.",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { _, _ ->
                val activeId = runtime.getActiveProfileId()
                val profiles = runtime.listProfiles()
                okJson(
                    buildJsonObject {
                        put("count", profiles.size)
                        put(
                            "profiles",
                            buildJsonArray {
                                for (p in profiles) {
                                    add(
                                        buildJsonObject {
                                            put("id", p.id)
                                            put("name", p.name)
                                            put("active", p.id == activeId)
                                            put("voice", p.voice)
                                            put("model", p.model)
                                            put("thinking_level", p.thinkingLevel)
                                            put("skill_activation_mode", p.skillActivationMode.name.lowercase())
                                            put("pinned_skills", buildJsonArray { p.pinnedSkills.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) } })
                                        }
                                    )
                                }
                            }
                        )
                    }.toString()
                )
            }
        ),
        "get_profile" to LocalTool(
            definition = McpTool(
                name = "get_profile",
                description = "Inspect full configuration of a Pax profile by ID or name.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("profile" to McpProperty("string", "Profile ID or name")),
                    required = listOf("profile")
                )
            ),
            execute = { _, args ->
                val query = args.str("profile") ?: return@LocalTool errJson("profile is required.")
                val found = resolveProfile(runtime.listProfiles(), query)
                    ?: return@LocalTool errJson("Profile '$query' not found.")
                okJson(
                    buildJsonObject {
                        put("id", found.id)
                        put("name", found.name)
                        put("voice", found.voice)
                        put("model", found.model)
                        put("thinking_level", found.thinkingLevel)
                        put("interruptable", found.interruptable)
                        put("enable_transcription", found.enableTranscription)
                        put("auto_start_chat", found.autoStartChat)
                        put("tool_filter_mode", found.toolFilterMode.name.lowercase())
                        put("skill_activation_mode", found.skillActivationMode.name.lowercase())
                        put("pinned_skills", buildJsonArray { found.pinnedSkills.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) } })
                        put("disabled_skills", buildJsonArray { found.disabledSkills.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) } })
                        put("system_prompt_preview", found.systemPrompt.take(400))
                    }.toString()
                )
            }
        ),
        "switch_profile" to LocalTool(
            definition = McpTool(
                name = "switch_profile",
                description = "Switch active Pax profile by ID or name (triggers graceful session reload).",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("profile" to McpProperty("string", "Profile ID or name")),
                    required = listOf("profile")
                )
            ),
            execute = { _, args ->
                val query = args.str("profile") ?: return@LocalTool errJson("profile is required.")
                val found = resolveProfile(runtime.listProfiles(), query)
                    ?: return@LocalTool errJson("Profile '$query' not found.")
                val cmd = UiCommand.SwitchProfile(found.id, found.name)
                val reconnect = runtime.uiCommandBus.requiresSessionReconnect(cmd)
                runtime.uiCommandBus.emit(cmd)
                okJson(
                    buildJsonObject {
                        put("ok", true)
                        put("profile_id", found.id)
                        put("profile_name", found.name)
                        put("apply_mode", "graceful_reconnect")
                        put("requires_reconnect", reconnect)
                    }.toString()
                )
            }
        ),
        "create_profile" to LocalTool(
            definition = McpTool(
                name = "create_profile",
                description = "Create a new Pax personality profile.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "name" to McpProperty("string", "Profile display name"),
                        "voice" to McpProperty("string", "Optional Gemini voice name"),
                        "model" to McpProperty("string", "Optional Gemini Live model ID"),
                        "system_prompt" to McpProperty("string", "Optional system prompt"),
                        "thinking_level" to McpProperty("string", "Optional: minimal, low, medium, high")
                    ),
                    required = listOf("name")
                )
            ),
            execute = { _, args ->
                val name = args.str("name") ?: return@LocalTool errJson("name is required.")
                val created = runtime.createProfile(
                    name = name,
                    voice = args.str("voice"),
                    model = args.str("model"),
                    systemPrompt = args.str("system_prompt"),
                    thinkingLevel = args.str("thinking_level")
                )
                okJson(buildJsonObject { put("ok", true); put("id", created.id); put("name", created.name); put("voice", created.voice) }.toString())
            }
        ),
        "update_profile" to LocalTool(
            definition = McpTool(
                name = "update_profile",
                description = "Update fields on an existing Pax profile.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "profile" to McpProperty("string", "Profile ID or name"),
                        "name" to McpProperty("string", "New display name"),
                        "voice" to McpProperty("string", "Voice name"),
                        "model" to McpProperty("string", "Model ID"),
                        "system_prompt" to McpProperty("string", "System prompt"),
                        "thinking_level" to McpProperty("string", "minimal, low, medium, or high"),
                        "allow_interruptions" to McpProperty("boolean", "Barge-in toggle"),
                        "transcription_logging" to McpProperty("boolean", "Transcript logging toggle"),
                        "auto_start_chat" to McpProperty("boolean", "Auto-start chat toggle"),
                        "tool_filter_mode" to McpProperty("string", "Tool filtering mode: all or selected"),
                        "skill_activation_mode" to McpProperty("string", "Skill activation mode: default, pinned_only, or all")
                    ),
                    required = listOf("profile")
                )
            ),
            execute = { _, args ->
                val query = args.str("profile") ?: return@LocalTool errJson("profile is required.")
                val found = resolveProfile(runtime.listProfiles(), query)
                    ?: return@LocalTool errJson("Profile '$query' not found.")
                val toolFilterRaw = args.str("tool_filter_mode")
                val parsedToolFilter = toolFilterRaw?.let { raw ->
                    when (raw.trim().lowercase()) {
                        "all" -> ToolFilterMode.ALL
                        "selected" -> ToolFilterMode.SELECTED
                        else -> return@LocalTool errJson("Invalid tool_filter_mode '$raw'. Use all or selected.")
                    }
                }
                val skillModeRaw = args.str("skill_activation_mode")
                val parsedSkillMode = skillModeRaw?.let { raw ->
                    when (raw.trim().lowercase()) {
                        "default" -> SkillActivationMode.DEFAULT
                        "pinned_only", "pinned" -> SkillActivationMode.PINNED_ONLY
                        "all" -> SkillActivationMode.ALL
                        else -> return@LocalTool errJson("Invalid skill_activation_mode '$raw'. Use default, pinned_only, or all.")
                    }
                }
                val updated = runtime.updateProfile(
                    profile = found,
                    name = args.str("name"),
                    voice = args.str("voice"),
                    model = args.str("model"),
                    systemPrompt = args.str("system_prompt"),
                    thinkingLevel = args.str("thinking_level"),
                    allowInterruptions = args.bool("allow_interruptions"),
                    transcriptionLogging = args.bool("transcription_logging"),
                    autoStartChat = args.bool("auto_start_chat"),
                    toolFilterMode = parsedToolFilter,
                    skillActivationMode = parsedSkillMode
                )
                okJson(
                    buildJsonObject {
                        put("ok", true)
                        put("id", updated.id)
                        put("name", updated.name)
                        put("voice", updated.voice)
                        put("tool_filter_mode", updated.toolFilterMode.name.lowercase())
                        put("skill_activation_mode", updated.skillActivationMode.name.lowercase())
                    }.toString()
                )
            }
        ),
        "preview_voice" to LocalTool(
            definition = McpTool(
                name = "preview_voice",
                description = "Play a voice audio preview via the Fleet bridge.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("voice_name" to McpProperty("string", "Gemini voice name, e.g. Aoede, Puck, Charon")),
                    required = listOf("voice_name")
                )
            ),
            execute = { _, args ->
                val voice = args.str("voice_name") ?: return@LocalTool errJson("voice_name is required.")
                runtime.uiCommandBus.emit(UiCommand.PreviewVoice(voice))
                okJson(buildJsonObject { put("ok", true); put("voice_name", voice); put("apply_mode", "hot_apply") }.toString())
            }
        ),
        "test_profile" to LocalTool(
            definition = McpTool(
                name = "test_profile",
                description = "Validate a profile's model, voice, prompt, and skill configuration.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("profile" to McpProperty("string", "Profile ID or name")),
                    required = listOf("profile")
                )
            ),
            execute = { _, args ->
                val query = args.str("profile") ?: return@LocalTool errJson("profile is required.")
                val found = resolveProfile(runtime.listProfiles(), query)
                    ?: return@LocalTool errJson("Profile '$query' not found.")
                runtime.uiCommandBus.emit(UiCommand.TestProfile(found.id))
                val warnings = buildList {
                    if (found.systemPrompt.isBlank()) add("systemPrompt is blank")
                    if (found.voice.isBlank()) add("voice is blank")
                    if (found.model.isBlank()) add("model is blank")
                    val overlap = found.pinnedSkills.intersect(found.disabledSkills)
                    if (overlap.isNotEmpty()) add("skills both pinned and disabled: ${overlap.joinToString()}")
                }
                okJson(
                    buildJsonObject {
                        put("ok", warnings.isEmpty())
                        put("profile_id", found.id)
                        put("profile_name", found.name)
                        put("warnings", buildJsonArray { warnings.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) } })
                    }.toString()
                )
            }
        ),
        "duplicate_profile" to LocalTool(
            definition = McpTool(
                name = "duplicate_profile",
                description = "Duplicate an existing Pax profile.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "profile" to McpProperty("string", "Source profile ID or name"),
                        "new_name" to McpProperty("string", "Optional name for the copy")
                    ),
                    required = listOf("profile")
                )
            ),
            execute = { _, args ->
                val query = args.str("profile") ?: return@LocalTool errJson("profile is required.")
                val found = resolveProfile(runtime.listProfiles(), query)
                    ?: return@LocalTool errJson("Profile '$query' not found.")
                val newName = args.str("new_name") ?: "${found.name} Copy"
                val copy = runtime.duplicateProfile(found.id, newName)
                okJson(buildJsonObject { put("ok", true); put("id", copy.id); put("name", copy.name) }.toString())
            }
        ),
        "delete_profile" to LocalTool(
            definition = McpTool(
                name = "delete_profile",
                description = "Delete a Pax profile permanently. Requires confirmed=true.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "profile" to McpProperty("string", "Profile ID or name"),
                        "confirmed" to McpProperty("boolean", "Must be true after explicit user confirmation")
                    ),
                    required = listOf("profile")
                )
            ),
            execute = { _, args ->
                val query = args.str("profile") ?: return@LocalTool errJson("profile is required.")
                val found = resolveProfile(runtime.listProfiles(), query)
                    ?: return@LocalTool errJson("Profile '$query' not found.")
                if (args.bool("confirmed") != true) {
                    return@LocalTool confirmationRequired("delete_profile", "Deleting profile '${found.name}' is permanent and requires confirmed=true.")
                }
                val deleted = runtime.deleteProfile(found.id)
                okJson(buildJsonObject { put("ok", deleted); put("deleted", deleted); put("profile_name", found.name) }.toString())
            }
        ),
        "list_skills" to LocalTool(
            definition = McpTool(
                name = "list_skills",
                description = "List indexed phone-harness and bridge skills with locality and tags.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "query" to McpProperty("string", "Optional search filter"),
                        "locality" to McpProperty("string", "Optional filter: on-device, local-bridge, remote-fleet")
                    )
                )
            ),
            execute = { _, args ->
                runtime.listSkills(args.str("query"), args.str("locality")).fold(
                    onSuccess = { list ->
                        okJson(
                            buildJsonObject {
                                put("count", list.size)
                                put(
                                    "skills",
                                    buildJsonArray {
                                        for (s in list) {
                                            add(
                                                buildJsonObject {
                                                    put("name", s.name)
                                                    put("description", s.description)
                                                    put("category", s.category)
                                                    put("source", s.source)
                                                }
                                            )
                                        }
                                    }
                                )
                            }.toString()
                        )
                    },
                    onFailure = { errJson("Failed listing skills: ${it.message}") }
                )
            }
        ),
        "inspect_skill" to LocalTool(
            definition = McpTool(
                name = "inspect_skill",
                description = "Inspect a skill's metadata and instructions from the bridge.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("skill_name" to McpProperty("string", "Skill name")),
                    required = listOf("skill_name")
                )
            ),
            execute = { _, args ->
                val name = args.str("skill_name") ?: return@LocalTool errJson("skill_name is required.")
                runtime.inspectSkill(name).fold(
                    onSuccess = { d ->
                        okJson(
                            buildJsonObject {
                                put("name", d.name)
                                put("description", d.description)
                                put("category", d.category)
                                put("source", d.source)
                                put("content_preview", d.content.take(1500))
                            }.toString()
                        )
                    },
                    onFailure = { errJson("Failed inspecting skill '$name': ${it.message}") }
                )
            }
        ),
        "toggle_profile_skill" to LocalTool(
            definition = McpTool(
                name = "toggle_profile_skill",
                description = "Pin, unpin, or disable a skill on a Pax profile.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "profile" to McpProperty("string", "Profile ID or name (defaults to active profile)"),
                        "skill_name" to McpProperty("string", "Skill name"),
                        "mode" to McpProperty("string", "pin, unpin, or disable")
                    ),
                    required = listOf("skill_name", "mode")
                )
            ),
            execute = { _, args ->
                val skillName = args.str("skill_name") ?: return@LocalTool errJson("skill_name is required.")
                val mode = args.str("mode")?.lowercase() ?: return@LocalTool errJson("mode is required.")
                if (mode !in setOf("pin", "unpin", "disable")) {
                    return@LocalTool errJson("Invalid mode '$mode'. Use pin, unpin, or disable.")
                }
                val profileQuery = args.str("profile") ?: runtime.getActiveProfileId()
                    ?: return@LocalTool errJson("No active profile found.")
                val found = resolveProfile(runtime.listProfiles(), profileQuery)
                    ?: return@LocalTool errJson("Profile '$profileQuery' not found.")
                val updated = runtime.toggleProfileSkill(found, skillName, mode)
                okJson(
                    buildJsonObject {
                        put("ok", true)
                        put("profile_name", updated.name)
                        put("skill_name", skillName)
                        put("mode", mode)
                        put("pinned_skills", buildJsonArray { updated.pinnedSkills.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) } })
                        put("disabled_skills", buildJsonArray { updated.disabledSkills.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) } })
                    }.toString()
                )
            }
        ),
        "invoke_skill" to LocalTool(
            definition = McpTool(
                name = "invoke_skill",
                description = "Activate/display a specialist skill badge on the Pax UI.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf("skill_name" to McpProperty("string", "Skill name")),
                    required = listOf("skill_name")
                )
            ),
            execute = { _, args ->
                val name = args.str("skill_name") ?: return@LocalTool errJson("skill_name is required.")
                runtime.uiCommandBus.updateState { it.copy(activeSkillName = name) }
                runtime.uiCommandBus.emit(UiCommand.InvokeSkill(name))
                okJson(buildJsonObject { put("ok", true); put("active_skill", name); put("apply_mode", "hot_apply") }.toString())
            }
        )
    )

    // ==================== 6. Settings & Diagnostics ====================

    fun settingsAndDiagnosticsTools(runtime: AppControlRuntime): Map<String, LocalTool> = mapOf(
        "get_settings" to LocalTool(
            definition = McpTool(
                name = "get_settings",
                description = "Read current Pax app settings (strictly secret-redacted; never exposes API keys, OAuth tokens, or Bearer tokens).",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { _, _ ->
                val s = runtime.getSettingsSnapshot()
                val secrets = runtime.getKnownSecrets()
                okJson(
                    buildJsonObject {
                        put("theme_mode", s.themeMode)
                        put("paired_bridges_count", s.pairedBridgesCount)
                        put("enabled_bridges_count", s.enabledBridgesCount)
                        put(
                            "enabled_bridges",
                            buildJsonArray {
                                s.enabledBridgeNames.forEach {
                                    add(kotlinx.serialization.json.JsonPrimitive(SecretRedactor.redact(it, secrets)))
                                }
                            }
                        )
                        put("bridge_auth_configured", s.bridgeAuthConfigured)
                        put("gemini_key_configured", s.geminiKeyConfigured)
                        put("ha_configured", s.haConfigured)
                        put("wake_word_enabled", s.wakeWordEnabled)
                        put("wake_word_mode", s.wakeWordMode)
                        put("camera_resolution", s.cameraResolution)
                        put("camera_frame_rate", s.cameraFrameRate)
                        put("dummy_tools_enabled", s.dummyToolsEnabled)
                        put("save_received_audio", s.saveReceivedAudio)
                        put("incognito_mode", s.incognitoMode)
                        put("quick_messages_count", s.quickMessagesCount)
                    }.toString()
                )
            }
        ),
        "update_wake_word_settings" to LocalTool(
            definition = McpTool(
                name = "update_wake_word_settings",
                description = "Update wake-word enabled toggle and/or performance mode (battery_saver, balanced, performance).",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "enabled" to McpProperty("boolean", "Enable or disable wake-word detection"),
                        "mode" to McpProperty("string", "battery_saver, balanced, or performance")
                    )
                )
            ),
            execute = { _, args ->
                val summary = runtime.updateWakeWordSettings(args.bool("enabled"), args.str("mode"))
                okJson(buildJsonObject { put("ok", true); put("apply_mode", "hot_apply"); put("summary", summary) }.toString())
            }
        ),
        "update_camera_settings" to LocalTool(
            definition = McpTool(
                name = "update_camera_settings",
                description = "Update camera stream resolution (low, medium, high) and/or frame_rate (very_slow, slow, normal).",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "resolution" to McpProperty("string", "low, medium, or high"),
                        "frame_rate" to McpProperty("string", "very_slow, slow, or normal")
                    )
                )
            ),
            execute = { _, args ->
                val summary = runtime.updateCameraSettings(args.str("resolution"), args.str("frame_rate"))
                okJson(buildJsonObject { put("ok", true); put("apply_mode", "hot_apply"); put("summary", summary) }.toString())
            }
        ),
        "manage_quick_messages" to LocalTool(
            definition = McpTool(
                name = "manage_quick_messages",
                description = "List, add, or remove Quick Message chips.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "action" to McpProperty("string", "list, add, or remove"),
                        "label" to McpProperty("string", "Chip label (for add)"),
                        "message" to McpProperty("string", "Message text (for add)"),
                        "id" to McpProperty("string", "Quick message ID (for remove)")
                    ),
                    required = listOf("action")
                )
            ),
            execute = { _, args ->
                val action = args.str("action")?.lowercase() ?: return@LocalTool errJson("action is required.")
                runtime.manageQuickMessages(action, args.str("label"), args.str("message"), args.str("id")).fold(
                    onSuccess = { msg -> okJson(buildJsonObject { put("ok", true); put("result", msg) }.toString()) },
                    onFailure = { errJson(it.message ?: "Quick message operation failed") }
                )
            }
        ),
        "list_bridges" to LocalTool(
            definition = McpTool(
                name = "list_bridges",
                description = "List all paired Fleet MCP bridges, their enabled state, auth type, and live connection status.",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { _, _ ->
                val bridges = runtime.listBridges()
                val connectedNames = runtime.uiCommandBus.state.value.connectedBridgeNames.toSet()
                val secrets = runtime.getKnownSecrets()
                okJson(
                    buildJsonObject {
                        put("count", bridges.size)
                        put("enabled_count", bridges.count { it.enabled })
                        put(
                            "bridges",
                            buildJsonArray {
                                for (b in bridges) {
                                    add(
                                        buildJsonObject {
                                            put("bridge_id", b.bridgeId)
                                            put("name", SecretRedactor.redact(b.name, secrets))
                                            put("url", SecretRedactor.redact(b.url, secrets))
                                            put("enabled", b.enabled)
                                            put("connected", b.name in connectedNames || b.bridgeId in connectedNames)
                                            put("auth_type", b.authType)
                                            put(
                                                "runtimes",
                                                buildJsonArray {
                                                    b.runtimes.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) }
                                                }
                                            )
                                            put(
                                                "enabled_runtimes",
                                                buildJsonArray {
                                                    b.enabledRuntimes.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) }
                                                }
                                            )
                                        }
                                    )
                                }
                            }
                        )
                    }.toString()
                )
            }
        ),
        "set_bridge_enabled" to LocalTool(
            definition = McpTool(
                name = "set_bridge_enabled",
                description = "Enable or disable a paired Fleet MCP bridge by machine name or bridge_id. Takes effect immediately without restarting the call.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "bridge" to McpProperty("string", "Machine name or bridge_id"),
                        "enabled" to McpProperty("boolean", "true to enable simultaneous connection, false to disable")
                    ),
                    required = listOf("bridge", "enabled")
                )
            ),
            execute = { _, args ->
                val bridgeQuery = args.str("bridge") ?: return@LocalTool errJson("bridge is required.")
                val enabled = args.bool("enabled") ?: return@LocalTool errJson("enabled boolean is required.")
                val secrets = runtime.getKnownSecrets()
                runtime.setBridgeEnabled(bridgeQuery, enabled).fold(
                    onSuccess = { updated ->
                        okJson(
                            buildJsonObject {
                                put("ok", true)
                                put("bridge_id", updated.bridgeId)
                                put("name", SecretRedactor.redact(updated.name, secrets))
                                put("enabled", updated.enabled)
                                put("apply_mode", "hot_apply")
                            }.toString()
                        )
                    },
                    onFailure = { errJson(SecretRedactor.redact(it.message ?: "Failed updating bridge enabled state", secrets)) }
                )
            }
        ),
        "rename_bridge" to LocalTool(
            definition = McpTool(
                name = "rename_bridge",
                description = "Rename a paired Fleet MCP bridge by machine name or bridge_id.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "bridge" to McpProperty("string", "Current machine name or bridge_id"),
                        "new_name" to McpProperty("string", "New display name for the paired bridge")
                    ),
                    required = listOf("bridge", "new_name")
                )
            ),
            execute = { _, args ->
                val bridgeQuery = args.str("bridge") ?: return@LocalTool errJson("bridge is required.")
                val newName = args.str("new_name") ?: return@LocalTool errJson("new_name is required.")
                val secrets = runtime.getKnownSecrets()
                runtime.renameBridge(bridgeQuery, newName).fold(
                    onSuccess = { updated ->
                        okJson(
                            buildJsonObject {
                                put("ok", true)
                                put("bridge_id", updated.bridgeId)
                                put("name", SecretRedactor.redact(updated.name, secrets))
                                put("apply_mode", "hot_apply")
                            }.toString()
                        )
                    },
                    onFailure = { errJson(SecretRedactor.redact(it.message ?: "Failed renaming bridge", secrets)) }
                )
            }
        ),
        "toggle_bridge_runtime" to LocalTool(
            definition = McpTool(
                name = "toggle_bridge_runtime",
                description = "Enable or disable a specific runtime (e.g. agy or hermes) on a paired Fleet MCP bridge.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "bridge" to McpProperty("string", "Machine name or bridge_id"),
                        "runtime" to McpProperty("string", "Runtime name to toggle (e.g. agy, hermes)"),
                        "enabled" to McpProperty("boolean", "true to enable runtime, false to disable")
                    ),
                    required = listOf("bridge", "runtime", "enabled")
                )
            ),
            execute = { _, args ->
                val bridgeQuery = args.str("bridge") ?: return@LocalTool errJson("bridge is required.")
                val runtimeName = args.str("runtime") ?: return@LocalTool errJson("runtime is required.")
                val enabled = args.bool("enabled") ?: return@LocalTool errJson("enabled boolean is required.")
                val secrets = runtime.getKnownSecrets()
                runtime.toggleBridgeRuntime(bridgeQuery, runtimeName, enabled).fold(
                    onSuccess = { updated ->
                        okJson(
                            buildJsonObject {
                                put("ok", true)
                                put("bridge_id", updated.bridgeId)
                                put("name", SecretRedactor.redact(updated.name, secrets))
                                put("runtime", runtimeName.trim().lowercase())
                                put("enabled", enabled)
                                put(
                                    "enabled_runtimes",
                                    buildJsonArray {
                                        updated.enabledRuntimes.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) }
                                    }
                                )
                                put("apply_mode", "hot_apply")
                            }.toString()
                        )
                    },
                    onFailure = { errJson(SecretRedactor.redact(it.message ?: "Failed updating bridge runtime", secrets)) }
                )
            }
        ),
        "test_bridge_connection" to LocalTool(
            definition = McpTool(
                name = "test_bridge_connection",
                description = "Probe /health across all enabled Fleet MCP bridges (or the primary bridge) and report latency and counts.",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { _, _ ->
                val all = runtime.testAllBridges()
                val secrets = runtime.getKnownSecrets()
                if (all.isNotEmpty()) {
                    okJson(
                        buildJsonObject {
                            put("bridge_count", all.size)
                            put(
                                "bridges",
                                buildJsonArray {
                                    for ((info, res) in all) {
                                        add(
                                            buildJsonObject {
                                                put("bridge_id", info.bridgeId)
                                                put("name", SecretRedactor.redact(info.name, secrets))
                                                res.fold(
                                                    onSuccess = { h ->
                                                        put("ok", h.ok)
                                                        put("status", h.status)
                                                        put("latency_ms", h.latencyMs)
                                                        put("skills_indexed", h.skillsIndexed)
                                                        put("active_jobs", h.activeJobs)
                                                        put("active_rooms", h.activeRooms)
                                                        put("agents_count", h.agentsCount)
                                                        h.error?.let { put("error", SecretRedactor.redact(it, secrets)) }
                                                    },
                                                    onFailure = { err ->
                                                        put("ok", false)
                                                        put("status", "offline")
                                                        put("error", SecretRedactor.redact(err.message.orEmpty(), secrets))
                                                    }
                                                )
                                            }
                                        )
                                    }
                                }
                            )
                        }.toString()
                    )
                } else {
                    runtime.testBridgeConnection().fold(
                        onSuccess = { h ->
                            okJson(
                                buildJsonObject {
                                    put("ok", h.ok)
                                    put("status", h.status)
                                    put("latency_ms", h.latencyMs)
                                    put("termux_mode", h.termuxMode)
                                    put("auth_enabled", h.authEnabled)
                                    put("memory_enabled", h.memoryEnabled)
                                    put("skills_indexed", h.skillsIndexed)
                                    put("active_jobs", h.activeJobs)
                                    put("active_rooms", h.activeRooms)
                                    put("agents_count", h.agentsCount)
                                    h.error?.let { put("error", SecretRedactor.redact(it, secrets)) }
                                }.toString()
                            )
                        },
                        onFailure = { errJson("Bridge health check failed: ${SecretRedactor.redact(it.message.orEmpty(), secrets)}") }
                    )
                }
            }
        ),
        "toggle_debug_option" to LocalTool(
            definition = McpTool(
                name = "toggle_debug_option",
                description = "Toggle diagnostics option: dummy_tools or save_received_audio.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "option" to McpProperty("string", "dummy_tools or save_received_audio"),
                        "enabled" to McpProperty("boolean", "true or false")
                    ),
                    required = listOf("option", "enabled")
                )
            ),
            execute = { _, args ->
                val option = args.str("option")?.lowercase() ?: return@LocalTool errJson("option is required.")
                val enabled = args.bool("enabled") ?: return@LocalTool errJson("enabled boolean is required.")
                runtime.toggleDebugOption(option, enabled).fold(
                    onSuccess = { msg -> okJson(buildJsonObject { put("ok", true); put("option", option); put("enabled", enabled); put("summary", msg) }.toString()) },
                    onFailure = { errJson(it.message ?: "Failed updating debug option") }
                )
            }
        ),
        "get_debug_logs" to LocalTool(
            definition = McpTool(
                name = "get_debug_logs",
                description = "Read recent redacted tool/session debug logs.",
                inputSchema = McpInputSchema(
                    type = "object",
                    properties = mapOf(
                        "limit" to McpProperty("integer", "Max recent entries (default 15)"),
                        "filter" to McpProperty("string", "all, success, or failed"),
                        "query" to McpProperty("string", "Optional keyword filter")
                    )
                )
            ),
            execute = { _, args ->
                val limit = (args.int("limit") ?: 15).coerceIn(1, 50)
                val filter = when (args.str("filter")?.lowercase()) {
                    "success" -> DebugLogFilter.SUCCESS
                    "failed", "error" -> DebugLogFilter.FAILED
                    else -> DebugLogFilter.ALL
                }
                val query = args.str("query").orEmpty()
                val recent = runtime.getLogs().takeLast(limit)
                val formatted = DebugLogFormatter.formatAndFilter(
                    logs = recent,
                    query = query,
                    filter = filter,
                    knownSecrets = runtime.getKnownSecrets()
                )
                okJson(buildJsonObject { put("count", recent.size); put("logs", formatted) }.toString())
            }
        )
    )

    // ==================== Helpers ====================

    internal fun parseTab(raw: String): PaxTab? = when (raw.trim().lowercase()) {
        "voice", "home", "talk" -> PaxTab.VOICE
        "history", "transcripts" -> PaxTab.HISTORY
        "fleet", "jobs", "rooms", "agents" -> PaxTab.FLEET
        "profiles", "personalities" -> PaxTab.PROFILES
        "settings", "config" -> PaxTab.SETTINGS
        else -> null
    }

    internal fun parseSheet(raw: String): PaxSheet? = when (raw.trim().lowercase()) {
        "none", "close" -> PaxSheet.NONE
        "video_picker", "camera", "camera_picker" -> PaxSheet.VIDEO_PICKER
        "job_detail", "job" -> PaxSheet.JOB_DETAIL
        "profile_editor", "editor" -> PaxSheet.PROFILE_EDITOR
        "memory", "voice_memory" -> PaxSheet.MEMORY
        "debug_logs", "logs", "debug" -> PaxSheet.DEBUG_LOGS
        "skills_inspector", "skills" -> PaxSheet.SKILLS_INSPECTOR
        "transcript_reader", "reader" -> PaxSheet.TRANSCRIPT_READER
        else -> null
    }

    internal fun resolveProfile(profiles: List<Profile>, query: String): Profile? {
        val needle = query.trim()
        return profiles.firstOrNull { it.id.equals(needle, ignoreCase = true) }
            ?: profiles.firstOrNull { it.name.equals(needle, ignoreCase = true) }
            ?: profiles.firstOrNull { it.name.contains(needle, ignoreCase = true) }
    }

    private fun Map<String, JsonElement>.str(key: String): String? =
        this[key]?.jsonPrimitive?.contentOrNull?.takeIf { it.isNotBlank() }

    private fun Map<String, JsonElement>.bool(key: String): Boolean? =
        this[key]?.jsonPrimitive?.booleanOrNull

    private fun Map<String, JsonElement>.int(key: String): Int? =
        this[key]?.jsonPrimitive?.intOrNull

    private fun okJson(text: String) = ToolCallResult(
        isError = false,
        content = listOf(ToolContent(type = "text", text = text))
    )

    private fun errJson(message: String) = ToolCallResult(
        isError = true,
        content = listOf(ToolContent(type = "text", text = buildJsonObject { put("ok", false); put("error", message) }.toString()))
    )

    private fun confirmationRequired(toolName: String, message: String) = ToolCallResult(
        isError = true,
        content = listOf(
            ToolContent(
                type = "text",
                text = buildJsonObject {
                    put("ok", false)
                    put("confirmation_required", true)
                    put("tool", toolName)
                    put("error", message)
                }.toString()
            )
        )
    )
}
