package uk.co.mrsheep.halive.ui

import android.content.Intent
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.MediaType.Companion.toMediaType
import uk.co.mrsheep.halive.services.mcp.verifiedFleetRequest
import android.net.Uri
import android.os.Bundle
import android.view.View
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.CheckBox
import android.widget.LinearLayout
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.ScrollView
import android.widget.SeekBar
import android.widget.Spinner
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.Toolbar
import androidx.core.content.FileProvider
import androidx.lifecycle.lifecycleScope
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.core.CrashLogger
import uk.co.mrsheep.halive.core.ExecutionMode
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.OptimizationLevel
import uk.co.mrsheep.halive.core.WakeWordConfig
import uk.co.mrsheep.halive.core.WakeWordRuntime
import uk.co.mrsheep.halive.core.WakeWordSettings
import uk.co.mrsheep.halive.core.CameraConfig
import uk.co.mrsheep.halive.core.CameraFrameRate
import uk.co.mrsheep.halive.core.CameraResolution
import uk.co.mrsheep.halive.core.CameraSettings
import uk.co.mrsheep.halive.core.DebugConfig
import uk.co.mrsheep.halive.core.LiveSessionConfig
import uk.co.mrsheep.halive.core.LiveSessionSettings
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch
import com.meta.wearable.dat.core.Wearables
import com.meta.wearable.dat.core.types.Permission
import com.meta.wearable.dat.core.types.PermissionStatus
import com.meta.wearable.dat.core.types.RegistrationState
import uk.co.mrsheep.halive.services.glasses.MetaWearablesSdkCameraBridge
import uk.co.mrsheep.halive.ui.settings.MetaGlassesUiFormatter
import android.Manifest
import android.content.pm.PackageManager
import android.widget.ProgressBar
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import uk.co.mrsheep.halive.services.WakeWordService
import android.widget.RelativeLayout
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import android.widget.EditText
import androidx.appcompat.widget.SwitchCompat
import android.view.LayoutInflater
import android.view.ViewGroup
import androidx.recyclerview.widget.RecyclerView.ViewHolder
import uk.co.mrsheep.halive.core.QuickMessage
import uk.co.mrsheep.halive.core.OAuthConfig
import uk.co.mrsheep.halive.HAGeminiApp
import androidx.browser.customtabs.CustomTabsIntent
import android.widget.Toast
import java.util.UUID
import uk.co.mrsheep.halive.BuildConfig

class SettingsActivity : AppCompatActivity() {

    override fun onCreateOptionsMenu(menu: android.view.Menu): Boolean {
        menu.add("Voice memory").setOnMenuItemClickListener { showVoiceMemory(); true }
        return true
    }

    private fun showVoiceMemory() {
        val app = application as HAGeminiApp
        val config = uk.co.mrsheep.halive.core.FleetConfig
        val privateMode = config.incognito(this)
        fun change(method: String, enabled: Boolean? = null) {
            lifecycleScope.launch {
                try {
                    val state = kotlinx.coroutines.withContext(kotlinx.coroutines.Dispatchers.IO) {
                        val url = app.fleetBaseUrl ?: error("Configure Fleet first")
                        val origin = url.trim().trimEnd('/').toHttpUrl()
                        val rawRequest = okhttp3.Request.Builder()
                            .url(url.trim().trimEnd('/') + "/api/v1/memory" + if (method == "DELETE") "" else "/settings")
                        if (method == "PATCH") rawRequest.patch("{\"memory_enabled\":$enabled}".toRequestBody("application/json".toMediaType()))
                        if (method == "DELETE") rawRequest.delete()
                        val request = verifiedFleetRequest(
                            request = rawRequest.build(),
                            origin = origin,
                            token = app.fleetBearerToken,
                            privateMode = privateMode,
                            requestSigner = app.getFleetRequestSigner(url, app.fleetBearerToken)
                        )
                        app.sharedHttpClient.newBuilder().followRedirects(false).build().newCall(request).execute().use {
                            check(it.isSuccessful) { "Fleet returned HTTP ${it.code}" }
                            org.json.JSONObject(it.body?.string() ?: "{}").optBoolean("memory_enabled")
                        }
                    }
                    if (method == "GET") {
                        AlertDialog.Builder(this@SettingsActivity).setTitle("Voice memory")
                            .setItems(arrayOf(if(state) "Pause memory" else "Resume memory", if(privateMode) "Turn off incognito" else "Use incognito for new sessions", "Forget all saved memory")) { _, which ->
                                when(which) {
                                    0 -> change("PATCH", !state)
                                    1 -> config.setIncognito(this@SettingsActivity, !privateMode)
                                    2 -> AlertDialog.Builder(this@SettingsActivity).setMessage("Permanently delete your saved Fleet memory?").setNegativeButton("Cancel",null).setPositiveButton("Forget") { _, _ -> change("DELETE") }.show()
                                }
                            }.show()
                    } else Toast.makeText(this@SettingsActivity,"Fleet memory updated",Toast.LENGTH_SHORT).show()
                } catch (e: Exception) { Toast.makeText(this@SettingsActivity,e.message ?: "Fleet unavailable",Toast.LENGTH_LONG).show() }
            }
        }
        change("GET")
    }

    private val viewModel: SettingsViewModel by viewModels()

    private lateinit var toolbar: Toolbar

    // HA section
    private lateinit var haUrlText: TextView
    private lateinit var haAuthMethodText: TextView
    private lateinit var haEditButton: Button
    private lateinit var haTestButton: Button

    // Dialog reference for OAuth callback
    private var haEditDialog: AlertDialog? = null

    // Gemini section
    private lateinit var geminiApiKeyText: TextView
    private lateinit var geminiEditButton: Button
    private lateinit var geminiClearButton: Button
    private lateinit var conversationServiceText: TextView
    private lateinit var switchServiceButton: Button

    // Shared key section
    private lateinit var sharedKeySection: LinearLayout
    private lateinit var sharedKeyRadio: RadioButton
    private lateinit var localKeyRadio: RadioButton
    private lateinit var manageSharedKeyButton: Button
    private lateinit var apiKeySourceText: TextView

    // Live Session Tuning section
    private lateinit var liveThinkingLevelLabel: TextView
    private lateinit var liveThinkingLevelSpinner: Spinner
    private lateinit var compressionEnabledSwitch: SwitchCompat
    private lateinit var compressionSummaryText: TextView
    private lateinit var compressionTriggerInput: EditText
    private lateinit var compressionTargetInput: EditText
    private lateinit var compressionPreset32k: Button
    private lateinit var compressionPreset64k: Button
    private lateinit var compressionPreset96k: Button
    private lateinit var compressionPreset120k: Button
    private lateinit var compressionApplyButton: Button
    private lateinit var compressionResetButton: Button
    private var isUpdatingLiveSessionUi: Boolean = false

    // Debug section
    private lateinit var viewCrashLogsButton: Button
    private lateinit var shareCrashLogsButton: Button
    private lateinit var saveReceivedAudioSwitch: SwitchCompat

    // Wake word section
    private lateinit var wakeWordSection: LinearLayout
    private lateinit var wakeWordStatusText: TextView
    private lateinit var wakeWordDetailsText: TextView
    private lateinit var wakeWordConfigButton: Button

    // Camera settings section
    private lateinit var cameraSettingsSection: LinearLayout
    private lateinit var cameraResolutionSpinner: Spinner
    private lateinit var cameraFrameRateSpinner: Spinner

    // Meta Glasses section
    private lateinit var metaGlassesStatusText: TextView
    private lateinit var metaGlassesDevicesText: TextView
    private lateinit var metaGlassesRegisterButton: Button
    private lateinit var metaGlassesCameraPermButton: Button
    private var metaGlassesRegState: RegistrationState = RegistrationState.UNAVAILABLE
    private var metaGlassesLastError: String? = null

    private val glassesCameraPermissionLauncher = registerForActivityResult(
        Wearables.RequestPermissionContract()
    ) { result ->
        val status = result.getOrNull()
        val msg = when (status) {
            is PermissionStatus.Granted -> "Meta Glasses camera permission granted"
            is PermissionStatus.Denied -> "Meta Glasses camera permission denied"
            else -> "Meta Glasses permission error: ${result.errorOrNull()?.description ?: "unknown"}"
        }
        Toast.makeText(this, msg, Toast.LENGTH_LONG).show()
    }

    // Quick messages section
    private lateinit var quickMessagesRecyclerView: RecyclerView
    private lateinit var addQuickMessageButton: Button
    private lateinit var quickMessagesAdapter: QuickMessagesAdapter

    // Sync/Cache section
    private lateinit var syncCacheSection: LinearLayout
    private lateinit var lastSyncText: TextView
    private lateinit var forceSyncButton: Button
    private lateinit var clearCacheButton: Button
    private lateinit var syncProgressBar: ProgressBar

    // Test mode service
    private var testWakeWordService: WakeWordService? = null

    // Read-only overlay
    private lateinit var readOnlyOverlay: View
    private lateinit var readOnlyMessage: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_settings)

        toolbar = findViewById(R.id.toolbar)
        setSupportActionBar(toolbar)

        // Enable back button
        supportActionBar?.setDisplayHomeAsUpEnabled(true)

        // Get chat active state from intent
        val isChatActive = intent.getBooleanExtra("isChatActive", false)
        viewModel.isChatActive = isChatActive

        initViews()
        observeState()

        viewModel.loadSettings()
        viewModel.loadQuickMessages()
    }

    override fun onResume() {
        super.onResume()
        viewModel.loadSettings()
        refreshLiveSessionTuningUi()
    }

    private fun initViews() {
        // HA section
        haUrlText = findViewById(R.id.haUrlText)
        haAuthMethodText = findViewById(R.id.haAuthMethodText)
        haEditButton = findViewById(R.id.haEditButton)
        haTestButton = findViewById(R.id.haTestButton)

        haEditButton.setOnClickListener {
            showHAEditDialog()
        }

        haTestButton.setOnClickListener {
            viewModel.testHAConnection()
        }

        // Gemini section
        geminiApiKeyText = findViewById(R.id.geminiApiKeyText)
        geminiEditButton = findViewById(R.id.geminiEditButton)
        geminiClearButton = findViewById(R.id.geminiClearButton)
        conversationServiceText = findViewById(R.id.conversationServiceText)
        switchServiceButton = findViewById(R.id.switchServiceButton)

        geminiEditButton.setOnClickListener {
            showGeminiEditDialog()
        }

        geminiClearButton.setOnClickListener {
            showGeminiClearDialog()
        }

        // Shared key section
        sharedKeySection = findViewById(R.id.sharedKeySection)
        sharedKeyRadio = findViewById(R.id.sharedKeyRadio)
        localKeyRadio = findViewById(R.id.localKeyRadio)
        manageSharedKeyButton = findViewById(R.id.manageSharedKeyButton)
        apiKeySourceText = findViewById(R.id.apiKeySourceText)

        sharedKeyRadio.setOnClickListener {
            viewModel.setUseSharedKey(true)
        }

        localKeyRadio.setOnClickListener {
            viewModel.setUseSharedKey(false)
        }

        manageSharedKeyButton.setOnClickListener {
            showManageSharedKeyDialog()
        }

        // Service switching removed - only Gemini Direct API is supported

        // Live Session Tuning section
        liveThinkingLevelLabel = findViewById(R.id.liveThinkingLevelLabel)
        liveThinkingLevelSpinner = findViewById(R.id.liveThinkingLevelSpinner)
        compressionEnabledSwitch = findViewById(R.id.compressionEnabledSwitch)
        compressionSummaryText = findViewById(R.id.compressionSummaryText)
        compressionTriggerInput = findViewById(R.id.compressionTriggerInput)
        compressionTargetInput = findViewById(R.id.compressionTargetInput)
        compressionPreset32k = findViewById(R.id.compressionPreset32k)
        compressionPreset64k = findViewById(R.id.compressionPreset64k)
        compressionPreset96k = findViewById(R.id.compressionPreset96k)
        compressionPreset120k = findViewById(R.id.compressionPreset120k)
        compressionApplyButton = findViewById(R.id.compressionApplyButton)
        compressionResetButton = findViewById(R.id.compressionResetButton)
        setupLiveSessionTuning()

        // Debug section
        viewCrashLogsButton = findViewById(R.id.viewCrashLogsButton)
        shareCrashLogsButton = findViewById(R.id.shareCrashLogsButton)

        viewCrashLogsButton.setOnClickListener {
            showCrashLogsDialog()
        }

        shareCrashLogsButton.setOnClickListener {
            shareCrashLogs()
        }

        saveReceivedAudioSwitch = findViewById(R.id.saveReceivedAudioSwitch)
        saveReceivedAudioSwitch.isChecked = DebugConfig.isSaveReceivedAudioEnabled(this)
        saveReceivedAudioSwitch.setOnCheckedChangeListener { _, isChecked ->
            DebugConfig.setSaveReceivedAudioEnabled(this, isChecked)
        }

        // Wake word section
        wakeWordSection = findViewById(R.id.wakeWordSection)
        wakeWordStatusText = findViewById(R.id.wakeWordStatusText)
        wakeWordDetailsText = findViewById(R.id.wakeWordDetailsText)
        wakeWordConfigButton = findViewById(R.id.wakeWordConfigButton)

        wakeWordConfigButton.setOnClickListener {
            showWakeWordConfigDialog()
        }

        // Hide wake word section if not available in this build
        if (!BuildConfig.HAS_WAKE_WORD) {
            wakeWordSection.visibility = View.GONE
        }

        // Camera settings section
        cameraSettingsSection = findViewById(R.id.cameraSettingsSection)
        cameraResolutionSpinner = findViewById(R.id.cameraResolutionSpinner)
        cameraFrameRateSpinner = findViewById(R.id.cameraFrameRateSpinner)

        setupCameraSettings()

        // Meta Glasses section
        metaGlassesStatusText = findViewById(R.id.metaGlassesStatusText)
        metaGlassesDevicesText = findViewById(R.id.metaGlassesDevicesText)
        metaGlassesRegisterButton = findViewById(R.id.metaGlassesRegisterButton)
        metaGlassesCameraPermButton = findViewById(R.id.metaGlassesCameraPermButton)
        setupMetaGlassesSection()

        // Quick messages section
        quickMessagesRecyclerView = findViewById(R.id.quickMessagesRecyclerView)
        addQuickMessageButton = findViewById(R.id.addQuickMessageButton)

        quickMessagesAdapter = QuickMessagesAdapter(
            onEditClick = { qm -> showAddEditQuickMessageDialog(qm) },
            onDeleteClick = { qm -> showDeleteQuickMessageDialog(qm) },
            onToggleClick = { qm -> viewModel.toggleQuickMessageEnabled(qm.id) }
        )

        quickMessagesRecyclerView.adapter = quickMessagesAdapter
        quickMessagesRecyclerView.layoutManager = LinearLayoutManager(this)

        addQuickMessageButton.setOnClickListener {
            showAddEditQuickMessageDialog(null)
        }

        // Sync/Cache section
        syncCacheSection = findViewById(R.id.syncCacheSection)
        lastSyncText = findViewById(R.id.lastSyncText)
        forceSyncButton = findViewById(R.id.forceSyncButton)
        clearCacheButton = findViewById(R.id.clearCacheButton)
        syncProgressBar = findViewById(R.id.syncProgressBar)

        setupCacheSection()

        // Read-only overlay
        readOnlyOverlay = findViewById(R.id.readOnlyOverlay)
        readOnlyMessage = findViewById(R.id.readOnlyMessage)
    }

    private fun observeState() {
        lifecycleScope.launch {
            viewModel.settingsState.collect { state ->
                updateUIForState(state)
            }
        }

        lifecycleScope.launch {
            viewModel.quickMessages.collect { messages ->
                quickMessagesAdapter.submitList(messages)
            }
        }
    }

    private fun updateUIForState(state: SettingsState) {
        when (state) {
            is SettingsState.Loaded -> {
                // Update UI with current config
                haUrlText.text = state.haUrl
                haAuthMethodText.text = state.authMethod
                geminiApiKeyText.text = if (state.geminiApiKey != "Not configured") "••••••••" else "Not configured"

                // Update conversation service display
                conversationServiceText.text = state.conversationService

                // Switch button hidden - only Gemini Direct API is supported
                switchServiceButton.visibility = View.GONE

                // Update shared key UI
                if (state.hasSharedKey) {
                    sharedKeySection.visibility = View.VISIBLE
                    sharedKeyRadio.isChecked = state.isUsingSharedKey
                    localKeyRadio.isChecked = !state.isUsingSharedKey
                    apiKeySourceText.text = if (state.isUsingSharedKey) "Using shared key" else "Using local key"
                    manageSharedKeyButton.visibility = if (state.sharedConfigAvailable) View.VISIBLE else View.GONE
                } else {
                    sharedKeySection.visibility = View.GONE
                    apiKeySourceText.text = "Using local key"
                    manageSharedKeyButton.visibility = if (state.sharedConfigAvailable) View.VISIBLE else View.GONE
                }

                // Update wake word display
                wakeWordStatusText.text = if (state.wakeWordEnabled) "Enabled" else "Disabled"
                wakeWordDetailsText.text = state.wakeWordDetails
                wakeWordConfigButton.isEnabled = !state.isReadOnly

                // Enable/disable buttons based on read-only state
                haEditButton.isEnabled = !state.isReadOnly
                haTestButton.isEnabled = !state.isReadOnly
                geminiEditButton.isEnabled = !state.isReadOnly
                geminiClearButton.isEnabled = !state.isReadOnly
                switchServiceButton.isEnabled = !state.isReadOnly
                setLiveSessionTuningEnabled(!state.isReadOnly)

                // Show/hide read-only overlay
                if (state.isReadOnly) {
                    readOnlyOverlay.visibility = View.VISIBLE
                    readOnlyMessage.text = "Stop chat to modify settings"
                } else {
                    readOnlyOverlay.visibility = View.GONE
                }
            }
            is SettingsState.TestingConnection -> {
                haTestButton.isEnabled = false
                haTestButton.text = "Testing..."
            }
            is SettingsState.ConnectionSuccess -> {
                haTestButton.isEnabled = true
                haTestButton.text = "✓ Test Connection"
                showSuccessDialog(state.message)
            }
            is SettingsState.ConnectionFailed -> {
                haTestButton.isEnabled = true
                haTestButton.text = "✗ Test Connection"
                showErrorDialog(state.error)
            }
        }
    }

    private fun showHAEditDialog() {
        val dialogView = layoutInflater.inflate(R.layout.dialog_ha_config, null)

        val urlInput = dialogView.findViewById<android.widget.EditText>(R.id.oauthUrlInput)
        val tokenInput = dialogView.findViewById<android.widget.EditText>(R.id.fleetTokenInput)
        val termuxPresetButton = dialogView.findViewById<Button>(R.id.termuxPresetButton)
        val remotePresetButton = dialogView.findViewById<Button>(R.id.remotePresetButton)

        val app = application as HAGeminiApp
        urlInput.setText(app.fleetBaseUrl ?: uk.co.mrsheep.halive.core.FleetConfig.LOCAL_TERMUX_URL)
        tokenInput.setText(app.fleetBearerToken ?: "")

        termuxPresetButton.setOnClickListener {
            val saved = uk.co.mrsheep.halive.core.FleetConfig.getPairedBridge(
                this,
                uk.co.mrsheep.halive.core.FleetConfig.LOCAL_TERMUX_BRIDGE_ID
            )
            urlInput.setText(saved?.url?.ifBlank { uk.co.mrsheep.halive.core.FleetConfig.LOCAL_TERMUX_URL } ?: uk.co.mrsheep.halive.core.FleetConfig.LOCAL_TERMUX_URL)
            tokenInput.setText(saved?.bearerToken.orEmpty())
            urlInput.error = null
        }

        remotePresetButton.setOnClickListener {
            val saved = uk.co.mrsheep.halive.core.FleetConfig.getPairedBridges(this)
                .firstOrNull { !uk.co.mrsheep.halive.core.FleetConfig.isLoopbackUrl(it.url) }
            urlInput.setText(saved?.url.orEmpty())
            tokenInput.setText(saved?.bearerToken.orEmpty())
            urlInput.error = null
            urlInput.requestFocus()
        }

        val dialog = AlertDialog.Builder(this)
            .setTitle("Edit Fleet MCP Bridge")
            .setView(dialogView)
            .setPositiveButton("Save", null)
            .setNegativeButton("Cancel", null)
            .create()

        haEditDialog = dialog

        dialog.setOnShowListener {
            val saveButton = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
            saveButton.setOnClickListener {
                val url = urlInput.text.toString().trim()
                val token = tokenInput.text.toString().trim()
                if (!uk.co.mrsheep.halive.core.FleetConfig.isValidUrl(url)) {
                    urlInput.error = "URL must start with http:// or https://"
                    return@setOnClickListener
                }
                viewModel.saveFleetConfig(url, token)
                dialog.dismiss()
            }
        }

        dialog.setOnDismissListener {
            haEditDialog = null
        }

        dialog.show()
    }

    private fun showGeminiEditDialog() {
        val dialogView = layoutInflater.inflate(R.layout.dialog_gemini_config, null)
        val apiKeyInput = dialogView.findViewById<android.widget.EditText>(R.id.geminiApiKeyInput)

        // Load current API key from GeminiConfig
        val currentApiKey = GeminiConfig.getApiKey(this) ?: ""
        apiKeyInput.setText(currentApiKey)

        val dialog = AlertDialog.Builder(this)
            .setTitle("Edit Gemini API Key")
            .setView(dialogView)
            .setPositiveButton("Save", null) // Set to null, we'll override below
            .setNegativeButton("Cancel", null)
            .create()

        dialog.setOnShowListener {
            val saveButton = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
            saveButton.setOnClickListener {
                val newApiKey = apiKeyInput.text.toString().trim()

                // Validate input
                if (newApiKey.isBlank()) {
                    apiKeyInput.error = "API key is required"
                    return@setOnClickListener
                }

                // Save API key
                viewModel.saveGeminiApiKey(newApiKey)

                // Close dialog
                dialog.dismiss()
            }
        }

        dialog.show()
    }

    private fun showGeminiClearDialog() {
        AlertDialog.Builder(this)
            .setTitle("Remove Gemini API Key?")
            .setMessage("Remove Gemini API key from this device?")
            .setPositiveButton("Remove") { _, _ ->
                viewModel.clearGeminiApiKey()
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun showManageSharedKeyDialog() {
        val dialogView = layoutInflater.inflate(R.layout.dialog_gemini_config, null)
        val apiKeyInput = dialogView.findViewById<EditText>(R.id.geminiApiKeyInput)

        val dialog = AlertDialog.Builder(this)
            .setTitle("Manage Shared Gemini Key")
            .setMessage("This key will be available to all devices in your household.")
            .setView(dialogView)
            .setPositiveButton("Save to Shared") { _, _ ->
                val apiKey = apiKeyInput.text.toString().trim()
                if (apiKey.isNotBlank()) {
                    viewModel.setSharedGeminiKey(apiKey)
                }
            }
            .setNegativeButton("Cancel", null)
            .create()

        dialog.show()
    }

    private fun showWakeWordConfigDialog() {
        val dialogView = layoutInflater.inflate(R.layout.dialog_wake_word_config, null)

        // Load current settings
        val currentSettings = WakeWordConfig.getSettings(this)

        // Threshold seekbar
        val thresholdSeekBar = dialogView.findViewById<SeekBar>(R.id.thresholdSeekBar)
        val thresholdValue = dialogView.findViewById<TextView>(R.id.thresholdValue)

        // Convert 0.3-0.8 range to 0-100 seekbar
        val thresholdToProgress = { threshold: Float -> ((threshold - 0.3f) / 0.5f * 100f).toInt() }
        val progressToThreshold = { progress: Int -> 0.3f + (progress / 100f) * 0.5f }

        thresholdSeekBar.progress = thresholdToProgress(currentSettings.threshold)
        thresholdValue.text = String.format("%.2f", currentSettings.threshold)

        // Note: SeekBar listener is set in setupTestMode() to handle both
        // threshold value updates and test mode marker positioning

        // Thread count spinner
        val threadCountSpinner = dialogView.findViewById<Spinner>(R.id.threadCountSpinner)
        val threadOptions = listOf("1", "2", "4", "8")
        threadCountSpinner.adapter = ArrayAdapter(this, android.R.layout.simple_spinner_item, threadOptions).apply {
            setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
        }
        val currentThreadCount = currentSettings.threadCount
        threadCountSpinner.setSelection(threadOptions.indexOf(currentThreadCount.toString()).coerceAtLeast(0))

        // Execution mode radio buttons
        val radioExecutionSequential = dialogView.findViewById<RadioButton>(R.id.radioExecutionSequential)
        val radioExecutionParallel = dialogView.findViewById<RadioButton>(R.id.radioExecutionParallel)
        val currentExecutionMode = currentSettings.executionMode
        when (currentExecutionMode) {
            ExecutionMode.SEQUENTIAL -> radioExecutionSequential.isChecked = true
            ExecutionMode.PARALLEL -> radioExecutionParallel.isChecked = true
        }

        // Optimization level radio buttons
        val radioOptNone = dialogView.findViewById<RadioButton>(R.id.radioOptNone)
        val radioOptBasic = dialogView.findViewById<RadioButton>(R.id.radioOptBasic)
        val radioOptExtended = dialogView.findViewById<RadioButton>(R.id.radioOptExtended)
        val radioOptAll = dialogView.findViewById<RadioButton>(R.id.radioOptAll)
        val currentOptLevel = currentSettings.optimizationLevel
        when (currentOptLevel) {
            OptimizationLevel.NO_OPT -> radioOptNone.isChecked = true
            OptimizationLevel.BASIC_OPT -> radioOptBasic.isChecked = true
            OptimizationLevel.EXTENDED_OPT -> radioOptExtended.isChecked = true
            OptimizationLevel.ALL_OPT -> radioOptAll.isChecked = true
        }

        // Runtime radio buttons
        val radioRuntimeOnnx = dialogView.findViewById<RadioButton>(R.id.radioRuntimeOnnx)
        val radioRuntimeTflite = dialogView.findViewById<RadioButton>(R.id.radioRuntimeTflite)
        val runtimeGroup = dialogView.findViewById<RadioGroup>(R.id.runtimeGroup)
        val currentRuntime = currentSettings.runtime
        when (currentRuntime) {
            WakeWordRuntime.ONNX -> radioRuntimeOnnx.isChecked = true
            WakeWordRuntime.TFLITE -> radioRuntimeTflite.isChecked = true
        }

        // Hide runtime selector if only one runtime available
        if (!BuildConfig.HAS_ONNX || !BuildConfig.HAS_TFLITE) {
            // Find the "Inference Runtime:" label and hide it along with the radio group
            val runtimeLabel = dialogView.findViewById<TextView?>(R.id.runtimeLabel)
            runtimeLabel?.visibility = View.GONE
            runtimeGroup.visibility = View.GONE
        }

        // Build dialog
        val dialog = AlertDialog.Builder(this)
            .setTitle("Configure Wake Word Detection")
            .setView(dialogView)
            .setPositiveButton("Save", null)
            .setNegativeButton("Cancel", null)
            .create()

        dialog.setOnShowListener {
            val saveButton = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
            saveButton.setOnClickListener {
                val threshold = progressToThreshold(thresholdSeekBar.progress)
                val threadCount = threadOptions[threadCountSpinner.selectedItemPosition].toInt()

                val executionMode = if (radioExecutionParallel.isChecked) {
                    ExecutionMode.PARALLEL
                } else {
                    ExecutionMode.SEQUENTIAL
                }

                val optimizationLevel = when {
                    radioOptNone.isChecked -> OptimizationLevel.NO_OPT
                    radioOptExtended.isChecked -> OptimizationLevel.EXTENDED_OPT
                    radioOptAll.isChecked -> OptimizationLevel.ALL_OPT
                    else -> OptimizationLevel.BASIC_OPT
                }

                val runtime = if (radioRuntimeTflite.isChecked) {
                    WakeWordRuntime.TFLITE
                } else {
                    WakeWordRuntime.ONNX
                }

                val newSettings = WakeWordSettings(
                    enabled = currentSettings.enabled,
                    threshold = threshold,
                    threadCount = threadCount,
                    executionMode = executionMode,
                    optimizationLevel = optimizationLevel,
                    runtime = runtime
                )

                viewModel.saveWakeWordSettings(newSettings)
                dialog.dismiss()
            }
        }

        dialog.show()

        // Set up test mode UI
        setupTestMode(dialogView, dialog, currentSettings)
    }

    private fun setupTestMode(dialogView: View, dialog: AlertDialog, settings: WakeWordSettings) {
        val testCurrentScore = dialogView.findViewById<TextView>(R.id.testCurrentScore)
        val testPeakScore = dialogView.findViewById<TextView>(R.id.testPeakScore)
        val testScoreProgress = dialogView.findViewById<ProgressBar>(R.id.testScoreProgress)
        val testThresholdMarker = dialogView.findViewById<View>(R.id.testThresholdMarker)
        val testStatusText = dialogView.findViewById<TextView>(R.id.testStatusText)
        val testButton = dialogView.findViewById<Button>(R.id.testButton)
        val thresholdSeekBar = dialogView.findViewById<SeekBar>(R.id.thresholdSeekBar)
        val testSection = dialogView.findViewById<LinearLayout>(R.id.testSection)

        var peakScore = 0.0f
        var isTestActive = false
        var triggerCount = 0
        var lastTriggerTime = 0L

        // Helper to convert threshold (0.3-0.8) to progress bar position (0-100)
        val thresholdToProgress = { threshold: Float -> ((threshold - 0.3f) / 0.5f * 100f).toInt() }
        val progressToThreshold = { progress: Int -> 0.3f + (progress / 100f) * 0.5f }

        // Update threshold marker position when seekbar changes
        val updateThresholdMarker = {
            val threshold = progressToThreshold(thresholdSeekBar.progress)
            val markerPosition = thresholdToProgress(threshold)
            val layoutParams = testThresholdMarker.layoutParams as RelativeLayout.LayoutParams
            layoutParams.leftMargin = (testScoreProgress.width * markerPosition / 100f).toInt()
            testThresholdMarker.layoutParams = layoutParams
        }

        // Update marker when seekbar changes
        thresholdSeekBar.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(seekBar: SeekBar?, progress: Int, fromUser: Boolean) {
                // Update threshold value display (already handled by existing code)
                val threshold = progressToThreshold(progress)
                dialogView.findViewById<TextView>(R.id.thresholdValue).text = String.format("%.2f", threshold)
                // Update marker position
                updateThresholdMarker()
            }
            override fun onStartTrackingTouch(seekBar: SeekBar?) {}
            override fun onStopTrackingTouch(seekBar: SeekBar?) {}
        })

        // Position marker initially (post to ensure layout is complete)
        testScoreProgress.post { updateThresholdMarker() }

        testButton.setOnClickListener {
            if (!isTestActive) {
                // Check microphone permission
                if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
                    != PackageManager.PERMISSION_GRANTED) {
                    testStatusText.text = "Microphone permission required"
                    return@setOnClickListener
                }

                // Start test
                try {
                    testWakeWordService = WakeWordService(this) {
                        // No-op for wake word detection - test mode only
                    }

                    peakScore = 0.0f
                    triggerCount = 0
                    lastTriggerTime = 0L
                    testCurrentScore.text = "0.00"
                    testPeakScore.text = "0.00"
                    testScoreProgress.progress = 0

                    // Start test mode
                    testWakeWordService?.startTestMode { score ->
                        // Update UI with live score
                        testCurrentScore.text = String.format("%.2f", score)

                        // Update peak
                        if (score > peakScore) {
                            peakScore = score
                            testPeakScore.text = String.format("%.2f", peakScore)
                        }

                        // Update progress bar (convert 0.0-1.0 to 0-100)
                        testScoreProgress.progress = (score * 100).toInt()

                        // Check if score crosses threshold
                        val currentThreshold = progressToThreshold(thresholdSeekBar.progress)
                        val currentTime = System.currentTimeMillis()

                        if (score > currentThreshold) {
                            // Trigger detected!
                            if (currentTime - lastTriggerTime > 500) {
                                // Only increment if it's been >500ms since last trigger (debounce)
                                triggerCount++
                                lastTriggerTime = currentTime
                            }
                            // Flash green background
                            testSection.setBackgroundColor(0x4000FF00) // Semi-transparent green
                            testStatusText.text = "✓ DETECTED! ($triggerCount detections)"
                        } else if (currentTime - lastTriggerTime < 2000) {
                            // Keep showing trigger message for 2 seconds
                            testSection.setBackgroundColor(0x4000FF00)
                            testStatusText.text = "✓ DETECTED! ($triggerCount detections)"
                        } else {
                            // Back to normal
                            testSection.setBackgroundColor(0x00000000) // Transparent
                            if (triggerCount > 0) {
                                testStatusText.text = "Listening... ($triggerCount detections)"
                            } else {
                                testStatusText.text = "Listening..."
                            }
                        }
                    }

                    isTestActive = true
                    testButton.text = "Stop Test"
                    testStatusText.text = "Listening..."

                } catch (e: Exception) {
                    testStatusText.text = "Error: ${e.message}"
                }
            } else {
                // Stop test
                testWakeWordService?.stopTestMode()
                testWakeWordService?.destroy()
                testWakeWordService = null

                isTestActive = false
                testButton.text = "Start Test"
                testStatusText.text = "Tap Start to begin testing"
                testSection.setBackgroundColor(0x00000000) // Transparent
            }
        }

        // Clean up test on dialog dismiss
        dialog.setOnDismissListener {
            if (isTestActive) {
                testWakeWordService?.stopTestMode()
                testWakeWordService?.destroy()
                testWakeWordService = null
            }
        }
    }

    private fun showSuccessDialog(message: String) {
        AlertDialog.Builder(this)
            .setTitle("Success")
            .setMessage(message)
            .setPositiveButton("OK", null)
            .show()
    }

    private fun showErrorDialog(error: String) {
        AlertDialog.Builder(this)
            .setTitle("Error")
            .setMessage(error)
            .setPositiveButton("OK", null)
            .show()
    }

    private fun showCrashLogsDialog() {
        val logContent = CrashLogger.readLog(this)

        // Create a scrollable TextView for the log content
        val scrollView = ScrollView(this)
        val textView = TextView(this)
        textView.text = logContent
        textView.textSize = 10f
        textView.setPadding(16, 16, 16, 16)
        textView.setTextIsSelectable(true)
        scrollView.addView(textView)

        AlertDialog.Builder(this)
            .setTitle("Crash Logs")
            .setView(scrollView)
            .setPositiveButton("Close", null)
            .setNeutralButton("Clear Logs") { _, _ ->
                CrashLogger.clearLog(this)
                showSuccessDialog("Crash logs cleared")
            }
            .show()
    }

    private fun shareCrashLogs() {
        try {
            val logFile = CrashLogger.getLogFile(this)

            if (!logFile.exists() || logFile.length() == 0L) {
                showErrorDialog("No crash logs to share")
                return
            }

            val uri = FileProvider.getUriForFile(
                this,
                "${packageName}.fileprovider",
                logFile
            )

            val shareIntent = Intent(Intent.ACTION_SEND).apply {
                type = "text/plain"
                putExtra(Intent.EXTRA_STREAM, uri)
                putExtra(Intent.EXTRA_SUBJECT, "Pax Crash Logs")
                putExtra(Intent.EXTRA_TEXT, "Attached are the crash logs from Pax")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }

            startActivity(Intent.createChooser(shareIntent, "Share crash logs"))
        } catch (e: Exception) {
            showErrorDialog("Failed to share logs: ${e.message}")
        }
    }

    private fun showAddEditQuickMessageDialog(quickMessage: QuickMessage?) {
        val dialogView = layoutInflater.inflate(R.layout.dialog_quick_message_config, null)
        val labelInput = dialogView.findViewById<EditText>(R.id.quickMessageLabelInput)
        val messageInput = dialogView.findViewById<EditText>(R.id.quickMessageInput)

        val isEdit = quickMessage != null
        val title = if (isEdit) "Edit Quick Message" else "Add Quick Message"

        if (isEdit) {
            labelInput.setText(quickMessage!!.label)
            messageInput.setText(quickMessage.message)
        }

        val dialog = AlertDialog.Builder(this)
            .setTitle(title)
            .setView(dialogView)
            .setPositiveButton("Save", null)
            .setNegativeButton("Cancel", null)
            .create()

        dialog.setOnShowListener {
            val saveButton = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
            saveButton.setOnClickListener {
                val label = labelInput.text.toString().trim()
                val message = messageInput.text.toString().trim()

                if (label.isBlank()) {
                    labelInput.error = "Label is required"
                    return@setOnClickListener
                }
                if (message.isBlank()) {
                    messageInput.error = "Message is required"
                    return@setOnClickListener
                }

                if (isEdit) {
                    val updated = quickMessage!!.copy(label = label, message = message)
                    viewModel.updateQuickMessage(updated)
                } else {
                    val newQm = QuickMessage(
                        id = UUID.randomUUID().toString(),
                        label = label,
                        message = message,
                        enabled = true
                    )
                    viewModel.addQuickMessage(newQm)
                }

                dialog.dismiss()
            }
        }

        dialog.show()
    }

    private fun showDeleteQuickMessageDialog(quickMessage: QuickMessage) {
        AlertDialog.Builder(this)
            .setTitle("Delete Quick Message?")
            .setMessage("Delete \"${quickMessage.label}\"?")
            .setPositiveButton("Delete") { _, _ ->
                viewModel.deleteQuickMessage(quickMessage.id)
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun setupLiveSessionTuning() {
        val thinkingOptions = listOf("Minimal", "Low", "Medium", "High")
        val thinkingValues = listOf("minimal", "low", "medium", "high")
        liveThinkingLevelSpinner.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_item,
            thinkingOptions
        ).apply {
            setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
        }

        liveThinkingLevelSpinner.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long) {
                if (isUpdatingLiveSessionUi) return
                val selectedValue = thinkingValues.getOrNull(position) ?: return
                lifecycleScope.launch {
                    try {
                        val app = application as HAGeminiApp
                        val active = app.profileService.getActiveProfile() ?: return@launch
                        if (!active.thinkingLevel.equals(selectedValue, ignoreCase = true)) {
                            app.profileService.updateProfile(active.copy(thinkingLevel = selectedValue))
                            Toast.makeText(
                                this@SettingsActivity,
                                "Thinking level set to ${thinkingOptions[position]} (${active.name})",
                                Toast.LENGTH_SHORT
                            ).show()
                        }
                    } catch (e: Exception) {
                        Toast.makeText(
                            this@SettingsActivity,
                            "Failed updating thinking level: ${e.message}",
                            Toast.LENGTH_LONG
                        ).show()
                    }
                }
            }

            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
        }

        compressionEnabledSwitch.setOnCheckedChangeListener { _, isChecked ->
            if (isUpdatingLiveSessionUi) return@setOnCheckedChangeListener
            val current = LiveSessionConfig.getSettings(this)
            val saved = LiveSessionConfig.saveSettings(this, current.copy(compressionEnabled = isChecked))
            renderCompressionSettings(saved)
            Toast.makeText(
                this,
                if (saved.compressionEnabled) "Context compression enabled" else "Context compression disabled",
                Toast.LENGTH_SHORT
            ).show()
        }

        fun applyPreset(trigger: Long, target: Long) {
            val saved = LiveSessionConfig.saveSettings(
                this,
                LiveSessionSettings(
                    compressionEnabled = true,
                    compressionTriggerTokens = trigger,
                    compressionTargetTokens = target
                )
            )
            renderCompressionSettings(saved)
            Toast.makeText(
                this,
                "Saved compression: ${saved.compressionTriggerTokens / 1000}k → ${saved.compressionTargetTokens / 1000}k",
                Toast.LENGTH_SHORT
            ).show()
        }

        compressionPreset32k.setOnClickListener { applyPreset(32_000L, 16_000L) }
        compressionPreset64k.setOnClickListener { applyPreset(64_000L, 32_000L) }
        compressionPreset96k.setOnClickListener { applyPreset(96_000L, 48_000L) }
        compressionPreset120k.setOnClickListener { applyPreset(120_000L, 64_000L) }

        compressionApplyButton.setOnClickListener {
            val rawTrigger = compressionTriggerInput.text.toString().trim().replace(",", "").toLongOrNull()
            val rawTarget = compressionTargetInput.text.toString().trim().replace(",", "").toLongOrNull()
            if (rawTrigger == null) {
                compressionTriggerInput.error = "Enter a valid number"
                return@setOnClickListener
            }
            if (rawTarget == null) {
                compressionTargetInput.error = "Enter a valid number"
                return@setOnClickListener
            }
            compressionTriggerInput.error = null
            compressionTargetInput.error = null
            val saved = LiveSessionConfig.saveSettings(
                this,
                LiveSessionSettings(
                    compressionEnabled = compressionEnabledSwitch.isChecked,
                    compressionTriggerTokens = rawTrigger,
                    compressionTargetTokens = rawTarget
                )
            )
            renderCompressionSettings(saved)
            Toast.makeText(
                this,
                "Saved: trigger ${String.format("%,d", saved.compressionTriggerTokens)}, target ${String.format("%,d", saved.compressionTargetTokens)}",
                Toast.LENGTH_SHORT
            ).show()
        }

        compressionResetButton.setOnClickListener {
            val defaults = LiveSessionConfig.resetToDefaults(this)
            renderCompressionSettings(defaults)
            Toast.makeText(
                this,
                "Reset compression defaults (64k → 32k)",
                Toast.LENGTH_SHORT
            ).show()
        }

        refreshLiveSessionTuningUi()
    }

    private fun refreshLiveSessionTuningUi() {
        val current = LiveSessionConfig.getSettings(this)
        renderCompressionSettings(current)

        val thinkingValues = listOf("minimal", "low", "medium", "high")
        lifecycleScope.launch {
            val app = application as HAGeminiApp
            val active = app.profileService.getActiveProfile()
            isUpdatingLiveSessionUi = true
            try {
                if (active != null) {
                    liveThinkingLevelLabel.text = "Thinking Level (${active.name}):"
                    val idx = thinkingValues.indexOf(active.thinkingLevel.lowercase()).takeIf { it >= 0 } ?: 2
                    liveThinkingLevelSpinner.setSelection(idx, false)
                } else {
                    liveThinkingLevelLabel.text = "Thinking Level (Active Profile):"
                }
            } finally {
                isUpdatingLiveSessionUi = false
            }
        }
    }

    private fun renderCompressionSettings(settings: LiveSessionSettings) {
        isUpdatingLiveSessionUi = true
        try {
            compressionEnabledSwitch.isChecked = settings.compressionEnabled
            compressionTriggerInput.setText(settings.compressionTriggerTokens.toString())
            compressionTargetInput.setText(settings.compressionTargetTokens.toString())
            compressionSummaryText.text = if (settings.compressionEnabled) {
                "Trigger: ${String.format("%,d", settings.compressionTriggerTokens)} • Target: ${String.format("%,d", settings.compressionTargetTokens)} tokens"
            } else {
                "Disabled (uses full uncompacted model window)"
            }
            val inputsEnabled = settings.compressionEnabled && !viewModel.isChatActive
            compressionTriggerInput.isEnabled = inputsEnabled
            compressionTargetInput.isEnabled = inputsEnabled
            compressionApplyButton.isEnabled = inputsEnabled
        } finally {
            isUpdatingLiveSessionUi = false
        }
    }

    private fun setLiveSessionTuningEnabled(enabled: Boolean) {
        liveThinkingLevelSpinner.isEnabled = enabled
        compressionEnabledSwitch.isEnabled = enabled
        val compressionOn = compressionEnabledSwitch.isChecked
        compressionTriggerInput.isEnabled = enabled && compressionOn
        compressionTargetInput.isEnabled = enabled && compressionOn
        compressionApplyButton.isEnabled = enabled && compressionOn
        compressionResetButton.isEnabled = enabled
        compressionPreset32k.isEnabled = enabled
        compressionPreset64k.isEnabled = enabled
        compressionPreset96k.isEnabled = enabled
        compressionPreset120k.isEnabled = enabled
    }

    private fun setupCameraSettings() {
        val currentSettings = CameraConfig.getSettings(this)

        // Setup resolution spinner
        val resolutionOptions = CameraResolution.entries.map { it.displayName }
        cameraResolutionSpinner.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_item,
            resolutionOptions
        ).apply {
            setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
        }
        cameraResolutionSpinner.setSelection(CameraResolution.entries.indexOf(currentSettings.resolution))

        cameraResolutionSpinner.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long) {
                val newResolution = CameraResolution.entries[position]
                val settings = CameraConfig.getSettings(this@SettingsActivity)
                if (settings.resolution != newResolution) {
                    CameraConfig.saveSettings(this@SettingsActivity, settings.copy(resolution = newResolution))
                }
            }
            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
        }

        // Setup frame rate spinner
        val frameRateOptions = CameraFrameRate.entries.map { it.displayName }
        cameraFrameRateSpinner.adapter = ArrayAdapter(
            this,
            android.R.layout.simple_spinner_item,
            frameRateOptions
        ).apply {
            setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
        }
        cameraFrameRateSpinner.setSelection(CameraFrameRate.entries.indexOf(currentSettings.frameRate))

        cameraFrameRateSpinner.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long) {
                val newFrameRate = CameraFrameRate.entries[position]
                val settings = CameraConfig.getSettings(this@SettingsActivity)
                if (settings.frameRate != newFrameRate) {
                    CameraConfig.saveSettings(this@SettingsActivity, settings.copy(frameRate = newFrameRate))
                }
            }
            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
        }
    }

    private fun setupCacheSection() {
        val app = application as HAGeminiApp

        if (app.isSharedConfigAvailable()) {
            syncCacheSection.visibility = View.VISIBLE

            // No caching anymore - profiles are always fetched fresh
            lastSyncText.text = "Profiles load fresh from Home Assistant"

            // Clear cache button is no longer needed
            clearCacheButton.visibility = View.GONE

            forceSyncButton.setOnClickListener {
                forceSync()
            }
        } else {
            syncCacheSection.visibility = View.GONE
        }
    }

    private fun forceSync() {
        lifecycleScope.launch {
            forceSyncButton.isEnabled = false
            syncProgressBar.visibility = View.VISIBLE

            try {
                val app = application as HAGeminiApp
                app.fetchSharedConfig()
                app.profileService.refreshProfiles()
                Toast.makeText(this@SettingsActivity, "Sync complete", Toast.LENGTH_SHORT).show()
            } catch (e: Exception) {
                Toast.makeText(
                    this@SettingsActivity,
                    uk.co.mrsheep.halive.core.ErrorMessages.forSyncError(e),
                    Toast.LENGTH_LONG
                ).show()
            }

            forceSyncButton.isEnabled = true
            syncProgressBar.visibility = View.GONE
        }
    }

    private fun setupMetaGlassesSection() {
        metaGlassesRegisterButton.setOnClickListener {
            val initialized = runCatching { MetaWearablesSdkCameraBridge.ensureInitialized(this) }.getOrDefault(false)
            if (!initialized) {
                Toast.makeText(this, "Meta Wearables SDK failed to initialize. Verify Meta AI app is installed.", Toast.LENGTH_LONG).show()
                return@setOnClickListener
            }
            runCatching {
                if (MetaGlassesUiFormatter.shouldTriggerRegistration(metaGlassesRegState)) {
                    Wearables.startRegistration(this)
                } else {
                    Wearables.startUnregistration(this)
                }
            }.onFailure { err ->
                metaGlassesLastError = err.message ?: "Registration launch failed"
                metaGlassesStatusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(metaGlassesRegState, metaGlassesLastError)
                Toast.makeText(this, "Meta Glasses error: ${err.message}", Toast.LENGTH_LONG).show()
            }
        }

        metaGlassesCameraPermButton.setOnClickListener {
            runCatching {
                glassesCameraPermissionLauncher.launch(Permission.CAMERA)
            }.onFailure { err ->
                Toast.makeText(this, "Meta Glasses permission error: ${err.message}", Toast.LENGTH_LONG).show()
            }
        }

        val sdkReady = runCatching { MetaWearablesSdkCameraBridge.ensureInitialized(this) }.getOrDefault(false)
        if (!sdkReady) {
            metaGlassesStatusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(
                RegistrationState.UNAVAILABLE,
                "Meta Wearables SDK not initialized"
            )
            metaGlassesDevicesText.text = MetaGlassesUiFormatter.formatDevicesSummary(RegistrationState.UNAVAILABLE, emptyList())
            return
        }

        lifecycleScope.launch {
            launch {
                runCatching {
                    Wearables.registrationErrorStream.collect { regError ->
                        metaGlassesLastError = regError.description
                        metaGlassesStatusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(metaGlassesRegState, metaGlassesLastError)
                        Toast.makeText(this@SettingsActivity, "Meta Glasses: ${regError.description}", Toast.LENGTH_LONG).show()
                    }
                }
            }
            launch {
                runCatching {
                    combine(Wearables.registrationState, Wearables.devices) { state, deviceIds ->
                        val summaries = deviceIds.map { id ->
                            MetaGlassesUiFormatter.fromSdkDevice(id, Wearables.devicesMetadata[id]?.value)
                        }.sortedBy { it.name.lowercase() }
                        state to summaries
                    }.collect { (state, summaries) ->
                        metaGlassesRegState = state
                        if (state == RegistrationState.REGISTERED) {
                            metaGlassesLastError = null
                        }
                        metaGlassesStatusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(state, metaGlassesLastError)
                        metaGlassesDevicesText.text = MetaGlassesUiFormatter.formatDevicesSummary(state, summaries)
                        metaGlassesRegisterButton.text = MetaGlassesUiFormatter.primaryActionLabel(state)
                        metaGlassesRegisterButton.isEnabled = MetaGlassesUiFormatter.isPrimaryActionEnabled(state)

                        if (state == RegistrationState.REGISTERED) {
                            val permGranted = runCatching {
                                Wearables.checkPermissionStatus(Permission.CAMERA).getOrNull() is PermissionStatus.Granted
                            }.getOrDefault(false)
                            metaGlassesCameraPermButton.visibility = if (permGranted) View.GONE else View.VISIBLE
                        } else {
                            metaGlassesCameraPermButton.visibility = View.GONE
                        }
                    }
                }.onFailure { err ->
                    metaGlassesStatusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(
                        RegistrationState.UNAVAILABLE,
                        err.message
                    )
                }
            }
        }
    }

    override fun onSupportNavigateUp(): Boolean {
        finish()
        return true
    }
}

// Quick Messages Adapter
private class QuickMessagesAdapter(
    private val onEditClick: (QuickMessage) -> Unit,
    private val onDeleteClick: (QuickMessage) -> Unit,
    private val onToggleClick: (QuickMessage) -> Unit
) : RecyclerView.Adapter<QuickMessagesAdapter.QuickMessageViewHolder>() {

    private val items = mutableListOf<QuickMessage>()

    fun submitList(newItems: List<QuickMessage>) {
        items.clear()
        items.addAll(newItems)
        notifyDataSetChanged()
    }

    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): QuickMessageViewHolder {
        val view = LayoutInflater.from(parent.context).inflate(
            R.layout.item_quick_message,
            parent,
            false
        )
        return QuickMessageViewHolder(view)
    }

    override fun onBindViewHolder(holder: QuickMessageViewHolder, position: Int) {
        holder.bind(items[position])
    }

    override fun getItemCount(): Int = items.size

    inner class QuickMessageViewHolder(itemView: android.view.View) : ViewHolder(itemView) {
        private val labelText = itemView.findViewById<TextView>(R.id.quickMessageLabel)
        private val messagePreview = itemView.findViewById<TextView>(R.id.quickMessagePreview)
        private val enableSwitch = itemView.findViewById<SwitchCompat>(R.id.quickMessageEnableSwitch)
        private val editButton = itemView.findViewById<Button>(R.id.quickMessageEditButton)
        private val deleteButton = itemView.findViewById<Button>(R.id.quickMessageDeleteButton)

        fun bind(qm: QuickMessage) {
            labelText.text = qm.label
            // Show preview of message (truncated if too long)
            val preview = if (qm.message.length > 50) {
                qm.message.substring(0, 50) + "..."
            } else {
                qm.message
            }
            messagePreview.text = preview

            enableSwitch.isChecked = qm.enabled
            enableSwitch.setOnCheckedChangeListener { _, _ ->
                onToggleClick(qm)
            }

            editButton.setOnClickListener {
                onEditClick(qm)
            }

            deleteButton.setOnClickListener {
                onDeleteClick(qm)
            }
        }
    }
}

// Settings states
sealed class SettingsState {
    data class Loaded(
        val haUrl: String,
        val authMethod: String,
        val profileCount: Int,
        val isReadOnly: Boolean,
        val geminiApiKey: String,
        val conversationService: String,
        val canChooseService: Boolean,
        val wakeWordEnabled: Boolean,
        val wakeWordDetails: String,
        val wakeWordThreshold: Float,
        val hasSharedKey: Boolean,
        val isUsingSharedKey: Boolean,
        val sharedConfigAvailable: Boolean
    ) : SettingsState()
    object TestingConnection : SettingsState()
    data class ConnectionSuccess(val message: String) : SettingsState()
    data class ConnectionFailed(val error: String) : SettingsState()
}
