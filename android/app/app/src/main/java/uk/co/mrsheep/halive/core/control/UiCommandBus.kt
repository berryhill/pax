package uk.co.mrsheep.halive.core.control

import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update

enum class PaxTab {
    VOICE,
    HISTORY,
    FLEET,
    PROFILES,
    SETTINGS
}

enum class PaxSheet {
    NONE,
    VIDEO_PICKER,
    JOB_DETAIL,
    PROFILE_EDITOR,
    MEMORY,
    DEBUG_LOGS,
    SKILLS_INSPECTOR,
    TRANSCRIPT_READER
}

enum class OrbState {
    DORMANT,
    ACTIVE,
    EXECUTING
}

data class AppUiSnapshot(
    val activeTab: PaxTab = PaxTab.VOICE,
    val openSheet: PaxSheet = PaxSheet.NONE,
    val activeProfileId: String? = null,
    val activeProfileName: String = "Pax",
    val activeVoice: String = "Aoede",
    val activeModel: String = "",
    val orbState: OrbState = OrbState.DORMANT,
    val isSessionActive: Boolean = false,
    val callDurationSec: Long = 0L,
    val isCameraEnabled: Boolean = false,
    val cameraFacing: String = "FRONT",
    val activeVideoSource: String = "NONE",
    val activeJobsCount: Int = 0,
    val wakeWordEnabled: Boolean = false,
    val enabledBridgesCount: Int = 0,
    val connectedBridgesCount: Int = 0,
    val enabledBridgeNames: List<String> = emptyList(),
    val connectedBridgeNames: List<String> = emptyList(),
    val themeMode: String = "DARK",
    val activeSkillName: String? = null,
    val dummyToolsEnabled: Boolean = false,
    val isForegrounded: Boolean = false
)

sealed class UiCommand {
    data class NavigateTab(val tab: PaxTab) : UiCommand()
    data class OpenSheet(val sheet: PaxSheet, val targetId: String? = null) : UiCommand()
    data object CloseSheet : UiCommand()
    data class ToggleTheme(val mode: String? = null) : UiCommand()
    data class ToggleCamera(val enabled: Boolean? = null) : UiCommand()
    data object FlipCamera : UiCommand()
    data class SelectVideoSource(val source: String) : UiCommand()
    data object TriggerBargeIn : UiCommand()
    data object ArchiveTranscript : UiCommand()
    data object ClearTranscript : UiCommand()
    data class SendQuickMessage(val text: String) : UiCommand()
    data object RestartSession : UiCommand()
    data class SwitchProfile(val profileId: String, val profileName: String) : UiCommand()
    data class PreviewVoice(val voiceName: String) : UiCommand()
    data class TestProfile(val profileId: String) : UiCommand()
    data class OpenHistoryTranscript(val sessionId: String) : UiCommand()
    data class StarTranscript(val sessionId: String, val starred: Boolean) : UiCommand()
    data class InspectFleetJob(val jobId: String) : UiCommand()
    data class OpenFleetRoom(val roomId: String? = null) : UiCommand()
    data class InterruptFleetRoom(val roomId: String? = null) : UiCommand()
    data class InvokeSkill(val skillName: String) : UiCommand()
    data class ShowToast(val message: String) : UiCommand()
}

/**
 * Application-scoped UI command bus & live state snapshot.
 * Owned by HAGeminiApp so voice tools in LiveSessionService can inspect live UI state
 * and dispatch non-blocking commands to the Pax v3 UI shell.
 */
class UiCommandBus {
    private val _state = MutableStateFlow(AppUiSnapshot())
    val state: StateFlow<AppUiSnapshot> = _state.asStateFlow()

    private val _commands = MutableSharedFlow<UiCommand>(extraBufferCapacity = 64)
    val commands: SharedFlow<UiCommand> = _commands.asSharedFlow()

    fun updateState(transform: (AppUiSnapshot) -> AppUiSnapshot) {
        _state.update(transform)
    }

    fun emit(command: UiCommand): Boolean {
        return _commands.tryEmit(command)
    }

    fun requiresSessionReconnect(command: UiCommand): Boolean {
        return when (command) {
            is UiCommand.SwitchProfile,
            is UiCommand.RestartSession -> true
            else -> false
        }
    }
}
