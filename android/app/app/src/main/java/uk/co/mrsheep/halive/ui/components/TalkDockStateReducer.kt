package uk.co.mrsheep.halive.ui.components

import uk.co.mrsheep.halive.ui.UiState

data class TalkDockUiModel(
    val orbState: PaxOrbView.VisualState,
    val statusKicker: String,
    val primaryButtonLabel: String,
    val primaryButtonEnabled: Boolean,
    val isCallActive: Boolean,
    val showBargeIn: Boolean,
    val showVideoButton: Boolean,
    val showRetryButton: Boolean,
    val activeToolName: String? = null
)

/**
 * Pure state reducer mapping LiveSessionService / MainViewModel [UiState]
 * and profile/camera flags into the Pax v3 Live Talk Dock UI model.
 */
object TalkDockStateReducer {

    fun reduce(
        uiState: UiState,
        interruptable: Boolean = true,
        isCameraEnabled: Boolean = false
    ): TalkDockUiModel {
        return when (uiState) {
            is UiState.Loading -> TalkDockUiModel(
                orbState = PaxOrbView.VisualState.DORMANT,
                statusKicker = "GEMINI LIVE · LOADING",
                primaryButtonLabel = "WAIT",
                primaryButtonEnabled = false,
                isCallActive = false,
                showBargeIn = false,
                showVideoButton = false,
                showRetryButton = false
            )
            is UiState.ProviderConfigNeeded -> TalkDockUiModel(
                orbState = PaxOrbView.VisualState.DORMANT,
                statusKicker = "SETUP REQUIRED · GEMINI KEY",
                primaryButtonLabel = "CONFIGURE",
                primaryButtonEnabled = false,
                isCallActive = false,
                showBargeIn = false,
                showVideoButton = false,
                showRetryButton = false
            )
            is UiState.HAConfigNeeded -> TalkDockUiModel(
                orbState = PaxOrbView.VisualState.DORMANT,
                statusKicker = "SETUP REQUIRED · BRIDGE",
                primaryButtonLabel = "CONFIGURE",
                primaryButtonEnabled = false,
                isCallActive = false,
                showBargeIn = false,
                showVideoButton = false,
                showRetryButton = false
            )
            is UiState.ReadyToTalk -> TalkDockUiModel(
                orbState = PaxOrbView.VisualState.DORMANT,
                statusKicker = "GEMINI LIVE · 16KHZ · READY",
                primaryButtonLabel = "TALK",
                primaryButtonEnabled = true,
                isCallActive = false,
                showBargeIn = false,
                showVideoButton = true,
                showRetryButton = false
            )
            is UiState.Initializing -> TalkDockUiModel(
                orbState = PaxOrbView.VisualState.EXECUTING,
                statusKicker = "GEMINI LIVE · CONNECTING",
                primaryButtonLabel = "END",
                primaryButtonEnabled = true,
                isCallActive = true,
                showBargeIn = false,
                showVideoButton = false,
                showRetryButton = false
            )
            is UiState.ChatActive -> TalkDockUiModel(
                orbState = PaxOrbView.VisualState.ACTIVE,
                statusKicker = if (isCameraEnabled) "GEMINI LIVE · 16KHZ · VISION" else "GEMINI LIVE · 16KHZ · LIVE",
                primaryButtonLabel = "END",
                primaryButtonEnabled = true,
                isCallActive = true,
                showBargeIn = interruptable,
                showVideoButton = true,
                showRetryButton = false
            )
            is UiState.Reconnecting -> TalkDockUiModel(
                orbState = PaxOrbView.VisualState.EXECUTING,
                statusKicker = "RECONNECTING · ${uiState.attempt}/${uiState.maxAttempts}",
                primaryButtonLabel = "END",
                primaryButtonEnabled = true,
                isCallActive = true,
                showBargeIn = false,
                showVideoButton = false,
                showRetryButton = false
            )
            is UiState.ExecutingAction -> TalkDockUiModel(
                orbState = PaxOrbView.VisualState.EXECUTING,
                statusKicker = "EXECUTING · ${uiState.tool.uppercase()}",
                primaryButtonLabel = "END",
                primaryButtonEnabled = true,
                isCallActive = true,
                showBargeIn = true,
                showVideoButton = true,
                showRetryButton = false,
                activeToolName = uiState.tool
            )
            is UiState.Error -> TalkDockUiModel(
                orbState = PaxOrbView.VisualState.DORMANT,
                statusKicker = "SESSION ERROR",
                primaryButtonLabel = "TALK",
                primaryButtonEnabled = true,
                isCallActive = false,
                showBargeIn = false,
                showVideoButton = true,
                showRetryButton = true
            )
        }
    }

    fun formatDuration(seconds: Long): String {
        val safe = seconds.coerceAtLeast(0L)
        val mins = safe / 60L
        val secs = safe % 60L
        return String.format(java.util.Locale.US, "%02d:%02d", mins, secs)
    }
}
