package uk.co.mrsheep.halive.ui

import android.Manifest
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.graphics.BitmapFactory
import android.os.Build
import android.os.Bundle
import android.text.Editable
import android.text.TextWatcher
import android.util.Log
import android.view.LayoutInflater
import android.view.MotionEvent
import android.view.ViewGroup
import androidx.camera.view.PreviewView
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.google.android.material.card.MaterialCardView
import android.view.Menu
import android.view.MenuItem
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import com.google.android.material.chip.Chip
import com.google.android.material.chip.ChipGroup
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.Toolbar
import androidx.constraintlayout.widget.ConstraintLayout
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.google.android.material.bottomnavigation.BottomNavigationView
import com.google.android.material.button.MaterialButton
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.withContext
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.core.CrashLogger
import uk.co.mrsheep.halive.core.DebugConfig
import uk.co.mrsheep.halive.core.DummyToolsConfig
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.HAConfig
import uk.co.mrsheep.halive.core.LaneConfig
import uk.co.mrsheep.halive.core.HomeAssistantAuth
import uk.co.mrsheep.halive.core.ThemeConfig
import uk.co.mrsheep.halive.core.ThemeMode
import uk.co.mrsheep.halive.core.control.OrbState
import uk.co.mrsheep.halive.core.control.PaxSheet
import uk.co.mrsheep.halive.core.control.PaxTab
import uk.co.mrsheep.halive.core.control.UiCommand
import uk.co.mrsheep.halive.BuildConfig
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.core.TranscriptDisplayItem
import uk.co.mrsheep.halive.core.TranscriptItem
import uk.co.mrsheep.halive.core.TranscriptionSpeaker
import uk.co.mrsheep.halive.core.CameraConfig
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.services.HomeAssistantApiClient
import uk.co.mrsheep.halive.services.camera.CameraFacing
import uk.co.mrsheep.halive.services.camera.DeviceCameraSource
import uk.co.mrsheep.halive.services.camera.HACameraSource
import uk.co.mrsheep.halive.services.camera.VideoSource
import uk.co.mrsheep.halive.services.camera.VideoSourceType
import uk.co.mrsheep.halive.services.transcript.PhoneTranscriptStore
import uk.co.mrsheep.halive.ui.camera.CameraPipFormatter
import uk.co.mrsheep.halive.ui.components.PaxOrbView
import uk.co.mrsheep.halive.ui.components.TalkDockStateReducer
import uk.co.mrsheep.halive.ui.fleet.FleetTabRenderer
import uk.co.mrsheep.halive.ui.fleet.FleetUiFormatter
import uk.co.mrsheep.halive.ui.fleet.JobDetailBottomSheet
import uk.co.mrsheep.halive.ui.history.HistoryFilter
import uk.co.mrsheep.halive.ui.history.TranscriptHistoryGrouping
import uk.co.mrsheep.halive.ui.history.TranscriptTurnMapper
import uk.co.mrsheep.halive.ui.pairing.PairingUiFormatter
import uk.co.mrsheep.halive.ui.pairing.QrScannerActivity
import uk.co.mrsheep.halive.ui.profiles.ProfileEditorBottomSheet
import uk.co.mrsheep.halive.ui.profiles.ProfilesTabRenderer
import uk.co.mrsheep.halive.ui.settings.SettingsTabRenderer
import uk.co.mrsheep.halive.ui.skills.SkillsInspectorBottomSheet

class MainActivity : AppCompatActivity() {

    companion object {
        const val AUTO_START_CONVERSATION = "auto_start_conversation"
        const val PROFILE_ID = "profile_id"
    }

    private val viewModel: MainViewModel by viewModels()

    private lateinit var toolbar: Toolbar
    private lateinit var statusText: TextView
    private lateinit var mainButton: Button
    private lateinit var retryButton: Button
    private lateinit var audioVisualizer: AudioVisualizerView
    private lateinit var preVideoButton: MaterialButton

    private lateinit var transcriptionRecyclerView: RecyclerView
    private lateinit var transcriptionAdapter: TranscriptionAdapter

    private lateinit var quickMessageScrollView: View
    private lateinit var quickMessageChipGroup: ChipGroup
    private lateinit var clearButton: Button

    // Camera views
    private lateinit var cameraPreviewCard: MaterialCardView
    private lateinit var cameraPreview: PreviewView
    private lateinit var pipMetaLabel: TextView
    private lateinit var cameraToggleButton: MaterialButton
    private lateinit var cameraFlipButton: MaterialButton

    // Current video source (created on demand).
    // Volatile for visibility - updated on main thread, read from IO dispatcher in callbacks.
    @Volatile
    private var currentVideoSource: VideoSource? = null
    private var currentSourceType: VideoSourceType = VideoSourceType.None

    // ImageView for HA camera preview (shows last frame)
    private var haCameraPreviewImage: ImageView? = null

    // Pax v3 UI shell views
    private lateinit var mainConstraintLayout: ConstraintLayout
    private lateinit var paxOrbView: PaxOrbView
    private lateinit var talkDockKicker: TextView
    private lateinit var talkDockTimer: TextView
    private lateinit var profilePillButton: MaterialButton
    private lateinit var wakeToggleButton: MaterialButton
    private lateinit var debugLogsButton: MaterialButton
    private lateinit var themeToggleButton: MaterialButton
    private lateinit var bridgeModeLabel: TextView
    private lateinit var voiceBadge: TextView
    private lateinit var dummyToolsBadge: TextView
    private lateinit var wakeStatusBadge: TextView
    private lateinit var bargeInButton: MaterialButton
    private lateinit var archiveTranscriptButton: MaterialButton
    private lateinit var homeJobsStripCard: MaterialCardView
    private lateinit var homeJobsStripTitle: TextView
    private lateinit var homeJobsInspectLink: TextView
    private lateinit var paxBottomNav: BottomNavigationView
    private var latestBridgeJobs: List<uk.co.mrsheep.halive.services.bridge.BridgeJob> = emptyList()
    private val fleetTabRenderer: FleetTabRenderer by lazy {
        FleetTabRenderer(
            context = this,
            scope = lifecycleScope,
            fragmentManager = supportFragmentManager,
            onJobsLoaded = { jobs -> updateHomeJobsStripAndBadge(jobs) },
            onSendToVoice = { msg ->
                paxBottomNav.selectedItemId = R.id.nav_voice
                if (viewModel.isSessionActive()) {
                    viewModel.sendQuickMessage(msg)
                } else {
                    Toast.makeText(this, "Start a call to send message to Pax", Toast.LENGTH_SHORT).show()
                }
            },
            onOpenSettings = {
                val intent = Intent(this, SettingsActivity::class.java)
                intent.putExtra("isChatActive", viewModel.isSessionActive())
                startActivity(intent)
            }
        )
    }
    private lateinit var tabHistoryContainer: LinearLayout
    private lateinit var tabFleetContainer: View
    private lateinit var fleetTabContent: LinearLayout
    private lateinit var tabProfilesContainer: View
    private lateinit var profilesTabContent: LinearLayout
    private lateinit var tabSettingsContainer: View
    private lateinit var settingsTabContent: LinearLayout

    private val phoneTranscriptStore: PhoneTranscriptStore by lazy {
        PhoneTranscriptStore.getInstance(applicationContext)
    }
    private var historySearchQuery: String = ""
    private var historyFilter: HistoryFilter = HistoryFilter.ALL
    private var historyResultsContainer: LinearLayout? = null
    private var historySearchJob: Job? = null
    private var callTimerJob: Job? = null
    private var callStartEpochSec: Long = 0L

    private fun checkConfigurationAndLaunch() {
        // Lane 2 (Pipecat) requires only its server URL; Lane 1 retains exact Gemini + HA checks.
        if (LaneConfig.isActiveLaneReady(this)) {
            return
        }
        val geminiConfigured = GeminiConfig.isConfigured(this)
        val haConfigured = HAConfig.isConfigured(this)
        android.util.Log.d("MainActivity", "Launching onboarding: gemini=$geminiConfigured, ha=$haConfigured")
        val intent = Intent(this, OnboardingActivity::class.java)
        startActivity(intent)
        finish()
    }

    private fun transitionToTopAlignedLayout() {
        viewModel.markHasChatted()
        transcriptionRecyclerView.visibility = View.VISIBLE
    }

    // Activity Result Launcher for required permissions (RECORD_AUDIO and POST_NOTIFICATIONS on API 33+)
    private val requestPermissionsLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { permissions ->
        val audioGranted = permissions[Manifest.permission.RECORD_AUDIO] ?: false
        val notificationGranted = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            permissions[Manifest.permission.POST_NOTIFICATIONS] ?: false
        } else {
            true // Not required on older versions
        }

        if (audioGranted) {
            // Audio is granted, proceed even if notification permission is denied
            // (service can run, just notification might not show in shade)
            viewModel.onChatButtonClicked()
        } else {
            // Audio permission is required
            viewModel.onPermissionDenied()
        }
    }

    // Store pending source type for permission callback
    private var pendingSourceType: VideoSourceType? = null
    // Track if current permission request is from auto-start (to handle denial differently)
    private var isAutoStartPermissionRequest = false

    // Activity Result Launcher for adding a subsequent paired workstation via QR / URI paste
    private val addMachineQrLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK) {
            val app = application as HAGeminiApp
            app.reloadFleetConfig()
            refreshPaxHeaderBadges()
            renderSettingsTab()
            refreshFleetJobsStripFromBridge()

            val data = result.data
            val bridgeName = data?.getStringExtra(QrScannerActivity.RESULT_BRIDGE_NAME).orEmpty()
            val runtimes = data?.getStringArrayListExtra(QrScannerActivity.RESULT_RUNTIMES)
                ?: ArrayList(FleetConfig.DEFAULT_RUNTIMES)
            Toast.makeText(
                this,
                PairingUiFormatter.formatAddedMachineToast(bridgeName, runtimes),
                Toast.LENGTH_SHORT
            ).show()
        }
    }

    // Activity Result Launcher for Meta Glasses camera permission via Meta AI app
    private val glassesCameraPermissionLauncher = registerForActivityResult(
        com.meta.wearable.dat.core.Wearables.RequestPermissionContract()
    ) { result ->
        val status = result.getOrNull()
        val msg = when (status) {
            is com.meta.wearable.dat.core.types.PermissionStatus.Granted ->
                "Meta Glasses camera permission granted"
            is com.meta.wearable.dat.core.types.PermissionStatus.Denied ->
                "Meta Glasses camera permission denied"
            else ->
                "Meta Glasses permission error: ${result.errorOrNull()?.description ?: "unknown"}"
        }
        Toast.makeText(this, msg, Toast.LENGTH_LONG).show()
        if (::tabSettingsContainer.isInitialized && tabSettingsContainer.visibility == View.VISIBLE) {
            renderSettingsTab()
        }
    }

    // Activity Result Launcher for camera permission
    private val requestCameraPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { isGranted ->
        if (isGranted) {
            // Permission granted, start the pending source
            (pendingSourceType as? VideoSourceType.DeviceCamera)?.let { sourceType ->
                startDeviceCameraSource(sourceType.facing)
            }
        } else {
            // Permission denied - check if this was from auto-start or manual selection
            if (isAutoStartPermissionRequest) {
                // Auto-start failed - show message but keep saved preference for next session
                Toast.makeText(this, R.string.video_permission_denied, Toast.LENGTH_SHORT).show()
                // Don't clear the preference - user can try again next session after granting permission
            } else {
                // Manual selection during chat - generic message, don't reset preference
                Toast.makeText(this, "Camera permission is required to use this feature", Toast.LENGTH_SHORT).show()
            }
        }
        pendingSourceType = null
        isAutoStartPermissionRequest = false
    }

    override fun onResume() {
        super.onResume()
        refreshPaxHeaderBadges()
        // Reload wake word settings in case they were changed in SettingsActivity
        viewModel.reloadWakeWordSettings()

        // Only start wake word if we're in ready state AND have permission
        if (viewModel.uiState.value == UiState.ReadyToTalk) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
                == PackageManager.PERMISSION_GRANTED
            ) {
                viewModel.onActivityResume()
            }
        }
    }

    override fun onPause() {
        super.onPause()
        // Always stop listening when app is paused (foreground-only behavior)
        viewModel.onActivityPause()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        ThemeConfig.applyTheme(ThemeConfig.getThemeMode(this))
        super.onCreate(savedInstanceState)

        // Check configuration first
        checkConfigurationAndLaunch()

        setContentView(R.layout.activity_main)

        mainConstraintLayout = findViewById(R.id.mainConstraintLayout)

        toolbar = findViewById(R.id.toolbar)
        setSupportActionBar(toolbar)

        statusText = findViewById(R.id.statusText)
        mainButton = findViewById(R.id.mainButton)
        retryButton = findViewById(R.id.retryButton)
        clearButton = findViewById(R.id.clearButton)
        audioVisualizer = findViewById(R.id.audioVisualizer)
        preVideoButton = findViewById(R.id.preVideoButton)

        paxOrbView = findViewById(R.id.paxOrbView)
        talkDockKicker = findViewById(R.id.talkDockKicker)
        talkDockTimer = findViewById(R.id.talkDockTimer)
        profilePillButton = findViewById(R.id.profilePillButton)
        wakeToggleButton = findViewById(R.id.wakeToggleButton)
        debugLogsButton = findViewById(R.id.debugLogsButton)
        themeToggleButton = findViewById(R.id.themeToggleButton)
        bridgeModeLabel = findViewById(R.id.bridgeModeLabel)
        voiceBadge = findViewById(R.id.voiceBadge)
        dummyToolsBadge = findViewById(R.id.dummyToolsBadge)
        wakeStatusBadge = findViewById(R.id.wakeStatusBadge)
        bargeInButton = findViewById(R.id.bargeInButton)
        archiveTranscriptButton = findViewById(R.id.archiveTranscriptButton)
        homeJobsStripCard = findViewById(R.id.homeJobsStripCard)
        homeJobsStripTitle = findViewById(R.id.homeJobsStripTitle)
        homeJobsInspectLink = findViewById(R.id.homeJobsInspectLink)
        paxBottomNav = findViewById(R.id.paxBottomNav)
        homeJobsStripCard.setOnClickListener {
            val topJob = latestBridgeJobs.firstOrNull()
            if (topJob != null) {
                JobDetailBottomSheet.newInstance(topJob.jobId).show(supportFragmentManager, "JobDetailBottomSheet")
            } else {
                paxBottomNav.selectedItemId = R.id.nav_fleet
            }
        }
        homeJobsInspectLink.setOnClickListener {
            paxBottomNav.selectedItemId = R.id.nav_fleet
        }
        tabHistoryContainer = findViewById(R.id.tabHistoryContainer)
        tabFleetContainer = findViewById(R.id.tabFleetContainer)
        fleetTabContent = findViewById(R.id.fleetTabContent)
        tabProfilesContainer = findViewById(R.id.tabProfilesContainer)
        profilesTabContent = findViewById(R.id.profilesTabContent)
        tabSettingsContainer = findViewById(R.id.tabSettingsContainer)
        settingsTabContent = findViewById(R.id.settingsTabContent)

        setupPaxNavigationAndChrome()

        transcriptionRecyclerView = findViewById(R.id.transcriptionRecyclerView)

        // Initialize RecyclerView
        transcriptionAdapter = TranscriptionAdapter()
        transcriptionRecyclerView.apply {
            layoutManager = LinearLayoutManager(this@MainActivity)
            adapter = transcriptionAdapter
        }

        quickMessageScrollView = findViewById(R.id.quickMessageScrollView)
        quickMessageChipGroup = findViewById(R.id.quickMessageChipGroup)

        // Camera views
        cameraPreviewCard = findViewById(R.id.cameraPreviewCard)
        cameraPreview = findViewById(R.id.cameraPreview)
        pipMetaLabel = findViewById(R.id.pipMetaLabel)
        cameraToggleButton = findViewById(R.id.cameraToggleButton)
        cameraFlipButton = findViewById(R.id.cameraFlipButton)
        setupDraggableCameraPip()

        retryButton.setOnClickListener {
            viewModel.retryInitialization()
        }

        clearButton.setOnClickListener {
            clearTranscriptionAndReset()
        }

        // Observe flows and update UI - only when activity is in STARTED state
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                launch {
                    while (isActive) {
                        refreshFleetJobsStripFromBridge()
                        delay(8000L)
                    }
                }
                // Observe video start enabled state
                launch {
                    viewModel.videoStartEnabled.collect { enabled ->
                        updatePreVideoButtonAppearance(enabled)
                    }
                }

                // Observe selected video source for button text
                launch {
                    viewModel.selectedVideoSource.collect { source ->
                        updatePreVideoButtonText(source)
                    }
                }

                // Observe the UI state from the ViewModel
                launch {
                    viewModel.uiState.collect { state ->
                        updateUiForState(state)
                    }
                }

                // Observe transcription logs
                launch {
                    viewModel.transcriptionLogs.collect { logs ->
                        updateTranscriptionLogs(logs)
                    }
                }

                // Observe audio level from ViewModel
                launch {
                    viewModel.audioLevel.collect { level ->
                        audioVisualizer.setAudioLevel(level)
                        paxOrbView.setAudioLevel(level)
                    }
                }

                // Observe voice-driven UI commands from Pax tools
                launch {
                    (application as HAGeminiApp).uiCommandBus.commands.collect { cmd ->
                        handleUiCommand(cmd)
                    }
                }

                // Observe auto-start intent
                launch {
                    viewModel.shouldAttemptAutoStart.collect { shouldAutoStart ->
                        if (shouldAutoStart) {
                            handleAutoStart()
                            viewModel.consumeAutoStartIntent()
                        }
                    }
                }

                // Observe camera enabled state
                launch {
                    viewModel.isCameraEnabled.collect { enabled ->
                        updateCameraUI(enabled)
                    }
                }

                // Observe camera facing state
                launch {
                    viewModel.cameraFacing.collect { facing ->
                        // Update button appearance based on facing direction
                        cameraFlipButton.contentDescription = if (facing == CameraFacing.FRONT) {
                            "Switch to rear camera"
                        } else {
                            "Switch to front camera"
                        }
                    }
                }

                // Observe model camera state
                launch {
                    viewModel.modelWatchingCamera.collect { entityId ->
                        handleModelCameraStateChange(entityId)
                    }
                }

                // Auto-start video when chat becomes active (if pre-selected)
                launch {
                    // Initialize based on current state to avoid re-triggering on activity recreation or reconnect
                    var wasActive = viewModel.uiState.value == UiState.ChatActive ||
                        viewModel.uiState.value is UiState.Reconnecting ||
                        viewModel.uiState.value is UiState.ExecutingAction
                    viewModel.uiState.collect { state ->
                        val isNowActive = state == UiState.ChatActive ||
                            state is UiState.Reconnecting ||
                            state is UiState.ExecutingAction
                        if (state == UiState.ChatActive && !wasActive && viewModel.videoStartEnabled.value) {
                            // Just transitioned to ChatActive with video enabled
                            autoStartPreSelectedVideo()
                        }
                        if (isNowActive != wasActive && tabSettingsContainer.visibility == View.VISIBLE) {
                            renderSettingsTab()
                        }
                        wasActive = isNowActive
                    }
                }
            }
        }

        // Camera toggle button click handler - shows popup menu
        cameraToggleButton.setOnClickListener { view ->
            showCameraSourceMenu(view)
        }

        // Camera flip button click handler
        cameraFlipButton.setOnClickListener {
            switchCamera()
        }

        // Handle user clicking the pre-video button - opens camera selector
        preVideoButton.setOnClickListener {
            showPreChatCameraSourceMenu()
        }

        // Handle widget auto-start intent
        handleWidgetAutoStartIntent(intent)
        handleMetaWearablesCallbackIntent(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        // Update the activity's intent to point to the new one
        setIntent(intent)
        // Handle widget auto-start intent
        handleWidgetAutoStartIntent(intent)
        handleMetaWearablesCallbackIntent(intent)
    }

    private fun handleMetaWearablesCallbackIntent(intent: Intent?) {
        if (intent?.action != Intent.ACTION_VIEW || intent.data?.scheme != "pax") return
        runCatching {
            uk.co.mrsheep.halive.services.glasses.MetaWearablesSdkCameraBridge.ensureInitialized(this)
            com.meta.wearable.dat.core.Wearables.handleIntent(intent) { request ->
                Log.d("MainActivity", "Handled Meta Wearables registration callback: $request")
            }
            if (::tabSettingsContainer.isInitialized && tabSettingsContainer.visibility == View.VISIBLE) {
                renderSettingsTab()
            }
        }.onFailure { e ->
            Log.w("MainActivity", "Meta Wearables callback handling failed: ${e.message}")
        }
    }

    override fun onCreateOptionsMenu(menu: Menu): Boolean {
        menuInflater.inflate(R.menu.main_menu, menu)
        // Set checked state for dummy tools menu item
        menu.findItem(R.id.action_dummy_tools)?.isChecked = DummyToolsConfig.isEnabled(this)
        // Set wake word menu item state
        menu.findItem(R.id.action_wake_word)?.let { item ->
            item.isChecked = viewModel.wakeWordEnabled.value
            item.isVisible = BuildConfig.HAS_WAKE_WORD
        }
        return true
    }

    override fun onOptionsItemSelected(item: MenuItem): Boolean {
        return when (item.itemId) {
            R.id.action_manage_profiles -> {
                val intent = Intent(this, ProfileManagementActivity::class.java)
                startActivity(intent)
                true
            }
            R.id.action_settings -> {
                val intent = Intent(this, SettingsActivity::class.java)
                // Pass chat active state
                intent.putExtra("isChatActive", viewModel.isSessionActive())
                startActivity(intent)
                true
            }
            R.id.action_debug_logs -> {
                DebugLogsBottomSheet.newInstance().show(supportFragmentManager, "DebugLogsBottomSheet")
                true
            }
            R.id.action_dummy_tools -> {
                val currentState = DummyToolsConfig.isEnabled(this)
                val newState = !currentState
                DummyToolsConfig.setEnabled(this, newState)
                item.isChecked = newState

                val message = if (newState) {
                    "Dummy tools enabled - restart chat to apply"
                } else {
                    "Dummy tools disabled - restart chat to apply"
                }
                Toast.makeText(this, message, Toast.LENGTH_SHORT).show()
                true
            }
            R.id.action_wake_word -> {
                val newState = !item.isChecked
                viewModel.toggleWakeWord(newState)
                item.isChecked = newState
                true
            }
            else -> super.onOptionsItemSelected(item)
        }
    }

    private fun updateUiForState(state: UiState) {
        val dock = TalkDockStateReducer.reduce(
            uiState = state,
            interruptable = true,
            isCameraEnabled = viewModel.isCameraEnabled.value
        )
        paxOrbView.setState(dock.orbState)
        talkDockKicker.text = dock.statusKicker
        mainButton.text = dock.primaryButtonLabel
        mainButton.isEnabled = dock.primaryButtonEnabled
        mainButton.visibility = View.VISIBLE
        retryButton.visibility = if (dock.showRetryButton) View.VISIBLE else View.GONE
        bargeInButton.visibility = if (dock.showBargeIn) View.VISIBLE else View.GONE

        if (dock.isCallActive) {
            startCallTimerIfNeeded()
        } else {
            stopCallTimer()
        }

        (application as HAGeminiApp).uiCommandBus.updateState {
            it.copy(
                orbState = when (dock.orbState) {
                    PaxOrbView.VisualState.DORMANT -> OrbState.DORMANT
                    PaxOrbView.VisualState.ACTIVE -> OrbState.ACTIVE
                    PaxOrbView.VisualState.EXECUTING -> OrbState.EXECUTING
                },
                isSessionActive = dock.isCallActive
            )
        }

        when (state) {
            UiState.Loading -> {
                audioVisualizer.setState(VisualizerState.DORMANT)
                statusText.text = "Loading..."
                preVideoButton.visibility = View.GONE
                quickMessageScrollView.visibility = View.GONE
                clearButton.visibility = View.GONE
                cameraToggleButton.visibility = View.GONE
                hideCameraPreview()
            }
            UiState.ProviderConfigNeeded -> {
                audioVisualizer.setState(VisualizerState.DORMANT)
                statusText.text = "Please complete onboarding"
                preVideoButton.visibility = View.GONE
                quickMessageScrollView.visibility = View.GONE
                clearButton.visibility = View.GONE
                cameraToggleButton.visibility = View.GONE
                hideCameraPreview()
            }
            UiState.HAConfigNeeded -> {
                audioVisualizer.setState(VisualizerState.DORMANT)
                statusText.text = "Please complete onboarding"
                preVideoButton.visibility = View.GONE
                quickMessageScrollView.visibility = View.GONE
                clearButton.visibility = View.GONE
                cameraToggleButton.visibility = View.GONE
                hideCameraPreview()
            }
            UiState.Initializing -> {
                audioVisualizer.setState(VisualizerState.DORMANT)
                statusText.text = "Connecting..."
                mainButton.setOnClickListener(chatButtonClickListener)
                preVideoButton.visibility = View.GONE
                quickMessageScrollView.visibility = View.GONE
                clearButton.visibility = View.GONE
                cameraToggleButton.visibility = View.GONE
                hideCameraPreview()
            }
            UiState.ReadyToTalk -> {
                audioVisualizer.setState(VisualizerState.DORMANT)
                preVideoButton.visibility = View.VISIBLE
                preVideoButton.isEnabled = true
                statusText.text = "Ready to talk"
                mainButton.setOnTouchListener(null)
                mainButton.setOnClickListener(chatButtonClickListener)
                quickMessageScrollView.visibility = View.GONE
                clearButton.visibility = if (viewModel.transcriptionLogs.value.isNotEmpty()) View.VISIBLE else View.GONE
                cameraToggleButton.visibility = View.GONE
                hideCameraPreview()
            }
            UiState.ChatActive -> {
                audioVisualizer.setState(VisualizerState.ACTIVE)
                statusText.text = "Listening..."
                mainButton.setOnClickListener(chatButtonClickListener)
                preVideoButton.visibility = View.GONE
                clearButton.visibility = View.GONE
                cameraToggleButton.visibility = View.VISIBLE
                cameraToggleButton.isEnabled = true

                if (!viewModel.hasEverChatted.value) {
                    transitionToTopAlignedLayout()
                }
                populateQuickMessageChips()
                setupModelCameraCallback()
            }
            is UiState.Reconnecting -> {
                audioVisualizer.setState(VisualizerState.EXECUTING)
                statusText.text = "Reconnecting (${state.attempt}/${state.maxAttempts})..."
                mainButton.setOnClickListener(chatButtonClickListener)
                preVideoButton.visibility = View.GONE
                quickMessageScrollView.visibility = View.GONE
                clearButton.visibility = View.GONE
                cameraToggleButton.visibility = View.GONE
            }
            is UiState.ExecutingAction -> {
                audioVisualizer.setState(VisualizerState.EXECUTING)
                statusText.text = "Executing ${state.tool}..."
                mainButton.setOnClickListener(chatButtonClickListener)
                preVideoButton.visibility = View.GONE
                quickMessageScrollView.visibility = View.GONE
                clearButton.visibility = View.GONE
                cameraToggleButton.visibility = View.VISIBLE
                cameraToggleButton.isEnabled = true
            }
            is UiState.Error -> {
                audioVisualizer.setState(VisualizerState.DORMANT)
                statusText.text = state.message
                mainButton.setOnClickListener(chatButtonClickListener)
                preVideoButton.visibility = View.VISIBLE
                preVideoButton.isEnabled = true
                quickMessageScrollView.visibility = View.GONE
                clearButton.visibility = View.GONE
                cameraToggleButton.visibility = View.GONE
                hideCameraPreview()
            }
        }
    }

    // Chat button click listener for toggle functionality
    private val chatButtonClickListener = View.OnClickListener {
        // Check required permissions before starting
        val audioGranted = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED

        val notificationGranted = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
        } else {
            true // Not required on older versions
        }

        if (audioGranted && notificationGranted) {
            viewModel.onChatButtonClicked()
        } else {
            // Request missing permissions
            val permissionsToRequest = mutableListOf<String>()
            if (!audioGranted) {
                permissionsToRequest.add(Manifest.permission.RECORD_AUDIO)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && !notificationGranted) {
                permissionsToRequest.add(Manifest.permission.POST_NOTIFICATIONS)
            }
            requestPermissionsLauncher.launch(permissionsToRequest.toTypedArray())
        }
    }

    private fun handleAutoStart() {
        // Ensure we're in the ready state
        if (viewModel.uiState.value != UiState.ReadyToTalk) {
            return
        }

        // Check required permissions
        val audioGranted = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED

        val notificationGranted = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
        } else {
            true // Not required on older versions
        }

        if (audioGranted && notificationGranted) {
            // Small delay to ensure UI is fully settled
            lifecycleScope.launch {
                kotlinx.coroutines.delay(300)
                viewModel.onChatButtonClicked()
            }
        } else {
            // Don't request permission automatically - just inform user
            val missingPermissions = mutableListOf<String>()
            if (!audioGranted) missingPermissions.add("microphone")
            if (!notificationGranted) missingPermissions.add("notifications")

            Toast.makeText(
                this,
                "Auto-start requires ${missingPermissions.joinToString(" and ")} permission(s). Please grant and restart.",
                Toast.LENGTH_LONG
            ).show()
        }
    }

    private fun handleWidgetAutoStartIntent(intent: Intent) {
        // Check if this intent has the auto-start conversation extra
        if (!intent.getBooleanExtra(AUTO_START_CONVERSATION, false)) {
            return
        }

        // If session is already active, don't interrupt it - just bring to foreground
        if (viewModel.isSessionActive()) {
            return
        }

        // Ensure we're in the ready state
        if (viewModel.uiState.value != UiState.ReadyToTalk) {
            return
        }

        // Handle profile switching if PROFILE_ID is provided
        val profileId = intent.getStringExtra(PROFILE_ID)
        if (!profileId.isNullOrEmpty()) {
            viewModel.switchProfile(profileId)
        }

        // Check microphone permission
        if (ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.RECORD_AUDIO
            ) == PackageManager.PERMISSION_GRANTED
        ) {
            // Small delay to ensure UI is fully settled
            lifecycleScope.launch {
                kotlinx.coroutines.delay(300)
                viewModel.onChatButtonClicked()
            }
        } else {
            // Don't request permission automatically - just inform user
            Toast.makeText(
                this,
                "Auto-start requires microphone permission. Please grant permission and restart the app.",
                Toast.LENGTH_LONG
            ).show()
        }
    }

    private fun updateTranscriptionLogs(logs: List<TranscriptItem>) {
        val items = mutableListOf<TranscriptDisplayItem>()

        if (logs.isEmpty()) {
            transcriptionAdapter.updateItems(emptyList())
            return
        }

        var currentSpeaker: TranscriptionSpeaker? = null
        var currentText = StringBuilder()

        fun flushCurrentSpeech() {
            if (currentSpeaker != null && currentText.isNotEmpty()) {
                items.add(TranscriptDisplayItem.SpeechTurn(currentSpeaker!!, currentText.toString()))
                currentText = StringBuilder()
                currentSpeaker = null
            }
        }

        logs.forEach { item ->
            when (item) {
                is TranscriptItem.Speech -> {
                    if (item.speaker != currentSpeaker) {
                        flushCurrentSpeech()
                        currentSpeaker = item.speaker
                        currentText = StringBuilder(item.chunk)
                    } else {
                        currentText.append(item.chunk)
                    }
                }
                is TranscriptItem.ToolCall -> {
                    flushCurrentSpeech()  // Tool calls break speech grouping
                    items.add(TranscriptDisplayItem.ToolCallItem(
                        toolName = item.toolName,
                        targetName = item.targetName,
                        parameters = item.parameters,
                        success = item.success,
                        result = item.result,
                        links = item.links
                    ))
                }
                is TranscriptItem.VisionFrame -> {
                    flushCurrentSpeech()
                    items.add(TranscriptDisplayItem.VisionFrameItem(
                        sourceLabel = item.sourceLabel,
                        resolutionLabel = item.resolutionLabel,
                        fpsLabel = item.fpsLabel,
                        caption = item.caption,
                        timestamp = item.timestamp
                    ))
                }
            }
        }

        flushCurrentSpeech()  // Don't forget final speech turn

        // Update adapter
        transcriptionAdapter.updateItems(items)

        // Auto-scroll to bottom to show most recent message
        if (items.isNotEmpty()) {
            transcriptionRecyclerView.post {
                transcriptionRecyclerView.smoothScrollToPosition(items.size - 1)
            }
        }
    }

    private fun populateQuickMessageChips() {
        // Clear any existing chips
        quickMessageChipGroup.removeAllViews()

        // Get enabled quick messages from viewModel
        val quickMessages = viewModel.getEnabledQuickMessages()

        // Hide the entire scroll view if there are no quick messages
        if (quickMessages.isEmpty()) {
            quickMessageScrollView.visibility = View.GONE
            return
        }

        // Show scroll view and populate chips
        quickMessageScrollView.visibility = View.VISIBLE

        // Create chip for each quick message
        for (quickMessage in quickMessages) {
            val chip = Chip(this).apply {
                text = quickMessage.label
                isClickable = true
                setOnClickListener {
                    viewModel.sendQuickMessage(quickMessage.message)
                }
            }
            quickMessageChipGroup.addView(chip)
        }
    }

    private fun clearTranscriptionAndReset() {
        viewModel.clearTranscriptionLogs()
        viewModel.resetChatState()
        quickMessageScrollView.visibility = View.GONE
        clearButton.visibility = View.GONE
        statusText.text = "Ready to talk"
    }

    private fun startCallTimerIfNeeded() {
        if (callTimerJob?.isActive == true) return
        callStartEpochSec = System.currentTimeMillis() / 1000L
        callTimerJob = lifecycleScope.launch {
            while (isActive) {
                val elapsed = (System.currentTimeMillis() / 1000L - callStartEpochSec).coerceAtLeast(0L)
                talkDockTimer.text = TalkDockStateReducer.formatDuration(elapsed)
                delay(1000L)
            }
        }
    }

    private fun stopCallTimer() {
        callTimerJob?.cancel()
        callTimerJob = null
        talkDockTimer.text = "00:00"
    }

    private fun setupPaxNavigationAndChrome() {
        refreshPaxHeaderBadges()

        profilePillButton.setOnClickListener { showQuickProfilePicker() }

        wakeToggleButton.visibility = if (BuildConfig.HAS_WAKE_WORD) View.VISIBLE else View.GONE
        wakeToggleButton.setOnClickListener {
            val next = !viewModel.wakeWordEnabled.value
            viewModel.toggleWakeWord(next)
            refreshPaxHeaderBadges()
        }

        debugLogsButton.setOnClickListener {
            DebugLogsBottomSheet.newInstance().show(supportFragmentManager, "DebugLogsBottomSheet")
        }

        themeToggleButton.setOnClickListener {
            ThemeConfig.toggleDarkLight(this)
        }

        archiveTranscriptButton.setOnClickListener {
            clearTranscriptionAndReset()
            Toast.makeText(this, "Transcript archived to phone history", Toast.LENGTH_SHORT).show()
        }

        bargeInButton.setOnClickListener {
            viewModel.sendQuickMessage("Hold on.")
        }

        paxBottomNav.setOnItemSelectedListener { item ->
            when (item.itemId) {
                R.id.nav_voice -> selectPaxTab(PaxTab.VOICE)
                R.id.nav_history -> selectPaxTab(PaxTab.HISTORY)
                R.id.nav_fleet -> selectPaxTab(PaxTab.FLEET)
                R.id.nav_profiles -> selectPaxTab(PaxTab.PROFILES)
                R.id.nav_settings -> selectPaxTab(PaxTab.SETTINGS)
                else -> false
            }
        }
        selectPaxTab(PaxTab.VOICE)
    }

    private fun refreshPaxHeaderBadges() {
        val app = application as HAGeminiApp
        val enabledBridges = FleetConfig.getEnabledBridges(this)
        val snap = app.uiCommandBus.state.value
        bridgeModeLabel.text = if (LaneConfig.isLane2Active(this)) {
            val l2 = LaneConfig.getLane2Settings(this)
            val host = runCatching { java.net.URI(l2.normalizedServerUrl).host }.getOrNull()
                ?.takeIf { it.isNotBlank() }
                ?: l2.normalizedServerUrl
            val stateLabel = if (viewModel.isSessionActive()) "Live" else "Ready"
            "Lane 2 · Pipecat ($stateLabel) · $host"
        } else {
            PairingUiFormatter.formatHeaderBridgeSummary(
                enabledBridges = enabledBridges,
                connectedNames = snap.connectedBridgeNames,
                isSessionActive = viewModel.isSessionActive()
            )
        }
        dummyToolsBadge.visibility = if (DummyToolsConfig.isEnabled(this)) View.VISIBLE else View.GONE
        wakeStatusBadge.visibility = if (BuildConfig.HAS_WAKE_WORD && viewModel.wakeWordEnabled.value) View.VISIBLE else View.GONE
        lifecycleScope.launch {
            val activeProfile = app.profileService.getActiveProfile()
            profilePillButton.text = "${activeProfile?.name ?: "Pax"} ▾"
            voiceBadge.text = "Voice: ${activeProfile?.voice ?: "Aoede"}"
        }
    }

    private fun selectPaxTab(tab: PaxTab): Boolean {
        mainConstraintLayout.visibility = if (tab == PaxTab.VOICE) View.VISIBLE else View.GONE
        tabHistoryContainer.visibility = if (tab == PaxTab.HISTORY) View.VISIBLE else View.GONE
        tabFleetContainer.visibility = if (tab == PaxTab.FLEET) View.VISIBLE else View.GONE
        tabProfilesContainer.visibility = if (tab == PaxTab.PROFILES) View.VISIBLE else View.GONE
        tabSettingsContainer.visibility = if (tab == PaxTab.SETTINGS) View.VISIBLE else View.GONE

        (application as HAGeminiApp).uiCommandBus.updateState { it.copy(activeTab = tab) }

        when (tab) {
            PaxTab.HISTORY -> renderHistoryTab()
            PaxTab.FLEET -> renderFleetTab()
            PaxTab.PROFILES -> renderProfilesTab()
            PaxTab.SETTINGS -> renderSettingsTab()
            PaxTab.VOICE -> Unit
        }
        return true
    }

    private fun renderHistoryTab() {
        tabHistoryContainer.removeAllViews()
        val header = TextView(this).apply {
            text = "On-Device Conversation History"
            textSize = 18f
            setPadding(4, 4, 4, 12)
        }
        tabHistoryContainer.addView(header)

        // Search bar row with Clear button
        val searchRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = android.view.Gravity.CENTER_VERTICAL
            setPadding(0, 0, 0, 8)
        }
        val searchInput = EditText(this).apply {
            hint = "Search transcripts..."
            setSingleLine(true)
            setText(historySearchQuery)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val clearSearchBtn = MaterialButton(this, null, com.google.android.material.R.attr.borderlessButtonStyle).apply {
            text = "Clear"
            isAllCaps = false
            visibility = if (historySearchQuery.isNotBlank()) View.VISIBLE else View.GONE
            setOnClickListener {
                searchInput.setText("")
            }
        }
        searchInput.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(s: Editable?) {
                historySearchQuery = s?.toString().orEmpty()
                clearSearchBtn.visibility = if (historySearchQuery.isNotBlank()) View.VISIBLE else View.GONE
                reloadHistoryResults()
            }
        })
        searchRow.addView(searchInput)
        searchRow.addView(clearSearchBtn)
        tabHistoryContainer.addView(searchRow)

        // Filter chips row: All, Starred, Tool Calls, With Vision
        val chipScroll = HorizontalScrollView(this).apply {
            isHorizontalScrollBarEnabled = false
            setPadding(0, 0, 0, 8)
        }
        val chipGroup = ChipGroup(this).apply {
            isSingleSelection = true
            isSelectionRequired = true
        }
        val filters = listOf(
            HistoryFilter.ALL to "All",
            HistoryFilter.STARRED to "Starred",
            HistoryFilter.TOOL_CALLS to "Tool Calls",
            HistoryFilter.WITH_VISION to "With Vision"
        )
        for ((filterEnum, label) in filters) {
            val chip = Chip(this).apply {
                text = label
                isCheckable = true
                isChecked = (historyFilter == filterEnum)
                setOnClickListener {
                    historyFilter = filterEnum
                    reloadHistoryResults()
                }
            }
            chipGroup.addView(chip)
        }
        chipScroll.addView(chipGroup)
        tabHistoryContainer.addView(chipScroll)

        val resultsContainer = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
        }
        historyResultsContainer = resultsContainer
        tabHistoryContainer.addView(resultsContainer)

        reloadHistoryResults()
    }

    private fun reloadHistoryResults() {
        val container = historyResultsContainer ?: return
        val query = historySearchQuery.trim()
        val filter = historyFilter
        historySearchJob?.cancel()
        historySearchJob = lifecycleScope.launch {
            val (sections, matchedSnippets) = withContext(Dispatchers.IO) {
                val allSessions = phoneTranscriptStore.listSessions(50)
                if (query.isEmpty()) {
                    Pair(TranscriptHistoryGrouping.filterAndGroup(allSessions, "", filter), emptyMap<String, String>())
                } else {
                    val hits = phoneTranscriptStore.searchTranscripts(query = query, limit = 20)
                    val hitSessionIds = hits.map { it.turn.sessionId }.toSet()
                    val snippets = hits.groupBy { it.turn.sessionId }
                        .mapValues { (_, list) -> list.first().turn.text.take(120) }
                    val candidateSessions = allSessions.filter { s ->
                        s.sessionId in hitSessionIds ||
                            s.preview.contains(query, ignoreCase = true) ||
                            s.profileName.contains(query, ignoreCase = true)
                    }
                    Pair(TranscriptHistoryGrouping.filterAndGroup(candidateSessions, "", filter), snippets)
                }
            }

            container.removeAllViews()
            if (sections.isEmpty()) {
                val emptyMsg = if (query.isNotEmpty() || filter != HistoryFilter.ALL) {
                    "No matching transcripts for this filter/search."
                } else {
                    "No saved phone transcripts yet. Start a call to save and vectorize conversations locally."
                }
                container.addView(TextView(this@MainActivity).apply {
                    text = emptyMsg
                    setPadding(4, 12, 4, 8)
                })
                return@launch
            }

            val fmt = java.text.SimpleDateFormat("MMM d, HH:mm", java.util.Locale.US)
            for (section in sections) {
                container.addView(TextView(this@MainActivity).apply {
                    text = section.bucket.label
                    textSize = 12f
                    setPadding(4, 12, 4, 6)
                })
                for (session in section.sessions) {
                    val badges = buildList {
                        if (session.starred) add("★")
                        if (session.hasToolCalls) add("TOOLS")
                        if (session.hasVision) add("CAM")
                    }.joinToString(" ")
                    val badgeSuffix = if (badges.isNotEmpty()) " · $badges" else ""
                    val preview = matchedSnippets[session.sessionId]
                        ?: session.preview.ifBlank { "Conversation" }
                    val btn = MaterialButton(this@MainActivity, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
                        isAllCaps = false
                        textAlignment = View.TEXT_ALIGNMENT_VIEW_START
                        text = "${fmt.format(java.util.Date(session.updatedAtMs))} · ${session.turnCount} turns$badgeSuffix\n$preview"
                        setOnClickListener { showTranscriptDialog(session.sessionId) }
                    }
                    container.addView(btn)
                }
            }
        }
    }

    private fun showTranscriptDialog(sessionId: String) {
        lifecycleScope.launch {
            val (resolvedId, turns, summary) = withContext(Dispatchers.IO) {
                val (id, loadedTurns) = phoneTranscriptStore.getSessionTranscript(sessionId, limit = 120)
                val meta = id?.let { phoneTranscriptStore.getSessionSummary(it) }
                Triple(id ?: sessionId, loadedTurns, meta)
            }

            val bottomSheet = BottomSheetDialog(this@MainActivity)
            val sheetView = layoutInflater.inflate(R.layout.bottom_sheet_transcript_reader, null)

            val titleView = sheetView.findViewById<TextView>(R.id.readerTitle)
            val subtitleView = sheetView.findViewById<TextView>(R.id.readerSubtitle)
            val closeBtn = sheetView.findViewById<MaterialButton>(R.id.readerCloseButton)
            val starBtn = sheetView.findViewById<MaterialButton>(R.id.readerStarButton)
            val copyBtn = sheetView.findViewById<MaterialButton>(R.id.readerCopyButton)
            val resumeBtn = sheetView.findViewById<MaterialButton>(R.id.readerResumeButton)
            val followUpBtn = sheetView.findViewById<MaterialButton>(R.id.readerFollowUpButton)
            val emptyText = sheetView.findViewById<TextView>(R.id.readerEmptyText)
            val recyclerView = sheetView.findViewById<RecyclerView>(R.id.readerRecyclerView)

            val fmt = java.text.SimpleDateFormat("MMM d, HH:mm", java.util.Locale.US)
            titleView.text = summary?.profileName?.takeIf { it.isNotBlank() }?.let { "Transcript · $it" }
                ?: "Saved Transcript"
            subtitleView.text = if (summary != null) {
                "${fmt.format(java.util.Date(summary.updatedAtMs))} · ${turns.size} items"
            } else {
                "${turns.size} items"
            }

            var isStarred = summary?.starred == true
            fun refreshStarLabel() {
                starBtn.text = if (isStarred) "★ Starred" else "☆ Star"
            }
            refreshStarLabel()

            closeBtn.setOnClickListener { bottomSheet.dismiss() }

            starBtn.setOnClickListener {
                val next = !isStarred
                lifecycleScope.launch {
                    val ok = withContext(Dispatchers.IO) {
                        phoneTranscriptStore.setStarred(resolvedId, next)
                    }
                    if (ok) {
                        isStarred = next
                        refreshStarLabel()
                        reloadHistoryResults()
                    }
                }
            }

            copyBtn.setOnClickListener {
                val plainText = TranscriptTurnMapper.buildPlainTextTranscript(turns)
                val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                clipboard.setPrimaryClip(ClipData.newPlainText("Pax Transcript", plainText))
                Toast.makeText(this@MainActivity, "Transcript copied to clipboard", Toast.LENGTH_SHORT).show()
            }

            resumeBtn.setOnClickListener {
                bottomSheet.dismiss()
                paxBottomNav.selectedItemId = R.id.nav_voice
                if (!viewModel.isSessionActive()) {
                    mainButton.performClick()
                }
            }

            followUpBtn.setOnClickListener {
                val prompt = TranscriptTurnMapper.buildFollowUpPrompt(summary, turns)
                bottomSheet.dismiss()
                paxBottomNav.selectedItemId = R.id.nav_voice
                if (viewModel.isSessionActive()) {
                    viewModel.sendQuickMessage(prompt)
                    Toast.makeText(this@MainActivity, "Sent transcript follow-up to Pax", Toast.LENGTH_SHORT).show()
                } else {
                    val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                    clipboard.setPrimaryClip(ClipData.newPlainText("Pax Follow-up", prompt))
                    Toast.makeText(this@MainActivity, "Starting session — follow-up context copied", Toast.LENGTH_SHORT).show()
                    mainButton.performClick()
                }
            }

            if (turns.isEmpty()) {
                emptyText.visibility = View.VISIBLE
                recyclerView.visibility = View.GONE
            } else {
                emptyText.visibility = View.GONE
                recyclerView.visibility = View.VISIBLE
                val adapter = TranscriptionAdapter()
                recyclerView.layoutManager = LinearLayoutManager(this@MainActivity)
                recyclerView.adapter = adapter
                adapter.updateItems(TranscriptTurnMapper.toDisplayItems(turns))
            }

            bottomSheet.setContentView(sheetView)
            bottomSheet.show()
        }
    }

    private fun renderFleetTab() {
        fleetTabRenderer.render(fleetTabContent)
    }

    private fun updateHomeJobsStripAndBadge(jobs: List<uk.co.mrsheep.halive.services.bridge.BridgeJob>) {
        latestBridgeJobs = jobs
        val activeCount = FleetUiFormatter.countActiveJobs(jobs)
        val stripText = FleetUiFormatter.formatHomeJobsStrip(jobs)
        if (stripText != null) {
            homeJobsStripTitle.text = stripText
            homeJobsStripCard.visibility = View.VISIBLE
        } else {
            homeJobsStripCard.visibility = View.GONE
        }
        if (activeCount > 0) {
            val badge = paxBottomNav.getOrCreateBadge(R.id.nav_fleet)
            badge.isVisible = true
            badge.number = activeCount
        } else {
            paxBottomNav.removeBadge(R.id.nav_fleet)
        }
        (application as HAGeminiApp).uiCommandBus.updateState {
            it.copy(activeJobsCount = activeCount)
        }
    }

    private fun refreshFleetJobsStripFromBridge() {
        val app = application as HAGeminiApp
        val clients = app.getEnabledBridgeClients().map { it.second }
        if (clients.isEmpty()) return
        lifecycleScope.launch {
            val allJobs = buildList {
                for (client in clients) {
                    client.listJobs().onSuccess { addAll(it) }
                }
            }
            updateHomeJobsStripAndBadge(allJobs)
        }
    }

    private val profilesTabRenderer: ProfilesTabRenderer by lazy {
        ProfilesTabRenderer(
            context = this,
            scope = lifecycleScope,
            fragmentManager = supportFragmentManager,
            onSwitchProfile = { profileId ->
                viewModel.switchProfile(profileId)
                refreshPaxHeaderBadges()
            }
        )
    }

    private val settingsTabRenderer: SettingsTabRenderer by lazy {
        SettingsTabRenderer(
            context = this,
            scope = lifecycleScope,
            fragmentManager = supportFragmentManager,
            isCallActiveProvider = { viewModel.isSessionActive() },
            onEndCall = {
                if (viewModel.isSessionActive()) {
                    mainButton.performClick()
                }
            },
            onRefreshHeader = {
                refreshPaxHeaderBadges()
                if (!viewModel.isSessionActive()) {
                    viewModel.recheckConfiguration()
                }
            },
            onRefreshQuickMessages = { populateQuickMessageChips() },
            onShowCrashLogs = { showCrashLogsQuickDialog() },
            onAddMachine = { focusPaste ->
                addMachineQrLauncher.launch(
                    QrScannerActivity.createIntent(
                        context = this,
                        title = "Add Machine — Scan QR Code",
                        subtitle = "Run 'pax-bridge pair' on your workstation and scan the QR code. Newly paired machines connect automatically.",
                        focusPaste = focusPaste
                    )
                )
            },
            onRequestGlassesCameraPermission = {
                runCatching {
                    glassesCameraPermissionLauncher.launch(com.meta.wearable.dat.core.types.Permission.CAMERA)
                }.onFailure { err ->
                    Toast.makeText(this, "Meta Glasses permission error: ${err.message}", Toast.LENGTH_LONG).show()
                }
            }
        )
    }

    private fun renderProfilesTab() {
        profilesTabRenderer.render(profilesTabContent)
    }

    private fun renderSettingsTab() {
        settingsTabRenderer.render(settingsTabContent)
    }

    private fun showCrashLogsQuickDialog() {
        val logContent = CrashLogger.readLog(this)
        val scroll = android.widget.ScrollView(this).apply {
            addView(TextView(this@MainActivity).apply {
                text = logContent
                textSize = 11f
                typeface = android.graphics.Typeface.MONOSPACE
                setPadding(24, 16, 24, 16)
                setTextIsSelectable(true)
            })
        }
        AlertDialog.Builder(this)
            .setTitle("Crash Logs")
            .setView(scroll)
            .setPositiveButton("Close", null)
            .setNegativeButton("Share") { _, _ ->
                val logFile = CrashLogger.getLogFile(this)
                if (!logFile.exists() || logFile.length() == 0L) {
                    Toast.makeText(this, "No crash logs to share", Toast.LENGTH_SHORT).show()
                } else {
                    val uri = androidx.core.content.FileProvider.getUriForFile(
                        this,
                        "${packageName}.fileprovider",
                        logFile
                    )
                    val intent = Intent(Intent.ACTION_SEND).apply {
                        type = "text/plain"
                        putExtra(Intent.EXTRA_STREAM, uri)
                        putExtra(Intent.EXTRA_SUBJECT, "Pax Crash Logs")
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    }
                    startActivity(Intent.createChooser(intent, "Share crash logs"))
                }
            }
            .setNeutralButton("Clear") { _, _ ->
                CrashLogger.clearLog(this)
                Toast.makeText(this, "Crash logs cleared", Toast.LENGTH_SHORT).show()
            }
            .show()
    }

    private fun showQuickProfilePicker() {
        val app = application as HAGeminiApp
        val profiles = app.profileService.getAllProfiles()
        if (profiles.isEmpty()) return
        val names = profiles.map { "${it.name} (${it.voice})" }.toTypedArray()
        AlertDialog.Builder(this)
            .setTitle("Switch Profile")
            .setItems(names) { _, idx ->
                val chosen = profiles[idx]
                viewModel.switchProfile(chosen.id)
                refreshPaxHeaderBadges()
                Toast.makeText(this, "Active profile: ${chosen.name}", Toast.LENGTH_SHORT).show()
            }
            .setNeutralButton("Manage") { _, _ ->
                startActivity(Intent(this, ProfileManagementActivity::class.java))
            }
            .show()
    }

    private fun handleUiCommand(command: UiCommand) {
        when (command) {
            is UiCommand.NavigateTab -> {
                val navId = when (command.tab) {
                    PaxTab.VOICE -> R.id.nav_voice
                    PaxTab.HISTORY -> R.id.nav_history
                    PaxTab.FLEET -> R.id.nav_fleet
                    PaxTab.PROFILES -> R.id.nav_profiles
                    PaxTab.SETTINGS -> R.id.nav_settings
                }
                paxBottomNav.selectedItemId = navId
            }
            is UiCommand.ToggleTheme -> {
                val mode = command.mode?.let { ThemeMode.fromString(it) }
                if (mode != null) ThemeConfig.setThemeMode(this, mode) else ThemeConfig.toggleDarkLight(this)
            }
            is UiCommand.OpenSheet -> {
                when (command.sheet) {
                    PaxSheet.DEBUG_LOGS -> {
                        DebugLogsBottomSheet.newInstance().show(supportFragmentManager, "DebugLogsBottomSheet")
                    }
                    PaxSheet.MEMORY -> {
                        MemoryBottomSheet.newInstance().show(supportFragmentManager, "MemoryBottomSheet")
                    }
                    PaxSheet.JOB_DETAIL -> {
                        if (!command.targetId.isNullOrBlank()) {
                            JobDetailBottomSheet.newInstance(command.targetId).show(supportFragmentManager, "JobDetailBottomSheet")
                        }
                    }
                    PaxSheet.PROFILE_EDITOR -> {
                        ProfileEditorBottomSheet.newInstance(command.targetId).apply {
                            onSaved = {
                                refreshPaxHeaderBadges()
                                renderProfilesTab()
                            }
                        }.show(supportFragmentManager, "ProfileEditorBottomSheet")
                    }
                    PaxSheet.SKILLS_INSPECTOR -> {
                        SkillsInspectorBottomSheet.newInstance().show(supportFragmentManager, "SkillsInspectorBottomSheet")
                    }
                    PaxSheet.TRANSCRIPT_READER -> {
                        if (!command.targetId.isNullOrBlank()) {
                            showTranscriptDialog(command.targetId)
                        }
                    }
                    PaxSheet.VIDEO_PICKER -> {
                        if (viewModel.isSessionActive()) {
                            showCameraSourceMenu(cameraToggleButton)
                        } else {
                            showPreChatCameraSourceMenu()
                        }
                    }
                    else -> Unit
                }
            }
            is UiCommand.ToggleCamera -> {
                val currentlyEnabled = currentSourceType !is VideoSourceType.None
                val wantEnabled = command.enabled ?: !currentlyEnabled
                if (!wantEnabled) {
                    if (viewModel.isSessionActive()) {
                        selectCameraSource(VideoSourceType.None)
                    } else {
                        viewModel.setPreChatVideoSource(VideoSourceType.None)
                    }
                } else {
                    val last = CameraConfig.getLastVideoSource(this)
                        ?.takeUnless { it is VideoSourceType.None }
                        ?: VideoSourceType.DeviceCamera(CameraConfig.getFacing(this))
                    if (viewModel.isSessionActive()) {
                        selectCameraSource(last)
                    } else {
                        viewModel.setPreChatVideoSource(last)
                    }
                }
            }
            is UiCommand.FlipCamera -> {
                if (currentVideoSource is DeviceCameraSource) {
                    switchCamera()
                } else {
                    val nextFacing = if (CameraConfig.getFacing(this) == CameraFacing.FRONT) {
                        CameraFacing.BACK
                    } else {
                        CameraFacing.FRONT
                    }
                    CameraConfig.saveFacing(this, nextFacing)
                    if (viewModel.isSessionActive()) {
                        selectCameraSource(VideoSourceType.DeviceCamera(nextFacing))
                    } else {
                        viewModel.setPreChatVideoSource(VideoSourceType.DeviceCamera(nextFacing))
                    }
                }
            }
            is UiCommand.SelectVideoSource -> {
                val parsed = CameraPipFormatter.parseVideoSourceCommand(
                    command.source,
                    viewModel.availableHACameras.value
                )
                if (parsed != null) {
                    if (viewModel.isSessionActive()) {
                        selectCameraSource(parsed)
                    } else {
                        viewModel.setPreChatVideoSource(parsed)
                    }
                } else {
                    Toast.makeText(this, "Unknown video source: ${command.source}", Toast.LENGTH_SHORT).show()
                }
            }
            is UiCommand.CloseSheet -> {
                supportFragmentManager.fragments
                    .filterIsInstance<com.google.android.material.bottomsheet.BottomSheetDialogFragment>()
                    .forEach { it.dismissAllowingStateLoss() }
                (application as HAGeminiApp).uiCommandBus.updateState { it.copy(openSheet = PaxSheet.NONE) }
            }
            is UiCommand.TriggerBargeIn -> {
                if (viewModel.isSessionActive()) {
                    viewModel.sendQuickMessage("Hold on.")
                }
            }
            is UiCommand.ArchiveTranscript -> {
                clearTranscriptionAndReset()
                Toast.makeText(this, "Transcript archived to phone history", Toast.LENGTH_SHORT).show()
            }
            is UiCommand.SendQuickMessage -> {
                if (viewModel.isSessionActive()) {
                    viewModel.sendQuickMessage(command.text)
                }
            }
            is UiCommand.RestartSession -> {
                if (viewModel.isSessionActive()) {
                    mainButton.performClick()
                    lifecycleScope.launch {
                        delay(450L)
                        mainButton.performClick()
                    }
                }
            }
            is UiCommand.PreviewVoice -> {
                lifecycleScope.launch {
                    val client = uk.co.mrsheep.halive.services.bridge.FleetBridgeClient.fromContext(this@MainActivity)
                    client.fetchVoicePreviewBytes(command.voiceName).onSuccess { wavBytes ->
                        playWavBytesPreview(wavBytes, command.voiceName)
                    }.onFailure { err ->
                        Toast.makeText(this@MainActivity, "Voice preview failed: ${err.message}", Toast.LENGTH_SHORT).show()
                    }
                }
            }
            is UiCommand.TestProfile -> {
                Toast.makeText(this, "Profile ${command.profileId.take(8)} validated", Toast.LENGTH_SHORT).show()
            }
            is UiCommand.InspectFleetJob -> {
                paxBottomNav.selectedItemId = R.id.nav_fleet
                JobDetailBottomSheet.newInstance(command.jobId).show(supportFragmentManager, "JobDetailBottomSheet")
            }
            is UiCommand.OpenFleetRoom -> {
                paxBottomNav.selectedItemId = R.id.nav_fleet
                renderFleetTab()
            }
            is UiCommand.InterruptFleetRoom -> {
                val roomId = command.roomId
                if (!roomId.isNullOrBlank()) {
                    lifecycleScope.launch {
                        uk.co.mrsheep.halive.services.bridge.FleetBridgeClient.fromContext(this@MainActivity)
                            .interruptRoom(roomId)
                    }
                }
            }
            is UiCommand.InvokeSkill -> {
                Toast.makeText(this, "Skill active: ${command.skillName}", Toast.LENGTH_SHORT).show()
            }
            is UiCommand.OpenHistoryTranscript -> showTranscriptDialog(command.sessionId)
            is UiCommand.StarTranscript -> {
                lifecycleScope.launch {
                    val ok = withContext(Dispatchers.IO) {
                        phoneTranscriptStore.setStarred(command.sessionId, command.starred)
                    }
                    if (ok) {
                        reloadHistoryResults()
                        Toast.makeText(
                            this@MainActivity,
                            if (command.starred) "Transcript starred" else "Transcript unstarred",
                            Toast.LENGTH_SHORT
                        ).show()
                    }
                }
            }
            is UiCommand.ClearTranscript -> clearTranscriptionAndReset()
            is UiCommand.ShowToast -> Toast.makeText(this, command.message, Toast.LENGTH_SHORT).show()
            is UiCommand.SwitchProfile -> {
                viewModel.switchProfile(command.profileId)
                refreshPaxHeaderBadges()
            }
            else -> Unit
        }
    }

    private fun playWavBytesPreview(wavBytes: ByteArray, voiceName: String) {
        lifecycleScope.launch(Dispatchers.IO) {
            runCatching {
                val tmp = java.io.File.createTempFile("voice_preview_", ".wav", cacheDir)
                tmp.writeBytes(wavBytes)
                withContext(Dispatchers.Main) {
                    val mp = android.media.MediaPlayer()
                    mp.setDataSource(tmp.absolutePath)
                    mp.setOnCompletionListener {
                        it.release()
                        tmp.delete()
                    }
                    mp.setOnErrorListener { player, _, _ ->
                        player.release()
                        tmp.delete()
                        true
                    }
                    mp.prepare()
                    mp.start()
                    Toast.makeText(this@MainActivity, "Previewing voice: $voiceName", Toast.LENGTH_SHORT).show()
                }
            }
        }
    }

    fun provideViewModel(): MainViewModel = viewModel

    // ==================== Camera Methods ====================

    private fun refreshPipMetaLabel() {
        if (!::pipMetaLabel.isInitialized) return
        val settings = CameraConfig.getSettings(this)
        pipMetaLabel.text = CameraPipFormatter.formatPipMeta(currentSourceType, settings)
    }

    private fun updateCameraBusState(sourceType: VideoSourceType) {
        val enabled = sourceType !is VideoSourceType.None
        val facing = when (sourceType) {
            is VideoSourceType.DeviceCamera -> sourceType.facing.name
            else -> CameraConfig.getFacing(this).name
        }
        val sourceLabel = when (sourceType) {
            is VideoSourceType.None -> "NONE"
            is VideoSourceType.DeviceCamera -> "DEVICE_${sourceType.facing.name}"
            is VideoSourceType.HACamera -> "HA:${sourceType.entityId}"
        }
        (application as HAGeminiApp).uiCommandBus.updateState {
            it.copy(
                isCameraEnabled = enabled,
                cameraFacing = facing,
                activeVideoSource = sourceLabel
            )
        }
    }

    /**
     * Makes the floating PiP camera card draggable within the Voice tab transcript area
     * and smoothly docks it to the left or right edge on release without blocking talk dock
     * controls or child button clicks.
     */
    @android.annotation.SuppressLint("ClickableViewAccessibility")
    private fun setupDraggableCameraPip() {
        var downRawX = 0f
        var downRawY = 0f
        var startTx = 0f
        var startTy = 0f
        var isDragging = false
        val touchSlop = android.view.ViewConfiguration.get(this).scaledTouchSlop

        cameraPreviewCard.setOnTouchListener { v, event ->
            val parent = mainConstraintLayout
            val transcriptArea = transcriptionRecyclerView
            when (event.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    downRawX = event.rawX
                    downRawY = event.rawY
                    startTx = v.translationX
                    startTy = v.translationY
                    isDragging = false
                    true
                }
                MotionEvent.ACTION_MOVE -> {
                    val dx = event.rawX - downRawX
                    val dy = event.rawY - downRawY
                    if (!isDragging && (kotlin.math.abs(dx) > touchSlop || kotlin.math.abs(dy) > touchSlop)) {
                        isDragging = true
                    }
                    if (isDragging) {
                        val minTx = (parent.paddingStart - v.left).toFloat()
                        val maxTx = (parent.width - parent.paddingEnd - v.right).toFloat()
                        val minTy = (transcriptArea.top - v.top).toFloat()
                        val maxTy = (transcriptArea.bottom - v.bottom).toFloat()
                        val (clampedX, clampedY) = CameraPipFormatter.clampPipTranslation(
                            rawTx = startTx + dx,
                            rawTy = startTy + dy,
                            minTx = minTx,
                            maxTx = maxTx,
                            minTy = minTy,
                            maxTy = maxTy
                        )
                        v.translationX = clampedX
                        v.translationY = clampedY
                    }
                    true
                }
                MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    if (isDragging) {
                        val minTx = (parent.paddingStart - v.left).toFloat()
                        val maxTx = (parent.width - parent.paddingEnd - v.right).toFloat()
                        val snapTx = CameraPipFormatter.snapPipHorizontalEdge(
                            viewLeft = v.left.toFloat(),
                            currentTx = v.translationX,
                            viewWidth = v.width.toFloat(),
                            parentWidth = parent.width.toFloat(),
                            minTx = minTx,
                            maxTx = maxTx
                        )
                        v.animate()
                            .translationX(snapTx)
                            .setDuration(180L)
                            .start()
                    }
                    isDragging = false
                    true
                }
                else -> false
            }
        }
    }

    private fun bindCameraPickerHeader(sheetView: View, bottomSheet: BottomSheetDialog) {
        val summaryView = sheetView.findViewById<TextView>(R.id.cameraSettingsSummary)
        summaryView?.text = CameraPipFormatter.formatPickerSummary(CameraConfig.getSettings(this))

        val settingsLink = sheetView.findViewById<MaterialButton>(R.id.cameraSettingsLink)
        settingsLink?.setOnClickListener {
            bottomSheet.dismiss()
            val intent = Intent(this, SettingsActivity::class.java)
            intent.putExtra("isChatActive", viewModel.isSessionActive())
            startActivity(intent)
        }
    }

    /**
     * Show bottom sheet for camera source selection.
     */
    @Suppress("UNUSED_PARAMETER")
    private fun showCameraSourceMenu(anchor: View) {
        val options = viewModel.getAvailableVideoSources()

        val bottomSheet = BottomSheetDialog(this)
        val sheetView = layoutInflater.inflate(R.layout.bottom_sheet_camera_source, null)
        bindCameraPickerHeader(sheetView, bottomSheet)

        val recyclerView = sheetView.findViewById<RecyclerView>(R.id.sourceList)
        recyclerView.layoutManager = LinearLayoutManager(this)
        recyclerView.adapter = CameraSourceAdapter(options) { selectedType ->
            bottomSheet.dismiss()
            selectCameraSource(selectedType)
        }

        bottomSheet.setContentView(sheetView)
        bottomSheet.show()
    }

    /**
     * Adapter for camera source selection bottom sheet.
     */
    private inner class CameraSourceAdapter(
        private val options: List<uk.co.mrsheep.halive.services.camera.VideoSourceOption>,
        private val onSelect: (VideoSourceType) -> Unit
    ) : RecyclerView.Adapter<CameraSourceAdapter.ViewHolder>() {

        inner class ViewHolder(view: View) : RecyclerView.ViewHolder(view) {
            val icon: ImageView = view.findViewById(R.id.sourceIcon)
            val name: TextView = view.findViewById(R.id.sourceName)
        }

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): ViewHolder {
            val view = LayoutInflater.from(parent.context)
                .inflate(R.layout.item_camera_source, parent, false)
            return ViewHolder(view)
        }

        override fun onBindViewHolder(holder: ViewHolder, position: Int) {
            val option = options[position]
            holder.name.text = option.displayName

            // Set appropriate icon based on source type
            val iconRes = when (option.type) {
                is VideoSourceType.None -> R.drawable.ic_videocam_off
                is VideoSourceType.DeviceCamera -> R.drawable.ic_phone
                is VideoSourceType.HACamera -> R.drawable.ic_videocam
            }
            holder.icon.setImageResource(iconRes)

            holder.itemView.setOnClickListener {
                onSelect(option.type)
            }
        }

        override fun getItemCount() = options.size
    }

    /**
     * Select and activate a camera source.
     */
    private fun selectCameraSource(sourceType: VideoSourceType) {
        // Clear model watching state if user is manually selecting a camera
        viewModel.clearModelWatchingCamera()

        // Stop current source if any
        stopCurrentVideoSource()

        when (sourceType) {
            is VideoSourceType.None -> {
                // Just turn off - already stopped above
                currentSourceType = VideoSourceType.None
                updateCameraUI(false)
                hideCameraPreview()
            }

            is VideoSourceType.DeviceCamera -> {
                // Check camera permission first
                if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA)
                    == PackageManager.PERMISSION_GRANTED) {
                    startDeviceCameraSource(sourceType.facing)
                } else {
                    // Store pending source type and request permission
                    pendingSourceType = sourceType
                    requestCameraPermissionLauncher.launch(Manifest.permission.CAMERA)
                }
            }

            is VideoSourceType.HACamera -> {
                startHACameraSource(sourceType)
            }
        }
    }

    /**
     * Start a device camera source (front or back).
     */
    private fun startDeviceCameraSource(facing: CameraFacing) {
        val source = DeviceCameraSource(
            context = this,
            lifecycleOwner = this,
            previewView = cameraPreview,
            facing = facing
        )

        currentVideoSource = source
        currentSourceType = VideoSourceType.DeviceCamera(facing)

        lifecycleScope.launch {
            try {
                source.start()
                viewModel.startVideoCapture(source)
                viewModel.setCameraFacing(facing)
                CameraConfig.saveFacing(this@MainActivity, facing)

                // Show preview card with live preview
                refreshPipMetaLabel()
                updateCameraBusState(currentSourceType)
                cameraPreviewCard.visibility = View.VISIBLE
                cameraPreview.visibility = View.VISIBLE
                // Hide HA camera static image if it exists
                haCameraPreviewImage?.visibility = View.GONE
                // Show flip button for device cameras
                cameraFlipButton.visibility = View.VISIBLE

                updateCameraUI(true)
                Log.d("MainActivity", "Device camera started: $facing")
            } catch (e: Exception) {
                Log.e("MainActivity", "Failed to start device camera", e)
                Toast.makeText(this@MainActivity, "Failed to start camera: ${e.message}", Toast.LENGTH_SHORT).show()
                stopCurrentVideoSource()
            }
        }
    }

    /**
     * Start a Home Assistant camera snapshot source when HA OAuth credentials are configured.
     */
    private fun startHACameraSource(sourceType: VideoSourceType.HACamera) {
        val app = application as HAGeminiApp
        val haUrl = app.haUrl
        val tokenManager = HomeAssistantAuth(this, app.sharedHttpClient).getTokenManager()
        if (haUrl.isNullOrBlank() || tokenManager == null) {
            Toast.makeText(
                this,
                "Home Assistant camera auth is not configured (using device cameras in Fleet mode)",
                Toast.LENGTH_SHORT
            ).show()
            updateCameraUI(false)
            return
        }

        val settings = CameraConfig.getSettings(this)
        val haClient = HomeAssistantApiClient(haUrl, tokenManager, app.sharedHttpClient)
        val source = HACameraSource(
            entityId = sourceType.entityId,
            friendlyName = sourceType.friendlyName,
            haApiClient = haClient,
            maxDimension = settings.resolution.maxDimension,
            frameIntervalMs = settings.frameRate.intervalMs
        )
        source.onError = { err ->
            Log.w("MainActivity", "HA camera frame error (${sourceType.entityId}): ${err.message}")
        }

        currentVideoSource = source
        currentSourceType = sourceType

        lifecycleScope.launch {
            try {
                source.start()
                viewModel.startVideoCapture(source) { jpegData ->
                    runOnUiThread {
                        updateHACameraPreview(jpegData)
                    }
                }

                setupHACameraPreview()
                refreshPipMetaLabel()
                updateCameraBusState(sourceType)
                cameraPreview.visibility = View.GONE
                cameraFlipButton.visibility = View.GONE
                cameraPreviewCard.visibility = View.VISIBLE

                updateCameraUI(true)
                Log.d("MainActivity", "HA camera started: ${sourceType.entityId}")
            } catch (e: Exception) {
                Log.e("MainActivity", "Failed to start HA camera", e)
                Toast.makeText(this@MainActivity, "Failed to start HA camera: ${e.message}", Toast.LENGTH_SHORT).show()
                stopCurrentVideoSource()
            }
        }
    }

    /**
     * Set up ImageView for HA camera preview.
     */
    private fun setupHACameraPreview() {
        if (haCameraPreviewImage == null) {
            haCameraPreviewImage = ImageView(this).apply {
                layoutParams = cameraPreview.layoutParams
                scaleType = ImageView.ScaleType.CENTER_CROP
            }
            (cameraPreviewCard as android.view.ViewGroup).addView(haCameraPreviewImage)
        }
        haCameraPreviewImage?.visibility = View.VISIBLE
    }

    /**
     * Update HA camera preview with latest frame.
     */
    private fun updateHACameraPreview(jpegData: ByteArray) {
        val bitmap = BitmapFactory.decodeByteArray(jpegData, 0, jpegData.size)
        haCameraPreviewImage?.setImageBitmap(bitmap)
    }

    /**
     * Stop current video source and clean up.
     */
    private fun stopCurrentVideoSource() {
        viewModel.stopVideoCapture()
        currentVideoSource?.stop()
        currentVideoSource = null
        currentSourceType = VideoSourceType.None
        updateCameraBusState(VideoSourceType.None)
    }

    /**
     * Switch between front and back camera.
     */
    private fun switchCamera() {
        val source = currentVideoSource as? DeviceCameraSource ?: return
        val newFacing = if (viewModel.cameraFacing.value == CameraFacing.FRONT) {
            CameraFacing.BACK
        } else {
            CameraFacing.FRONT
        }

        // Stop current, switch facing, restart
        stopCurrentVideoSource()
        startDeviceCameraSource(newFacing)

        Log.d("MainActivity", "Camera switched to $newFacing")
    }

    /**
     * Hide camera preview without stopping capture.
     * Used when transitioning to non-chat states.
     */
    private fun hideCameraPreview() {
        stopCurrentVideoSource()
        cameraPreviewCard.visibility = View.GONE
        haCameraPreviewImage?.visibility = View.GONE
    }

    /**
     * Handle model camera state changes.
     * When model requests a camera, start streaming it.
     * When model stops watching, stop the camera if it was model-controlled.
     */
    private fun handleModelCameraStateChange(entityId: String?) {
        if (entityId != null) {
            // Model wants to watch a camera - find it and start
            val camera = viewModel.availableHACameras.value.find { it.entityId == entityId }
            if (camera != null) {
                // Stop any current source first
                stopCurrentVideoSource()

                // Start the HA camera
                val sourceType = VideoSourceType.HACamera(entityId, camera.friendlyName)
                startHACameraSource(sourceType)

                Log.d("MainActivity", "Model started watching camera: ${camera.friendlyName}")
            }
        } else {
            // Model stopped watching - if current source is model-controlled, stop it
            val currentSource = currentSourceType
            if (currentSource is VideoSourceType.HACamera) {
                stopCurrentVideoSource()
                hideCameraPreview()
                Log.d("MainActivity", "Model stopped watching camera")
            }
        }
    }

    /**
     * Set up callback for model camera requests.
     * This shows a dialog when the model wants to switch camera view.
     */
    private fun setupModelCameraCallback() {
        viewModel.setModelCameraRequestCallback { entityId, friendlyName, onApproved, onDenied ->
            runOnUiThread {
                AlertDialog.Builder(this)
                    .setTitle("Camera Request")
                    .setMessage("The AI assistant is requesting to view '$friendlyName'. Do you want to switch the camera view?")
                    .setPositiveButton("Allow") { _, _ ->
                        onApproved()
                    }
                    .setNegativeButton("Deny") { _, _ ->
                        onDenied()
                    }
                    .setCancelable(false)
                    .show()
            }
        }
    }

    /**
     * Update camera UI based on enabled state.
     */
    private fun updateCameraUI(enabled: Boolean) {
        if (enabled) {
            // Camera is on - filled style
            cameraToggleButton.backgroundTintList = ContextCompat.getColorStateList(this, R.color.teal_primary)
            cameraToggleButton.iconTint = ColorStateList.valueOf(ContextCompat.getColor(this, R.color.white))
            cameraToggleButton.setTextColor(ContextCompat.getColor(this, R.color.white))
            cameraToggleButton.strokeWidth = 0
        } else {
            // Camera is off - outlined style
            cameraToggleButton.backgroundTintList = ContextCompat.getColorStateList(this, android.R.color.transparent)
            cameraToggleButton.iconTint = ColorStateList.valueOf(ContextCompat.getColor(this, R.color.teal_primary))
            cameraToggleButton.setTextColor(ContextCompat.getColor(this, R.color.teal_primary))
            cameraToggleButton.strokeWidth = (1 * resources.displayMetrics.density).toInt()
        }
    }

    /**
     * Show camera source selector for pre-chat video selection.
     * Fetches HA cameras on-demand before showing the selector.
     */
    private fun showPreChatCameraSourceMenu() {
        // Disable button while loading to prevent double-taps
        preVideoButton.isEnabled = false

        lifecycleScope.launch {
            // Fetch HA cameras on-demand
            val result = viewModel.fetchAvailableHACameras()

            // Re-enable button
            preVideoButton.isEnabled = true

            // Show error toast if fetch failed (but still show selector with device cameras)
            if (result.isFailure) {
                Toast.makeText(
                    this@MainActivity,
                    R.string.camera_list_fetch_error,
                    Toast.LENGTH_SHORT
                ).show()
            }

            // Get options (will use fetched cameras or empty list on failure)
            val options = viewModel.getAvailableVideoSources()

            val bottomSheet = BottomSheetDialog(this@MainActivity)
            val sheetView = layoutInflater.inflate(R.layout.bottom_sheet_camera_source, null)
            bindCameraPickerHeader(sheetView, bottomSheet)

            val recyclerView = sheetView.findViewById<RecyclerView>(R.id.sourceList)
            recyclerView.layoutManager = LinearLayoutManager(this@MainActivity)
            recyclerView.adapter = CameraSourceAdapter(options) { selectedType ->
                bottomSheet.dismiss()
                viewModel.setPreChatVideoSource(selectedType)
            }

            bottomSheet.setContentView(sheetView)
            bottomSheet.show()
        }
    }

    /**
     * Update pre-video button appearance based on enabled state.
     */
    private fun updatePreVideoButtonAppearance(enabled: Boolean) {
        if (enabled) {
            // Video enabled - filled style
            preVideoButton.backgroundTintList = ContextCompat.getColorStateList(this, R.color.teal_primary)
            preVideoButton.iconTint = ColorStateList.valueOf(ContextCompat.getColor(this, R.color.white))
            preVideoButton.setTextColor(ContextCompat.getColor(this, R.color.white))
            preVideoButton.strokeWidth = 0
        } else {
            // Video disabled - outlined style
            preVideoButton.backgroundTintList = ContextCompat.getColorStateList(this, android.R.color.transparent)
            preVideoButton.iconTint = ColorStateList.valueOf(ContextCompat.getColor(this, R.color.teal_primary))
            preVideoButton.setTextColor(ContextCompat.getColor(this, R.color.teal_primary))
            preVideoButton.strokeWidth = (1 * resources.displayMetrics.density).toInt()
        }
    }

    /**
     * Update pre-video button text based on selected source.
     */
    private fun updatePreVideoButtonText(source: VideoSourceType) {
        preVideoButton.text = when (source) {
            is VideoSourceType.None -> "Video"
            is VideoSourceType.DeviceCamera -> if (source.facing == CameraFacing.FRONT) "Front" else "Back"
            is VideoSourceType.HACamera -> source.friendlyName.take(10) // Truncate long names
        }
    }

    /**
     * Auto-start video capture with the pre-selected source.
     * Called when chat becomes active and video start is enabled.
     */
    private fun autoStartPreSelectedVideo() {
        lifecycleScope.launch {
            // Small delay to ensure session is fully initialized
            kotlinx.coroutines.delay(500)

            // Verify session is still active after delay - user may have stopped chat
            if (viewModel.uiState.value != UiState.ChatActive) {
                Log.d("MainActivity", "Auto-start video cancelled - session no longer active")
                return@launch
            }

            // Read source AFTER delay to ensure we get the latest user selection
            val source = viewModel.selectedVideoSource.value
            if (source == VideoSourceType.None) return@launch

            when (source) {
                is VideoSourceType.DeviceCamera -> {
                    // Check camera permission
                    if (ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.CAMERA)
                        == PackageManager.PERMISSION_GRANTED) {
                        startDeviceCameraSource(source.facing)
                    } else {
                        // Request permission - store pending source and mark as auto-start
                        pendingSourceType = source
                        isAutoStartPermissionRequest = true
                        requestCameraPermissionLauncher.launch(Manifest.permission.CAMERA)
                    }
                }
                is VideoSourceType.HACamera -> {
                    // Fetch fresh camera status before checking availability
                    val fetchResult = viewModel.fetchAvailableHACameras()

                    // Check if HA camera is available using fresh data
                    val available = viewModel.availableHACameras.value.any {
                        it.entityId == source.entityId && it.state != "unavailable"
                    }

                    if (fetchResult.isSuccess && available) {
                        startHACameraSource(source)
                    } else {
                        Toast.makeText(this@MainActivity, R.string.video_source_unavailable, Toast.LENGTH_SHORT).show()
                        viewModel.setPreChatVideoSource(VideoSourceType.None)
                    }
                }
                is VideoSourceType.None -> { /* Do nothing */ }
            }
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        // Clean up video source resources
        stopCurrentVideoSource()
    }
}
