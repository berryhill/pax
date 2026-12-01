package uk.co.mrsheep.halive.ui

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.ExecutionMode
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.OptimizationLevel
import uk.co.mrsheep.halive.core.QuickMessage
import uk.co.mrsheep.halive.core.QuickMessageConfig
import uk.co.mrsheep.halive.core.WakeWordConfig
import uk.co.mrsheep.halive.core.WakeWordSettings
import uk.co.mrsheep.halive.services.mcp.McpClientManager

class SettingsViewModel(application: Application) : AndroidViewModel(application) {

    private val _settingsState = MutableStateFlow<SettingsState>(
        SettingsState.Loaded("", "", 0, false, "", "", false, false, "", 0.5f, false, false, false)
    )
    val settingsState: StateFlow<SettingsState> = _settingsState

    private val _quickMessages = MutableStateFlow<List<QuickMessage>>(emptyList())
    val quickMessages: StateFlow<List<QuickMessage>> = _quickMessages

    private val app = application as HAGeminiApp

    var isChatActive: Boolean = false

    fun loadSettings() {
        viewModelScope.launch {
            app.reloadFleetConfig()
            val fleetUrl = app.fleetBaseUrl ?: "Not configured"
            val profileLabel = when {
                app.fleetBaseUrl == null -> ""
                FleetConfig.isLoopbackUrl(app.fleetBaseUrl) -> "Local Termux • "
                else -> "Remote Host • "
            }
            val tokenDisplay = when {
                app.fleetBaseUrl == null -> "Not configured"
                !app.fleetBearerToken.isNullOrBlank() -> "${profileLabel}Static Bearer Token (••••••••)"
                else -> "${profileLabel}None (unauthenticated)"
            }

            val geminiKey = GeminiConfig.getApiKey(getApplication()) ?: "Not configured"
            val profileCount = app.profileService.getAllProfiles().size

            val wakeWordSettings = WakeWordConfig.getSettings(getApplication())
            val executionModeDisplay = when (wakeWordSettings.executionMode) {
                ExecutionMode.SEQUENTIAL -> "Sequential"
                ExecutionMode.PARALLEL -> "Parallel"
            }
            val optimizationLevelDisplay = when (wakeWordSettings.optimizationLevel) {
                OptimizationLevel.NO_OPT -> "None"
                OptimizationLevel.BASIC_OPT -> "Basic"
                OptimizationLevel.EXTENDED_OPT -> "Extended"
                OptimizationLevel.ALL_OPT -> "All"
            }
            val wakeWordDetails = "Threshold: %.2f | Threads: %d | %s | %s".format(
                wakeWordSettings.threshold,
                wakeWordSettings.threadCount,
                executionModeDisplay,
                optimizationLevelDisplay
            )

            _settingsState.value = SettingsState.Loaded(
                haUrl = fleetUrl,
                authMethod = tokenDisplay,
                profileCount = profileCount,
                isReadOnly = isChatActive,
                geminiApiKey = geminiKey,
                conversationService = "Gemini Direct API",
                canChooseService = false,
                wakeWordEnabled = wakeWordSettings.enabled,
                wakeWordDetails = wakeWordDetails,
                wakeWordThreshold = wakeWordSettings.threshold,
                hasSharedKey = false,
                isUsingSharedKey = false,
                sharedConfigAvailable = false
            )
        }
    }

    fun saveFleetConfig(baseUrl: String, bearerToken: String) {
        viewModelScope.launch {
            try {
                if (!FleetConfig.isValidUrl(baseUrl)) {
                    _settingsState.value = SettingsState.ConnectionFailed("URL must start with http:// or https://")
                    loadSettings()
                    return@launch
                }
                app.updateFleetConfig(baseUrl, bearerToken.trim().ifBlank { null })
                loadSettings()
            } catch (e: Exception) {
                _settingsState.value = SettingsState.ConnectionFailed("Failed to save Fleet config: ${e.message}")
                loadSettings()
            }
        }
    }

    fun testHAConnection() {
        viewModelScope.launch {
            _settingsState.value = SettingsState.TestingConnection

            var testMcpClient: McpClientManager? = null
            try {
                app.reloadFleetConfig()
                val url = app.fleetBaseUrl
                    ?: throw Exception("Fleet MCP URL not configured")

                testMcpClient = McpClientManager(
                    baseUrl = url,
                    bearerToken = app.fleetBearerToken,
                    sharedHttpClient = app.sharedHttpClient,
                    requestSigner = app.getFleetRequestSigner(url, app.fleetBearerToken)
                )
                testMcpClient.connect()
                val tools = testMcpClient.getTools()
                app.updateToolCache(tools)

                if (tools.isNotEmpty()) {
                    val names = tools.joinToString(", ") { it.name }
                    val msg = if (FleetConfig.isLoopbackUrl(url)) {
                        "Bridge reachable (127.0.0.1:8765) — Found ${tools.size} tools: $names"
                    } else {
                        "Connected! Found ${tools.size} tools: $names"
                    }
                    _settingsState.value = SettingsState.ConnectionSuccess(msg)
                } else {
                    _settingsState.value = SettingsState.ConnectionFailed("Connected, but no MCP tools found")
                }
            } catch (e: Exception) {
                val url = app.fleetBaseUrl
                val msg = if (FleetConfig.isLoopbackUrl(url)) {
                    "Termux bridge stopped (open Termux and run sv up pax-bridge) — ${e.message ?: "Connection failed"}"
                } else {
                    e.message ?: "Connection failed"
                }
                _settingsState.value = SettingsState.ConnectionFailed(msg)
            } finally {
                testMcpClient?.shutdown()
            }

            loadSettings()
        }
    }

    fun saveGeminiApiKey(apiKey: String) {
        viewModelScope.launch {
            try {
                if (apiKey.isBlank()) {
                    _settingsState.value = SettingsState.ConnectionFailed("Gemini API key cannot be blank")
                    return@launch
                }

                GeminiConfig.saveApiKey(getApplication(), apiKey)
                loadSettings()
            } catch (e: Exception) {
                _settingsState.value = SettingsState.ConnectionFailed("Failed to save Gemini API key: ${e.message}")
                loadSettings()
            }
        }
    }

    fun clearGeminiApiKey() {
        viewModelScope.launch {
            try {
                GeminiConfig.clearConfig(getApplication())
                loadSettings()
            } catch (e: Exception) {
                _settingsState.value = SettingsState.ConnectionFailed("Failed to clear Gemini API key: ${e.message}")
                loadSettings()
            }
        }
    }

    fun saveWakeWordSettings(settings: WakeWordSettings) {
        viewModelScope.launch {
            try {
                WakeWordConfig.saveSettings(getApplication(), settings)
                loadSettings()
            } catch (e: Exception) {
                _settingsState.value = SettingsState.ConnectionFailed("Failed to save wake word settings: ${e.message}")
                loadSettings()
            }
        }
    }

    fun loadQuickMessages() {
        viewModelScope.launch {
            try {
                val config = QuickMessageConfig(getApplication())
                _quickMessages.value = config.getQuickMessages()
            } catch (e: Exception) {
                _settingsState.value = SettingsState.ConnectionFailed("Failed to load quick messages: ${e.message}")
            }
        }
    }

    fun addQuickMessage(qm: QuickMessage) {
        viewModelScope.launch {
            try {
                val config = QuickMessageConfig(getApplication())
                config.addQuickMessage(qm)
                loadQuickMessages()
            } catch (e: Exception) {
                _settingsState.value = SettingsState.ConnectionFailed("Failed to add quick message: ${e.message}")
            }
        }
    }

    fun updateQuickMessage(qm: QuickMessage) {
        viewModelScope.launch {
            try {
                val config = QuickMessageConfig(getApplication())
                config.updateQuickMessage(qm)
                loadQuickMessages()
            } catch (e: Exception) {
                _settingsState.value = SettingsState.ConnectionFailed("Failed to update quick message: ${e.message}")
            }
        }
    }

    fun deleteQuickMessage(id: String) {
        viewModelScope.launch {
            try {
                val config = QuickMessageConfig(getApplication())
                config.deleteQuickMessage(id)
                loadQuickMessages()
            } catch (e: Exception) {
                _settingsState.value = SettingsState.ConnectionFailed("Failed to delete quick message: ${e.message}")
            }
        }
    }

    fun toggleQuickMessageEnabled(id: String) {
        viewModelScope.launch {
            try {
                val config = QuickMessageConfig(getApplication())
                val messages = config.getQuickMessages()
                val message = messages.find { it.id == id }
                if (message != null) {
                    val updatedMessage = message.copy(enabled = !message.enabled)
                    config.updateQuickMessage(updatedMessage)
                    loadQuickMessages()
                }
            } catch (e: Exception) {
                _settingsState.value = SettingsState.ConnectionFailed("Failed to toggle quick message: ${e.message}")
            }
        }
    }

    fun setUseSharedKey(useShared: Boolean) {
        viewModelScope.launch {
            GeminiConfig.setUseSharedKey(getApplication(), useShared)
            loadSettings()
        }
    }

    fun setSharedGeminiKey(apiKey: String) {
        // Shared HA config disabled in Fleet MCP fork; store locally instead
        saveGeminiApiKey(apiKey)
    }
}
