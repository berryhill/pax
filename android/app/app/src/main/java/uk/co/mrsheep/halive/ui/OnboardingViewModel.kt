package uk.co.mrsheep.halive.ui

import android.app.Application
import android.util.Log
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.ConversationServicePreference
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.services.mcp.McpClientManager

class OnboardingViewModel(application: Application) : AndroidViewModel(application) {
    companion object {
        private const val TAG = "OnboardingViewModel"
    }

    private val _onboardingState = MutableStateFlow<OnboardingState>(OnboardingState.Idle)
    val onboardingState: StateFlow<OnboardingState> = _onboardingState

    private val app = application as HAGeminiApp

    fun saveAndConnect(
        apiKey: String,
        fleetUrl: String,
        bearerToken: String,
        testConnection: Boolean
    ) {
        val geminiErr = if (apiKey.length < 20) "Enter a valid Gemini API key" else null
        val urlErr = if (!FleetConfig.isValidUrl(fleetUrl)) {
            "URL must start with http:// or https://"
        } else {
            null
        }

        if (geminiErr != null || urlErr != null) {
            _onboardingState.value = OnboardingState.ValidationError(
                geminiError = geminiErr,
                urlError = urlErr
            )
            return
        }

        viewModelScope.launch {
            _onboardingState.value = OnboardingState.Testing
            val normalizedUrl = fleetUrl.trim().trimEnd('/')
            val normalizedToken = bearerToken.trim().ifBlank { null }

            var toolCount = 0
            if (testConnection) {
                val testClient = McpClientManager(
                    baseUrl = normalizedUrl,
                    bearerToken = normalizedToken,
                    sharedHttpClient = app.sharedHttpClient,
                    requestSigner = app.getFleetRequestSigner(normalizedUrl, normalizedToken)
                )
                try {
                    testClient.connect()
                    val tools = testClient.getTools()
                    toolCount = tools.size
                    app.updateToolCache(tools)
                    Log.i(TAG, "Fleet MCP bridge test passed with $toolCount tools")
                } catch (e: Exception) {
                    Log.e(TAG, "Fleet MCP bridge connection failed", e)
                    _onboardingState.value = OnboardingState.ConnectionError(
                        e.message ?: "Unable to connect to Fleet MCP bridge"
                    )
                    return@launch
                } finally {
                    testClient.shutdown()
                }
            }

            try {
                ConversationServicePreference.setPreferred(
                    getApplication(),
                    ConversationServicePreference.PreferredService.GEMINI_DIRECT
                )
                GeminiConfig.saveApiKey(getApplication(), apiKey)
                app.updateFleetConfig(normalizedUrl, normalizedToken)
                app.profileService.ensureDefaultProfileExists()
                _onboardingState.value = OnboardingState.Finished(toolCount)
            } catch (e: Exception) {
                Log.e(TAG, "Failed to save onboarding config", e)
                _onboardingState.value = OnboardingState.ConnectionError(
                    e.message ?: "Failed to save configuration"
                )
            }
        }
    }
}
