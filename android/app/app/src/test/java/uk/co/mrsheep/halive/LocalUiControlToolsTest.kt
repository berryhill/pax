package uk.co.mrsheep.halive

import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.async
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.serialization.json.JsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.core.AppLogger
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.SkillActivationMode
import uk.co.mrsheep.halive.core.ToolFilterMode
import uk.co.mrsheep.halive.core.control.PaxSheet
import uk.co.mrsheep.halive.core.control.PaxTab
import uk.co.mrsheep.halive.core.control.UiCommand
import uk.co.mrsheep.halive.core.control.UiCommandBus
import uk.co.mrsheep.halive.services.AppToolExecutor
import uk.co.mrsheep.halive.services.ToolExecutor
import uk.co.mrsheep.halive.services.bridge.BridgeHealthResult
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryItem
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryStatus
import uk.co.mrsheep.halive.services.bridge.BridgeSkillDetail
import uk.co.mrsheep.halive.services.bridge.BridgeSkillSummary
import uk.co.mrsheep.halive.services.control.AppControlRuntime
import uk.co.mrsheep.halive.services.control.BridgeStatusSummary
import uk.co.mrsheep.halive.services.control.LocalDatabaseBackupResult
import uk.co.mrsheep.halive.services.control.LocalUiControlToolProvider
import uk.co.mrsheep.halive.services.control.RedactedSettingsSnapshot
import uk.co.mrsheep.halive.services.mcp.McpTool
import uk.co.mrsheep.halive.services.mcp.ToolCallResult
import uk.co.mrsheep.halive.services.transcript.PhoneTranscriptBackupExporter
import uk.co.mrsheep.halive.services.transcript.PhoneTranscriptStore

class LocalUiControlToolsTest {

    private class FakeAppControlRuntime : AppControlRuntime {
        override val uiCommandBus = UiCommandBus()
        val fakeGeminiKey = "AIzaSyFakeVoiceToolSecretKey123456"
        val fakeBearer = "fleet-super-secret-bearer-token-99"
        val fakeOAuth = "ya29.fake-oauth-access-token-777"

        var bargeInCalled = false
        var quickMessagesSent = mutableListOf<String>()
        var archivedCount = 0
        var lastBackupShareRequested: Boolean? = null
        var backupResultOverride: Result<LocalDatabaseBackupResult>? = null
        var memoryEnabled = true
        val memoryItems = mutableListOf(
            BridgeMemoryItem("mem_1", "s1", "fact", "Likes dark mode token=$fakeBearer", 1764590000.0)
        )
        val profiles = mutableListOf(
            Profile(id = "p1", name = "Pax", voice = "Aoede", model = "gemini-2.5-flash"),
            Profile(id = "p2", name = "Analyst", voice = "Charon", model = "gemini-2.5-flash")
        )
        var currentProfileId: String? = "p1"
        val logEntries = mutableListOf(
            LogEntry("12:00:01", "dispatch_agent", """{"api_key":"$fakeGeminiKey"}""", true, "oauth=$fakeOAuth Bearer $fakeBearer")
        )
        val bridges = mutableListOf(
            BridgeStatusSummary(
                bridgeId = "bridge_1",
                name = "Workstation",
                url = "https://workstation.example.ts.net:8765",
                enabled = true,
                authType = "ed25519",
                runtimes = listOf("agy", "hermes"),
                enabledRuntimes = listOf("agy", "hermes")
            ),
            BridgeStatusSummary(
                bridgeId = "local_loopback",
                name = "Local Bridge",
                url = "http://127.0.0.1:8765",
                enabled = false,
                authType = "loopback",
                runtimes = listOf("hermes"),
                enabledRuntimes = listOf("hermes")
            )
        )

        override fun getKnownSecrets(): List<String> = listOf(fakeGeminiKey, fakeBearer, fakeOAuth)
        override fun getLogs(): List<LogEntry> = logEntries
        override fun triggerBargeIn(): Boolean { bargeInCalled = true; return true }
        override fun sendQuickMessage(text: String): Boolean { quickMessagesSent.add(text); return true }
        override fun archiveTranscript(): Boolean { archivedCount++; return true }

        override suspend fun backupLocalDatabase(share: Boolean): Result<LocalDatabaseBackupResult> {
            lastBackupShareRequested = share
            return backupResultOverride ?: Result.success(
                LocalDatabaseBackupResult(
                    fileName = "pax-transcripts-20261201-163000.db",
                    exportLocation = "Downloads/Pax/pax-transcripts-20261201-163000.db",
                    sizeBytes = 65536L,
                    snapshotMethod = "vacuum_into",
                    integrityCheck = "ok",
                    sessionCount = 4,
                    turnCount = 38,
                    shareSheetOpened = share
                )
            )
        }

        override suspend fun getMemoryStatus() = Result.success(BridgeMemoryStatus(memoryEnabled, memoryItems.size))
        override suspend fun setBridgeMemoryEnabled(enabled: Boolean): Result<BridgeMemoryStatus> {
            memoryEnabled = enabled
            return Result.success(BridgeMemoryStatus(memoryEnabled, memoryItems.size))
        }
        override suspend fun listMemoryItems(query: String, limit: Int) = Result.success(memoryItems.toList())
        override suspend fun forgetMemoryItem(itemId: String): Result<Boolean> {
            val removed = memoryItems.removeAll { it.id == itemId }
            return Result.success(removed)
        }

        override suspend fun listSkills(query: String?, locality: String?) = Result.success(
            listOf(BridgeSkillSummary("app-ui-control", "UI control", "ui", "voice", listOf("ui")))
        )
        override suspend fun inspectSkill(skillName: String) = Result.success(
            BridgeSkillDetail(skillName, "UI control", "ui", "voice", listOf("ui"), "Use navigate_ui.")
        )

        override fun listProfiles(): List<Profile> = profiles.toList()
        override fun getActiveProfileId(): String? = currentProfileId
        override suspend fun createProfile(name: String, voice: String?, model: String?, systemPrompt: String?, thinkingLevel: String?): Profile {
            val created = Profile(id = "p_${profiles.size + 1}", name = name, voice = voice ?: "Aoede")
            profiles.add(created)
            return created
        }
        override suspend fun updateProfile(
            profile: Profile, name: String?, voice: String?, model: String?, systemPrompt: String?,
            thinkingLevel: String?, allowInterruptions: Boolean?, transcriptionLogging: Boolean?, autoStartChat: Boolean?,
            toolFilterMode: ToolFilterMode?, skillActivationMode: SkillActivationMode?
        ): Profile {
            val updated = profile.copy(
                name = name ?: profile.name,
                voice = voice ?: profile.voice,
                toolFilterMode = toolFilterMode ?: profile.toolFilterMode,
                skillActivationMode = skillActivationMode ?: profile.skillActivationMode
            )
            val idx = profiles.indexOfFirst { it.id == profile.id }
            if (idx >= 0) profiles[idx] = updated
            return updated
        }
        override suspend fun duplicateProfile(profileId: String, newName: String): Profile {
            val src = profiles.first { it.id == profileId }
            val copy = src.copy(id = "copy_$profileId", name = newName)
            profiles.add(copy)
            return copy
        }
        override suspend fun deleteProfile(profileId: String): Boolean = profiles.removeAll { it.id == profileId }
        override suspend fun toggleProfileSkill(profile: Profile, skillName: String, mode: String): Profile {
            val next = when (mode) {
                "pin" -> profile.copy(pinnedSkills = profile.pinnedSkills + skillName, disabledSkills = profile.disabledSkills - skillName)
                "disable" -> profile.copy(pinnedSkills = profile.pinnedSkills - skillName, disabledSkills = profile.disabledSkills + skillName)
                else -> profile.copy(pinnedSkills = profile.pinnedSkills - skillName, disabledSkills = profile.disabledSkills - skillName)
            }
            val idx = profiles.indexOfFirst { it.id == profile.id }
            if (idx >= 0) profiles[idx] = next
            return next
        }

        override fun getSettingsSnapshot() = RedactedSettingsSnapshot(
            themeMode = "dark",
            pairedBridgesCount = 2,
            enabledBridgesCount = 2,
            enabledBridgeNames = listOf("Studio Mac $fakeBearer", "Linux Box"),
            bridgeAuthConfigured = true,
            geminiKeyConfigured = true,
            haConfigured = false,
            wakeWordEnabled = false,
            wakeWordMode = "balanced",
            cameraResolution = "high",
            cameraFrameRate = "normal",
            dummyToolsEnabled = false,
            saveReceivedAudio = false,
            incognitoMode = false,
            quickMessagesCount = 2
        )

        override fun updateWakeWordSettings(enabled: Boolean?, mode: String?) = "wake enabled=$enabled mode=$mode"
        override fun updateCameraSettings(resolution: String?, frameRate: String?) = "cam res=$resolution fps=$frameRate"
        override fun manageQuickMessages(action: String, label: String?, message: String?, id: String?) = Result.success("qm $action ok")
        override fun listBridges(): List<BridgeStatusSummary> = bridges.toList()
        override fun setBridgeEnabled(bridgeQuery: String, enabled: Boolean): Result<BridgeStatusSummary> = runCatching {
            val idx = bridges.indexOfFirst { it.bridgeId.equals(bridgeQuery, true) || it.name.equals(bridgeQuery, true) }
            require(idx >= 0) { "Paired bridge '$bridgeQuery' not found." }
            val updated = bridges[idx].copy(enabled = enabled)
            bridges[idx] = updated
            updated
        }
        override fun renameBridge(bridgeQuery: String, newName: String): Result<BridgeStatusSummary> = runCatching {
            val idx = bridges.indexOfFirst { it.bridgeId.equals(bridgeQuery, true) || it.name.equals(bridgeQuery, true) }
            require(idx >= 0) { "Paired bridge '$bridgeQuery' not found." }
            val trimmed = newName.trim()
            require(trimmed.isNotEmpty()) { "Invalid bridge name." }
            val updated = bridges[idx].copy(name = trimmed)
            bridges[idx] = updated
            updated
        }
        override fun toggleBridgeRuntime(bridgeQuery: String, runtime: String, enabled: Boolean): Result<BridgeStatusSummary> = runCatching {
            val idx = bridges.indexOfFirst { it.bridgeId.equals(bridgeQuery, true) || it.name.equals(bridgeQuery, true) }
            require(idx >= 0) { "Paired bridge '$bridgeQuery' not found." }
            val rt = runtime.trim().lowercase()
            val existing = bridges[idx]
            val nextEnabled = if (enabled) {
                (existing.enabledRuntimes + rt).distinct()
            } else {
                val rem = existing.enabledRuntimes.filterNot { it == rt }
                require(rem.isNotEmpty()) { "Cannot disable the last enabled runtime." }
                rem
            }
            val updated = existing.copy(
                runtimes = if (enabled && rt !in existing.runtimes) existing.runtimes + rt else existing.runtimes,
                enabledRuntimes = nextEnabled
            )
            bridges[idx] = updated
            updated
        }

        override suspend fun testBridgeConnection() = Result.success(
            BridgeHealthResult(ok = true, status = "ok", latencyMs = 14, skillsIndexed = 15, activeJobs = 1)
        )
        override fun toggleDebugOption(option: String, enabled: Boolean) = Result.success("$option=$enabled")
    }

    @Test
    fun providerRegistersAllSixToolCategories() {
        val runtime = FakeAppControlRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)

        val expected = listOf(
            // 1. Inspection & Navigation
            "get_app_state", "navigate_ui", "toggle_theme",
            // 2. Session, Media & Barge-In
            "toggle_camera", "flip_camera", "select_video_source", "trigger_barge_in",
            "archive_transcript", "clear_transcript", "send_quick_message", "restart_session",
            // 3. History & Memory
            "open_history_transcript", "star_transcript", "backup_local_database", "get_memory_status",
            "toggle_bridge_memory", "list_memory_items", "forget_memory_item",
            // 4. Fleet & Rooms
            "inspect_fleet_job", "open_fleet_room", "interrupt_fleet_room",
            // 5. Profiles, Tools & Skills
            "list_profiles", "get_profile", "switch_profile", "create_profile", "update_profile",
            "preview_voice", "test_profile", "duplicate_profile", "delete_profile",
            "list_skills", "inspect_skill", "toggle_profile_skill", "invoke_skill",
            // 6. Settings & Diagnostics
            "get_settings", "update_wake_word_settings", "update_camera_settings",
            "manage_quick_messages", "list_bridges", "set_bridge_enabled", "rename_bridge",
            "toggle_bridge_runtime", "test_bridge_connection",
            "toggle_debug_option", "get_debug_logs"
        )
        for (name in expected) {
            assertTrue("Missing local UI control tool: $name", tools.containsKey(name))
        }
        assertFalse("switch_bridge_endpoint must be removed", tools.containsKey("switch_bridge_endpoint"))
    }

    @Test
    fun navigationAndHotApplyCommandsEmitToUiCommandBus() = runBlocking {
        val runtime = FakeAppControlRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)

        val nextCmd = async(start = CoroutineStart.UNDISPATCHED) {
            withTimeout(2000L) { runtime.uiCommandBus.commands.first() }
        }
        val res = tools["navigate_ui"]!!.execute(
            "navigate_ui",
            mapOf("tab" to JsonPrimitive("fleet"), "sheet" to JsonPrimitive("memory"))
        )
        assertFalse(res.isError == true)
        assertEquals(PaxTab.FLEET, runtime.uiCommandBus.state.value.activeTab)
        assertEquals(PaxSheet.MEMORY, runtime.uiCommandBus.state.value.openSheet)
        assertEquals(UiCommand.NavigateTab(PaxTab.FLEET), nextCmd.await())
        assertTrue(res.content.first().text!!.contains("hot_apply"))
    }

    @Test
    fun gracefulReconnectToolsReportRequiresReconnectTrue() = runBlocking {
        val runtime = FakeAppControlRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)

        val sw = tools["switch_profile"]!!.execute("switch_profile", mapOf("profile" to JsonPrimitive("Analyst")))
        assertFalse(sw.isError == true)
        val text = sw.content.first().text!!
        assertTrue(text.contains("graceful_reconnect"))
        assertTrue(text.contains("\"requires_reconnect\":true"))

        val rs = tools["restart_session"]!!.execute("restart_session", mapOf("confirmed" to JsonPrimitive(true)))
        assertFalse(rs.isError == true)
        assertTrue(rs.content.first().text!!.contains("\"requires_reconnect\":true"))
    }

    @Test
    fun confirmationGatedToolsRejectWithoutConfirmedTrueAndSucceedWhenConfirmed() = runBlocking {
        val runtime = FakeAppControlRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)

        // All 5 confirmation-gated actions must reject unconfirmed calls
        val unconfirmedClear = tools["clear_transcript"]!!.execute("clear_transcript", emptyMap())
        assertTrue(unconfirmedClear.isError == true)
        assertTrue(unconfirmedClear.content.first().text!!.contains("confirmation_required"))

        val unconfirmedRestart = tools["restart_session"]!!.execute("restart_session", emptyMap())
        assertTrue(unconfirmedRestart.isError == true)

        val unconfirmedForget = tools["forget_memory_item"]!!.execute("forget_memory_item", mapOf("item_id" to JsonPrimitive("mem_1")))
        assertTrue(unconfirmedForget.isError == true)
        assertEquals(1, runtime.memoryItems.size)

        val unconfirmedDelete = tools["delete_profile"]!!.execute("delete_profile", mapOf("profile" to JsonPrimitive("Analyst")))
        assertTrue(unconfirmedDelete.isError == true)
        assertEquals(2, runtime.profiles.size)

        // Confirmed calls succeed cleanly
        val confirmedForget = tools["forget_memory_item"]!!.execute(
            "forget_memory_item",
            mapOf("item_id" to JsonPrimitive("mem_1"), "confirmed" to JsonPrimitive(true))
        )
        assertFalse(confirmedForget.isError == true)
        assertEquals(0, runtime.memoryItems.size)

        val confirmedDelete = tools["delete_profile"]!!.execute(
            "delete_profile",
            mapOf("profile" to JsonPrimitive("Analyst"), "confirmed" to JsonPrimitive(true))
        )
        assertFalse(confirmedDelete.isError == true)
        assertEquals(1, runtime.profiles.size)
    }

    @Test
    fun settingsLogsAndMemoryToolsStrictlyRedactAllSecrets() = runBlocking {
        val runtime = FakeAppControlRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)

        val settingsText = tools["get_settings"]!!.execute("get_settings", emptyMap()).content.first().text!!
        assertFalse(settingsText.contains(runtime.fakeBearer))
        assertFalse(settingsText.contains(runtime.fakeGeminiKey))
        assertTrue(settingsText.contains("[REDACTED]"))

        val logsText = tools["get_debug_logs"]!!.execute("get_debug_logs", emptyMap()).content.first().text!!
        assertFalse(logsText.contains(runtime.fakeGeminiKey))
        assertFalse(logsText.contains(runtime.fakeBearer))
        assertFalse(logsText.contains(runtime.fakeOAuth))
        assertTrue(logsText.contains("[REDACTED]"))

        val memText = tools["list_memory_items"]!!.execute("list_memory_items", emptyMap()).content.first().text!!
        assertFalse(memText.contains(runtime.fakeBearer))
        assertTrue(memText.contains("[REDACTED]"))
    }

    @Test
    fun backupLocalDatabaseExportsHeadlesslyByDefaultAndSupportsShareSheet() = runBlocking {
        val runtime = FakeAppControlRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)
        val tool = tools["backup_local_database"]!!

        val headless = tool.execute("backup_local_database", emptyMap())
        assertFalse(headless.isError == true)
        assertEquals(false, runtime.lastBackupShareRequested)
        val headlessText = headless.content.first().text!!
        assertTrue(headlessText.contains("\"ok\":true"))
        assertTrue(headlessText.contains("\"file_name\":\"pax-transcripts-20261201-163000.db\""))
        assertTrue(headlessText.contains("\"export_location\":\"Downloads/Pax/pax-transcripts-20261201-163000.db\""))
        assertTrue(headlessText.contains("\"size_bytes\":65536"))
        assertTrue(headlessText.contains("\"snapshot_method\":\"vacuum_into\""))
        assertTrue(headlessText.contains("\"integrity_check\":\"ok\""))
        assertTrue(headlessText.contains("\"session_count\":4"))
        assertTrue(headlessText.contains("\"turn_count\":38"))
        assertTrue(headlessText.contains("\"share_sheet_opened\":false"))

        val withShare = tool.execute("backup_local_database", mapOf("share" to JsonPrimitive(true)))
        assertFalse(withShare.isError == true)
        assertEquals(true, runtime.lastBackupShareRequested)
        assertTrue(withShare.content.first().text!!.contains("\"share_sheet_opened\":true"))

        runtime.backupResultOverride = Result.failure(IllegalStateException("SQLite integrity check failed"))
        val failed = tool.execute("backup_local_database", emptyMap())
        assertTrue(failed.isError == true)
        assertTrue(failed.content.first().text!!.contains("integrity check failed"))
    }

    @Test
    fun snapshotMethodSelectsVacuumIntoOnApi30PlusAndWalFallbackBelow() {
        assertEquals(PhoneTranscriptStore.SNAPSHOT_METHOD_VACUUM_INTO, PhoneTranscriptStore.snapshotMethodForSdk(30))
        assertEquals(PhoneTranscriptStore.SNAPSHOT_METHOD_VACUUM_INTO, PhoneTranscriptStore.snapshotMethodForSdk(35))
        assertEquals(PhoneTranscriptStore.SNAPSHOT_METHOD_WAL_CHECKPOINT_COPY, PhoneTranscriptStore.snapshotMethodForSdk(29))
        assertEquals(PhoneTranscriptStore.SNAPSHOT_METHOD_WAL_CHECKPOINT_COPY, PhoneTranscriptStore.snapshotMethodForSdk(26))

        val fileName = PhoneTranscriptBackupExporter.formatBackupFileName(1764604200000L)
        assertTrue("Unexpected backup filename format: $fileName", Regex("^pax-transcripts-\\d{8}-\\d{6}\\.db$").matches(fileName))
    }

    @Test
    fun appToolExecutorFlushesPendingVoiceTurnBeforeRunningBackupLocalDatabase() = runBlocking {
        val events = mutableListOf<String>()
        val runtime = object : AppControlRuntime by FakeAppControlRuntime() {
            override suspend fun backupLocalDatabase(share: Boolean): Result<LocalDatabaseBackupResult> {
                events.add("backup:$share")
                return Result.success(
                    LocalDatabaseBackupResult(
                        fileName = "pax-transcripts-20261201-163000.db",
                        exportLocation = "Downloads/Pax/pax-transcripts-20261201-163000.db",
                        sizeBytes = 4096L,
                        snapshotMethod = "vacuum_into",
                        integrityCheck = "ok",
                        sessionCount = 1,
                        turnCount = 2,
                        shareSheetOpened = share
                    )
                )
            }
        }
        val logger = object : AppLogger {
            override fun addLogEntry(log: LogEntry) {}
            override fun addModelTranscription(chunk: String, isThought: Boolean) {}
            override fun addUserTranscription(chunk: String) {}
            override fun addToolCallToTranscript(toolName: String, targetName: String?, parameters: String, success: Boolean, result: String) {}
            override suspend fun flushPendingVoiceTurnAndSync(syncToBridge: Boolean, timeoutMs: Long) {
                events.add("flush:syncToBridge=$syncToBridge")
            }
        }
        val dummyRemote = object : ToolExecutor {
            override suspend fun callTool(name: String, arguments: Map<String, kotlinx.serialization.json.JsonElement>): ToolCallResult =
                error("Should not invoke remote executor for local tool")
            override suspend fun getTools(): List<McpTool> = emptyList()
        }
        val executor = AppToolExecutor(
            toolExecutor = dummyRemote,
            logger = logger,
            setUIState = {},
            localTools = LocalUiControlToolProvider.buildAll(runtime)
        )

        val result = executor.callTool("backup_local_database", emptyMap())
        assertFalse(result.isError == true)
        assertEquals(listOf("flush:syncToBridge=false", "backup:false"), events)
    }

    @Test
    fun testBridgeConnectionOmitsDeprecatedTermuxModeField() = runBlocking {
        val runtime = FakeAppControlRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)

        val res = tools["test_bridge_connection"]!!.execute("test_bridge_connection", emptyMap())
        assertFalse(res.isError == true)
        val text = res.content.first().text!!
        assertTrue(text.contains("\"ok\":true"))
        assertFalse(text.contains("termux_mode"))
    }

    @Test
    fun multiBridgeVoiceToolsListRenameAndToggleRuntimes() = runBlocking {
        val runtime = FakeAppControlRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)

        val listed = tools["list_bridges"]!!.execute("list_bridges", emptyMap())
        assertFalse(listed.isError == true)
        val listedText = listed.content.first().text!!
        assertTrue(listedText.contains("\"count\":2"))
        assertTrue(listedText.contains("\"enabled_runtimes\":[\"agy\",\"hermes\"]"))

        val renamed = tools["rename_bridge"]!!.execute(
            "rename_bridge",
            mapOf("bridge" to JsonPrimitive("Workstation"), "new_name" to JsonPrimitive("Studio Rig"))
        )
        assertFalse(renamed.isError == true)
        assertTrue(renamed.content.first().text!!.contains("\"name\":\"Studio Rig\""))
        assertEquals("Studio Rig", runtime.bridges.first().name)

        val disabledAgy = tools["toggle_bridge_runtime"]!!.execute(
            "toggle_bridge_runtime",
            mapOf(
                "bridge" to JsonPrimitive("Studio Rig"),
                "runtime" to JsonPrimitive("agy"),
                "enabled" to JsonPrimitive(false)
            )
        )
        assertFalse(disabledAgy.isError == true)
        assertTrue(disabledAgy.content.first().text!!.contains("\"enabled_runtimes\":[\"hermes\"]"))

        val disabledLast = tools["toggle_bridge_runtime"]!!.execute(
            "toggle_bridge_runtime",
            mapOf(
                "bridge" to JsonPrimitive("Studio Rig"),
                "runtime" to JsonPrimitive("hermes"),
                "enabled" to JsonPrimitive(false)
            )
        )
        assertTrue(disabledLast.isError == true)
        assertTrue(disabledLast.content.first().text!!.contains("last enabled runtime"))

        val reEnabledAgy = tools["toggle_bridge_runtime"]!!.execute(
            "toggle_bridge_runtime",
            mapOf(
                "bridge" to JsonPrimitive("bridge_1"),
                "runtime" to JsonPrimitive("agy"),
                "enabled" to JsonPrimitive(true)
            )
        )
        assertFalse(reEnabledAgy.isError == true)
        assertTrue(reEnabledAgy.content.first().text!!.contains("\"agy\""))
    }

    @Test
    fun updateProfileSupportsToolFilterModeAndSkillActivationMode() = runBlocking {
        val runtime = FakeAppControlRuntime()
        val tools = LocalUiControlToolProvider.buildAll(runtime)
        val updateTool = tools["update_profile"]!!

        val updated = updateTool.execute(
            "update_profile",
            mapOf(
                "profile" to JsonPrimitive("Pax"),
                "tool_filter_mode" to JsonPrimitive("selected"),
                "skill_activation_mode" to JsonPrimitive("pinned_only")
            )
        )
        assertFalse(updated.isError == true)
        val body = updated.content.first().text!!
        assertTrue(body.contains("\"tool_filter_mode\":\"selected\""))
        assertTrue(body.contains("\"skill_activation_mode\":\"pinned_only\""))
        assertEquals(ToolFilterMode.SELECTED, runtime.profiles.first().toolFilterMode)
        assertEquals(SkillActivationMode.PINNED_ONLY, runtime.profiles.first().skillActivationMode)

        val badToolFilter = updateTool.execute(
            "update_profile",
            mapOf(
                "profile" to JsonPrimitive("Pax"),
                "tool_filter_mode" to JsonPrimitive("invalid_mode")
            )
        )
        assertTrue(badToolFilter.isError == true)
        assertTrue(badToolFilter.content.first().text!!.contains("Invalid tool_filter_mode"))

        val badSkillMode = updateTool.execute(
            "update_profile",
            mapOf(
                "profile" to JsonPrimitive("Pax"),
                "skill_activation_mode" to JsonPrimitive("unknown")
            )
        )
        assertTrue(badSkillMode.isError == true)
        assertTrue(badSkillMode.content.first().text!!.contains("Invalid skill_activation_mode"))
    }
}
