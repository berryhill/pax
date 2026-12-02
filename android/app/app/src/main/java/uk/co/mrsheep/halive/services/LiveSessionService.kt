package uk.co.mrsheep.halive.services

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Binder
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import kotlinx.coroutines.CoroutineScope
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.drop
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.core.AppLogger
import uk.co.mrsheep.halive.core.CameraConfig
import uk.co.mrsheep.halive.services.CameraEntity
import uk.co.mrsheep.halive.core.DummyToolsConfig
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.LaneConfig
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.SecretRedactor
import uk.co.mrsheep.halive.core.TranscriptItem
import uk.co.mrsheep.halive.core.TranscriptionSpeaker
import uk.co.mrsheep.halive.services.audio.MediaVolumeController
import uk.co.mrsheep.halive.services.audio.MicrophoneHelper
import uk.co.mrsheep.halive.services.camera.CameraFacing
import uk.co.mrsheep.halive.services.camera.VideoSource
import uk.co.mrsheep.halive.services.control.AndroidAppControlRuntime
import uk.co.mrsheep.halive.services.control.LocalUiControlToolProvider
import uk.co.mrsheep.halive.services.glasses.GlassesVoiceTrigger
import uk.co.mrsheep.halive.services.conversation.ConversationService
import uk.co.mrsheep.halive.services.conversation.ConversationServiceFactory
import uk.co.mrsheep.halive.services.conversation.SessionConnectionState
import uk.co.mrsheep.halive.services.pipecat.PipecatWebRtcConversationService
import uk.co.mrsheep.halive.services.mcp.BridgeConnectionState
import uk.co.mrsheep.halive.services.mcp.McpClientManager
import uk.co.mrsheep.halive.services.mcp.McpInputSchema
import uk.co.mrsheep.halive.services.mcp.McpProperty
import uk.co.mrsheep.halive.services.mcp.McpTool
import uk.co.mrsheep.halive.services.mcp.MultiBridgeMcpManager
import uk.co.mrsheep.halive.services.mcp.ToolCallResult
import uk.co.mrsheep.halive.services.mcp.ToolContent
import uk.co.mrsheep.halive.services.mcp.VoiceContextTurn
import uk.co.mrsheep.halive.services.mcp.postFleetContextTurns
import uk.co.mrsheep.halive.services.transcript.GeminiEmbeddingClient
import uk.co.mrsheep.halive.services.transcript.PhoneTranscriptStore
import uk.co.mrsheep.halive.ui.MainActivity
import uk.co.mrsheep.halive.ui.UiState
import uk.co.mrsheep.halive.ui.camera.CameraPipFormatter
import uk.co.mrsheep.halive.ui.history.TranscriptTurnMapper

/**
 * Foreground service that hosts the live conversation session.
 *
 * This service allows the conversation to continue even when the app is backgrounded.
 * It manages the ConversationService, MCP client, and tool executor, and exposes
 * state flows for UI updates.
 */
class LiveSessionService : Service(), AppLogger {

    companion object {
        private const val TAG = "LiveSessionService"
        private const val NOTIFICATION_ID = 1001
        private const val CHANNEL_ID = "live_session_channel"
        private const val ACTION_STOP = "uk.co.mrsheep.halive.STOP_SESSION"
    }

    // Binder for activity communication
    private val binder = LocalBinder()

    // Service scope for coroutines
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private val contextSyncScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    // Session components
    private var conversationService: ConversationService? = null
    private var multiBridgeMcp: MultiBridgeMcpManager? = null
    private var bridgeSyncObserverJob: Job? = null
    private var bridgeStateObserverJob: Job? = null
    private var toolExecutor: ToolExecutor? = null
    private var currentProfile: Profile? = null
    private var allowedModelCameras: Set<String> = emptySet()
    private var sessionWakeLock: PowerManager.WakeLock? = null
    private val phoneTranscriptStore: PhoneTranscriptStore by lazy {
        PhoneTranscriptStore.getInstance(applicationContext)
    }
    private val embeddingClient: GeminiEmbeddingClient by lazy {
        val app = application as HAGeminiApp
        GeminiEmbeddingClient(app.sharedHttpClient)
    }

    // Buffered spoken turn state for syncing finalized turns to /api/v1/context/turns
    private val turnBufferLock = Any()
    private var pendingTurnSpeaker: TranscriptionSpeaker? = null
    private var pendingTurnText = StringBuilder()
    private var pendingTurnId: String = ""
    private var pendingTurnTs: Double = 0.0
    @Volatile
    private var lastLocalTurnSaveJob: Job? = null
    @Volatile
    private var lastBridgeTurnSyncJob: Job? = null
    @Volatile
    private var activeFleetSessionId: String = java.util.UUID.randomUUID().toString()
    @Volatile
    private var activeFleetIncognito: Boolean = false

    // State flows
    private val _transcriptionLogs = MutableStateFlow<List<TranscriptItem>>(emptyList())
    val transcriptionLogs: StateFlow<List<TranscriptItem>> = _transcriptionLogs.asStateFlow()

    private val _audioLevel = MutableStateFlow(0f)
    val audioLevel: StateFlow<Float> = _audioLevel.asStateFlow()

    private val _connectionState = MutableStateFlow<UiState>(UiState.ReadyToTalk)
    val connectionState: StateFlow<UiState> = _connectionState.asStateFlow()

    private val _toolLogs = MutableStateFlow<List<LogEntry>>(emptyList())
    val toolLogs: StateFlow<List<LogEntry>> = _toolLogs.asStateFlow()

    private val _isSessionActive = MutableStateFlow(false)
    val isSessionActive: StateFlow<Boolean> = _isSessionActive.asStateFlow()

    // Camera state
    private val _isCameraEnabled = MutableStateFlow(false)
    val isCameraEnabled: StateFlow<Boolean> = _isCameraEnabled.asStateFlow()

    private val _cameraFacing = MutableStateFlow(CameraFacing.FRONT)
    val cameraFacing: StateFlow<CameraFacing> = _cameraFacing.asStateFlow()

    // Available Home Assistant cameras (populated during session start)
    private val _availableHACameras = MutableStateFlow<List<CameraEntity>>(emptyList())
    val availableHACameras: StateFlow<List<CameraEntity>> = _availableHACameras.asStateFlow()

    // Video source is provided externally (managed by MainActivity for lifecycle binding)
    private var videoSource: VideoSource? = null

    // Model-controlled camera state
    private val _modelWatchingCamera = MutableStateFlow<String?>(null)  // entity_id or null
    val modelWatchingCamera: StateFlow<String?> = _modelWatchingCamera.asStateFlow()

    // Callback for requesting camera switch (set by MainActivity)
    var onModelCameraRequest: ((entityId: String, friendlyName: String, onApproved: () -> Unit, onDenied: () -> Unit) -> Unit)? = null

    inner class LocalBinder : Binder() {
        fun getService(): LiveSessionService = this@LiveSessionService
    }

    override fun onBind(intent: Intent): IBinder {
        return binder
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopSession()
            return START_NOT_STICKY
        }

        // Start foreground service
        startForeground(NOTIFICATION_ID, createNotification())
        return START_STICKY
    }

    /**
     * Creates a notification for the foreground service.
     * Uses Notification.CallStyle for API >= 31, standard notification otherwise.
     * Optionally includes profile information if available.
     */
    private fun createNotification(profile: Profile? = currentProfile): Notification {
        createNotificationChannel()

        val notificationIntent = Intent(this, MainActivity::class.java)
        val pendingIntent = PendingIntent.getActivity(
            this,
            0,
            notificationIntent,
            PendingIntent.FLAG_IMMUTABLE
        )

        val stopIntent = Intent(this, LiveSessionService::class.java).apply {
            action = ACTION_STOP
        }
        val stopPendingIntent = PendingIntent.getService(
            this,
            0,
            stopIntent,
            PendingIntent.FLAG_IMMUTABLE
        )

        // Use full profile name - Android automatically extracts initials for the letter bubble
        val displayName = profile?.name ?: "Pax"
        val notificationTitle = if (profile != null) "${profile.name} Active" else "Pax Active"

        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            // API 31+: Use CallStyle notification - Android extracts initials automatically
            val person = android.app.Person.Builder()
                .setName(displayName) // Android shows initials in letter bubble (e.g., "House Lizard" -> "HL")
                .setImportant(true)
                .build()

            Notification.Builder(this, CHANNEL_ID)
                .setContentTitle(notificationTitle)
                .setContentText("Listening...")
                .setSmallIcon(R.drawable.ic_launcher_foreground)
                .setContentIntent(pendingIntent)
                .setOngoing(true)
                .setStyle(
                    Notification.CallStyle.forOngoingCall(
                        person,
                        stopPendingIntent
                    )
                )
                .build()
        } else {
            // API < 31: Standard notification with Stop action
            NotificationCompat.Builder(this, CHANNEL_ID)
                .setContentTitle(notificationTitle)
                .setContentText("Listening...")
                .setSmallIcon(R.drawable.ic_launcher_foreground)
                .setContentIntent(pendingIntent)
                .setOngoing(true)
                .addAction(
                    R.drawable.ic_launcher_foreground,
                    "Stop",
                    stopPendingIntent
                )
                .build()
        }
    }

    /**
     * Creates the notification channel for Android O and above.
     */
    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "Pax Voice Session",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Ongoing Pax voice conversation"
                setShowBadge(false)
            }

            val notificationManager = getSystemService(NotificationManager::class.java)
            notificationManager.createNotificationChannel(channel)
        }
    }

    private fun acquireSessionWakeLock() {
        try {
            if (sessionWakeLock == null) {
                val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
                sessionWakeLock = pm.newWakeLock(
                    PowerManager.PARTIAL_WAKE_LOCK,
                    "Pax::VoiceSession"
                ).apply {
                    setReferenceCounted(false)
                }
            }
            sessionWakeLock?.let { wl ->
                if (!wl.isHeld) {
                    // 2-hour safety ceiling; explicitly released in stopSession() and onDestroy()
                    wl.acquire(2 * 60 * 60 * 1000L)
                    Log.d(TAG, "Acquired PARTIAL_WAKE_LOCK for live voice session")
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Failed to acquire WakeLock: ${e.message}")
        }
    }

    private fun releaseSessionWakeLock() {
        try {
            sessionWakeLock?.let { wl ->
                if (wl.isHeld) {
                    wl.release()
                    Log.d(TAG, "Released PARTIAL_WAKE_LOCK")
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Failed to release WakeLock: ${e.message}")
        } finally {
            sessionWakeLock = null
        }
    }

    /**
     * Starts a conversation session with the given profile.
     *
     * @param profile The profile configuration for the session
     * @param externalMicrophoneHelper Optional MicrophoneHelper to handover from external source
     */
    fun startSession(profile: Profile, externalMicrophoneHelper: MicrophoneHelper? = null) {
        // Guard against duplicate session starts
        if (_isSessionActive.value) {
            Log.w(TAG, "startSession called but session already active - ignoring")
            return
        }

        serviceScope.launch {
            try {
                _connectionState.value = UiState.Initializing

                val app = application as HAGeminiApp

                conversationService = ConversationServiceFactory.create(this@LiveSessionService)
                val isLane2 = LaneConfig.isLane2Active(this@LiveSessionService)

                // Connect simultaneously to all enabled paired bridges
                val enabledBridges = FleetConfig.getEnabledBridges(this@LiveSessionService)
                if (enabledBridges.isEmpty() && !isLane2) {
                    throw IllegalStateException("No enabled Fleet MCP bridges configured")
                }
                val incognitoMode = FleetConfig.incognito(this@LiveSessionService)
                activeFleetIncognito = incognitoMode
                resetPendingVoiceTurn()

                val mcp = MultiBridgeMcpManager { bridge ->
                    val token = bridge.bearerToken.takeIf { it.isNotBlank() }
                    McpClientManager(
                        baseUrl = bridge.url,
                        bearerToken = token,
                        incognito = incognitoMode,
                        sharedHttpClient = app.sharedHttpClient,
                        requestSigner = app.getFleetRequestSigner(bridge),
                        bridgeId = bridge.bridgeId,
                        bridgeName = bridge.name.ifBlank { bridge.bridgeId },
                        onFleetUpdate = { update ->
                            serviceScope.launch {
                                if (_isSessionActive.value) {
                                    val timestamp = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US)
                                        .format(java.util.Date())
                                    val labelParts = listOfNotNull(
                                        update.bridgeName?.takeIf { it.isNotBlank() },
                                        update.handle?.takeIf { it.isNotBlank() },
                                        update.agent?.takeIf { it.isNotBlank() },
                                        update.status?.takeIf { it.isNotBlank() }
                                    )
                                    val paramsSummary = if (labelParts.isNotEmpty()) {
                                        labelParts.joinToString(" · ")
                                    } else {
                                        "SSE push-back"
                                    }
                                    val succeeded = update.status?.lowercase() != "failed"
                                    Log.i(TAG, "Queueing Fleet SSE update ($paramsSummary) for Gemini Live")
                                    try {
                                        conversationService?.sendFleetUpdate(update.formatForVoice())
                                        addLogEntry(
                                            LogEntry(
                                                timestamp = timestamp,
                                                toolName = "Fleet Update",
                                                parameters = paramsSummary,
                                                success = succeeded,
                                                result = update.summary
                                            )
                                        )
                                        addToolCallToTranscriptWithLinks(
                                            toolName = "Fleet Update",
                                            targetName = update.handle ?: update.agent,
                                            parameters = update.title ?: paramsSummary,
                                            success = succeeded,
                                            result = update.displaySummary(),
                                            links = update.links
                                        )
                                        savePhoneTurnAsync(
                                            turnId = java.util.UUID.randomUUID().toString(),
                                            sessionId = activeFleetSessionId,
                                            speaker = "fleet_update",
                                            text = update.formatForVoice(),
                                            createdAtMs = System.currentTimeMillis()
                                        )
                                    } catch (e: Exception) {
                                        Log.e(TAG, "Failed to forward fleet update: ${e.message}", e)
                                    }
                                }
                            }
                        },
                        onServerNotification = { summary ->
                            serviceScope.launch {
                                if (_isSessionActive.value) {
                                    val timestamp = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US)
                                        .format(java.util.Date())
                                    Log.i(TAG, "Queueing Fleet SSE update for Gemini Live")
                                    try {
                                        conversationService?.sendFleetUpdate(
                                            if (summary.startsWith("[Fleet update")) summary else "[Fleet update]: $summary"
                                        )
                                        addLogEntry(
                                            LogEntry(
                                                timestamp = timestamp,
                                                toolName = "Fleet Update",
                                                parameters = bridge.name.ifBlank { "SSE push-back" },
                                                success = true,
                                                result = summary
                                            )
                                        )
                                        addToolCallToTranscript(
                                            toolName = "Fleet Update",
                                            targetName = bridge.name.ifBlank { null },
                                            parameters = "Background agent update",
                                            success = true,
                                            result = summary
                                        )
                                        savePhoneTurnAsync(
                                            turnId = java.util.UUID.randomUUID().toString(),
                                            sessionId = activeFleetSessionId,
                                            speaker = "fleet_update",
                                            text = summary,
                                            createdAtMs = System.currentTimeMillis()
                                        )
                                    } catch (e: Exception) {
                                        Log.e(TAG, "Failed to forward fleet update: ${e.message}", e)
                                    }
                                }
                            }
                        },
                        onRoomTurn = { turn ->
                            serviceScope.launch {
                                if (_isSessionActive.value) {
                                    val timestamp = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US)
                                        .format(java.util.Date())
                                    val targetInfo = turn.addressee?.let { " -> $it" } ?: ""
                                    val hostPrefix = turn.bridgeName?.takeIf { it.isNotBlank() }?.let { "[$it] " } ?: ""
                                    Log.i(TAG, "Queueing room turn ${turn.roomId} #${turn.seq} (${turn.speaker}$targetInfo) for Gemini Live")
                                    try {
                                        conversationService?.sendFleetUpdate("$hostPrefix${turn.spokenPrompt}")
                                        addLogEntry(
                                            LogEntry(
                                                timestamp = timestamp,
                                                toolName = "Room: ${turn.speaker}$targetInfo",
                                                parameters = "${hostPrefix}${turn.roomId} #${turn.seq}",
                                                success = true,
                                                result = turn.text
                                            )
                                        )
                                        addToolCallToTranscript(
                                            toolName = "Room: ${turn.speaker}$targetInfo",
                                            targetName = turn.addressee ?: turn.bridgeName,
                                            parameters = "${hostPrefix}Group room turn #${turn.seq}",
                                            success = true,
                                            result = turn.text
                                        )
                                        savePhoneTurnAsync(
                                            turnId = "${turn.bridgeId ?: "bridge"}-${turn.roomId}-${turn.seq}",
                                            sessionId = activeFleetSessionId,
                                            speaker = "room:${turn.speaker}",
                                            text = turn.text,
                                            createdAtMs = System.currentTimeMillis()
                                        )
                                    } catch (e: Exception) {
                                        Log.e(TAG, "Failed to forward room turn: ${e.message}", e)
                                    }
                                }
                            }
                        }
                    )
                }

                val connectResults = mcp.connectAll(enabledBridges)
                multiBridgeMcp = mcp
                val connectedInfos = connectResults.filter { it.state == BridgeConnectionState.CONNECTED }
                app.uiCommandBus.updateState { snap ->
                    snap.copy(
                        enabledBridgesCount = enabledBridges.size,
                        enabledBridgeNames = enabledBridges.map { it.name.ifBlank { it.bridgeId } },
                        connectedBridgesCount = connectedInfos.size,
                        connectedBridgeNames = connectedInfos.map { it.bridgeName }
                    )
                }
                if (connectedInfos.isEmpty()) {
                    Log.w(TAG, "All ${enabledBridges.size} enabled bridges are currently offline; starting voice session in degraded local-tools mode")
                } else {
                    Log.i(TAG, "Connected to ${connectedInfos.size}/${enabledBridges.size} bridges: ${connectedInfos.joinToString { it.bridgeName }}")
                }

                activeFleetSessionId = mcp.connectedSessionTargets().firstOrNull()?.sessionId
                    ?: java.util.UUID.randomUUID().toString()

                // Keep UiCommandBus in sync with live bridge connection state
                bridgeStateObserverJob?.cancel()
                bridgeStateObserverJob = serviceScope.launch {
                    mcp.connectionStates.collect { states ->
                        val connected = states.filter { it.state == BridgeConnectionState.CONNECTED }
                        app.uiCommandBus.updateState { snap ->
                            snap.copy(
                                connectedBridgesCount = connected.size,
                                connectedBridgeNames = connected.map { it.bridgeName }
                            )
                        }
                    }
                }

                // Hot-attach/detach bridges mid-call when paired, enabled, disabled, or removed
                bridgeSyncObserverJob?.cancel()
                bridgeSyncObserverJob = serviceScope.launch(Dispatchers.IO) {
                    app.enabledBridges.drop(1).collect { updatedEnabled ->
                        runCatching { mcp.syncBridges(updatedEnabled) }
                            .onFailure { Log.w(TAG, "Hot bridge sync failed: ${it.message}") }
                    }
                }

                val recentPhoneBriefing = if (!incognitoMode) {
                    withContext(Dispatchers.IO) {
                        phoneTranscriptStore.recordSessionStart(activeFleetSessionId, profile.name)
                        phoneTranscriptStore.buildRecentBriefing(excludeSessionId = activeFleetSessionId)
                    }
                } else {
                    ""
                }

                val localTools = getLocalTools()

                // Determine base executor (wrap MCP with MockToolExecutor if dummy tools enabled)
                val baseExecutor: ToolExecutor = if (DummyToolsConfig.isEnabled(this@LiveSessionService)) {
                    val passthroughTools = buildList {
                        add("list_agents")
                        add("check_status")
                        addAll(localTools.keys)
                    }
                    MockToolExecutor(
                        realExecutor = mcp,
                        passthroughTools = passthroughTools
                    )
                } else {
                    mcp
                }

                // Wrap the base executor (which may be mocked) with AppToolExecutor
                toolExecutor = AppToolExecutor(
                    toolExecutor = baseExecutor,
                    logger = this@LiveSessionService,
                    setUIState = { uiState: UiState -> _connectionState.value = uiState },
                    localTools = localTools,
                )

                val sessionPreparer = SessionPreparer(
                    toolExecutor = toolExecutor!!,
                    logger = this@LiveSessionService,
                    localTools = localTools.keys,
                    onAudioLevel = { level -> _audioLevel.value = level },
                    fleetInstructions = mcp.mergedServerInstructions(),
                    recentPhoneContext = recentPhoneBriefing
                )

                val haCameras = sessionPreparer.prepareAndInitialize(profile, conversationService!!)
                _availableHACameras.value = haCameras

                // Store current profile for notification
                currentProfile = profile

                // Store allowed cameras for this session
                allowedModelCameras = profile.allowedModelCameras

                // Update notification with profile information
                val notificationManager = getSystemService(NotificationManager::class.java)
                notificationManager.notify(NOTIFICATION_ID, createNotification(profile))

                conversationService!!.setConnectionStateListener { state ->
                    serviceScope.launch {
                        handleSessionConnectionState(state)
                    }
                }

                _isSessionActive.value = true
                _connectionState.value = UiState.ChatActive
                acquireSessionWakeLock()
                conversationService!!.startSession(microphoneHelper = externalMicrophoneHelper)

                // Play ready beep to indicate session is active
                BeepHelper.playReadyBeep(this@LiveSessionService)

                // Send initial message to agent if configured
                profile.initialMessageToAgent.let { initialText ->
                    if (initialText.isNotBlank()) {
                        try {
                            conversationService!!.sendText(initialText)

                            val timestamp = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US)
                                .format(java.util.Date())

                            // Log it to tool logs
                            addLogEntry(
                                LogEntry(
                                    timestamp = timestamp,
                                    toolName = "System Startup",
                                    parameters = "Initial Message to Agent",
                                    success = true,
                                    result = "Sent: $initialText"
                                )
                            )
                        } catch (e: Exception) {
                            val timestamp = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US)
                                .format(java.util.Date())

                            addLogEntry(
                                LogEntry(
                                    timestamp = timestamp,
                                    toolName = "System Startup",
                                    parameters = "Initial Message to Agent",
                                    success = false,
                                    result = "Failed to send: ${e.message}"
                                )
                            )
                            // Don't fail the session, just log it
                        }
                    }
                }
            } catch (e: Exception) {
                // Log the full exception details to tool log for debugging
                val timestamp = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US)
                    .format(java.util.Date())

                addLogEntry(
                    LogEntry(
                        timestamp = timestamp,
                        toolName = "Session Start Error",
                        parameters = "Failed to start conversation session",
                        success = false,
                        result = "Exception: ${e.javaClass.simpleName}\n" +
                                "Message: ${e.message}\n\n" +
                                "Stack trace:\n${e.stackTraceToString()}"
                    )
                )

                // Clean up MCP connections if initialization failed
                releaseSessionWakeLock()
                bridgeSyncObserverJob?.cancel()
                bridgeSyncObserverJob = null
                bridgeStateObserverJob?.cancel()
                bridgeStateObserverJob = null
                toolExecutor = null
                multiBridgeMcp?.shutdown()
                multiBridgeMcp = null
                (application as? HAGeminiApp)?.uiCommandBus?.updateState {
                    it.copy(connectedBridgesCount = 0, connectedBridgeNames = emptyList())
                }

                _isSessionActive.value = false
                _connectionState.value = UiState.Error("Failed to start session: ${e.message}")
            }
        }
    }

    private fun handleSessionConnectionState(state: SessionConnectionState) {
        if (!_isSessionActive.value) return
        when (state) {
            is SessionConnectionState.Connected -> {
                if (_connectionState.value is UiState.Reconnecting) {
                    Log.i(TAG, "Voice session reconnected — restoring ChatActive state")
                }
                _connectionState.value = UiState.ChatActive
            }
            is SessionConnectionState.Reconnecting -> {
                Log.w(TAG, "Voice session reconnecting (${state.attempt}/${state.maxAttempts}): ${state.reason}")
                _connectionState.value = UiState.Reconnecting(
                    attempt = state.attempt,
                    maxAttempts = state.maxAttempts,
                    reason = state.reason
                )
            }
            is SessionConnectionState.Failed -> {
                Log.e(TAG, "Voice session connection failed permanently: ${state.reason}")
                stopSessionInternal(finalState = UiState.Error(state.reason))
            }
        }
    }

    /**
     * Stops the current conversation session.
     */
    fun stopSession() {
        stopSessionInternal(finalState = UiState.ReadyToTalk)
    }

    private fun stopSessionInternal(finalState: UiState) {
        BeepHelper.playEndBeep(this)
        releaseSessionWakeLock()

        // Stop video capture first
        if (_isCameraEnabled.value) {
            stopVideoCapture()
        }

        try {
            conversationService?.setConnectionStateListener(null)
            conversationService?.stopSession()
        } catch (e: Exception) {
            Log.e(TAG, "Error stopping conversation service: ${e.message}")
        }

        // Flush any remaining finalized voice turn before tearing down MCP
        flushPendingVoiceTurn()

        // Clean up MCP connections
        bridgeSyncObserverJob?.cancel()
        bridgeSyncObserverJob = null
        bridgeStateObserverJob?.cancel()
        bridgeStateObserverJob = null
        toolExecutor = null
        multiBridgeMcp?.shutdown()
        multiBridgeMcp = null
        (application as? HAGeminiApp)?.uiCommandBus?.updateState {
            it.copy(connectedBridgesCount = 0, connectedBridgeNames = emptyList())
        }

        // Clear profile
        currentProfile = null

        // Reset audio level
        _audioLevel.value = 0f

        // Clear available cameras
        _availableHACameras.value = emptyList()

        // Clear model camera state
        _modelWatchingCamera.value = null

        _isSessionActive.value = false
        _connectionState.value = finalState

        // Stop the foreground service
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    /**
     * Yields the MicrophoneHelper from the conversation service for handover.
     * Returns null if conversation service doesn't support handover or no session active.
     */
    fun yieldMicrophoneHelper(): MicrophoneHelper? {
        return conversationService?.yieldMicrophoneHelper()
    }

    /**
     * Start video capture and streaming to the conversation.
     *
     * @param source The VideoSource instance to use for video capture
     * @param onFrameSent Optional callback invoked when a frame is actually sent to the model.
     *                    Use this to update preview UI to show exactly what the model sees.
     */
    @Volatile
    private var lastVisionCardEmitMs: Long = 0L

    fun startVideoCapture(source: VideoSource, onFrameSent: ((ByteArray) -> Unit)? = null) {
        if (!_isSessionActive.value) {
            Log.w(TAG, "Cannot start video capture - no active session")
            return
        }

        videoSource = source
        lastVisionCardEmitMs = 0L
        val settings = CameraConfig.getSettings(applicationContext)
        val resLabel = CameraPipFormatter.shortResolutionLabel(settings.resolution)
        val fpsLabel = CameraPipFormatter.shortFpsLabel(settings.frameRate)
        val sourceLabel = source.displayName.ifBlank { source.sourceId }

        val wrappedOnFrameSent: (ByteArray) -> Unit = { jpegBytes ->
            onFrameSent?.invoke(jpegBytes)
            val nowMs = System.currentTimeMillis()
            if (lastVisionCardEmitMs == 0L || nowMs - lastVisionCardEmitMs >= 15_000L) {
                lastVisionCardEmitMs = nowMs
                val ts = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US)
                    .format(java.util.Date(nowMs))
                val kb = (jpegBytes.size / 1024).coerceAtLeast(1)
                val caption = "Streaming live frame (${kb} KB) to Gemini Live"
                _transcriptionLogs.value += TranscriptItem.VisionFrame(
                    sourceLabel = sourceLabel,
                    resolutionLabel = resLabel,
                    fpsLabel = fpsLabel,
                    caption = caption,
                    timestamp = ts
                )
                val sessionId = activeFleetSessionId
                if (!sessionId.isNullOrBlank()) {
                    val profileName = currentProfile?.name ?: ""
                    val encoded = TranscriptTurnMapper.encodeVisionTurn(
                        sourceLabel = sourceLabel,
                        resolutionLabel = resLabel,
                        fpsLabel = fpsLabel,
                        timestamp = ts,
                        caption = caption
                    )
                    serviceScope.launch(Dispatchers.IO) {
                        phoneTranscriptStore.markSessionFlags(sessionId, hasVision = true)
                        phoneTranscriptStore.appendTurn(
                            id = "vision_${nowMs}_${java.util.UUID.randomUUID().toString().take(6)}",
                            sessionId = sessionId,
                            speaker = TranscriptTurnMapper.SPEAKER_VISION,
                            text = encoded,
                            createdAtMs = nowMs,
                            profileName = profileName
                        )
                    }
                }
            }
        }

        conversationService?.startVideoCapture(source, wrappedOnFrameSent)
        _isCameraEnabled.value = true

        Log.d(TAG, "Video capture started from source: ${source.sourceId}")
    }

    /**
     * Stop video capture and streaming.
     */
    fun stopVideoCapture() {
        conversationService?.stopVideoCapture()
        videoSource = null
        _isCameraEnabled.value = false

        Log.d(TAG, "Video capture stopped")
    }

    /**
     * Update the camera facing direction state.
     * The actual camera switching is handled by MainActivity which owns the CameraHelper lifecycle.
     *
     * @param facing The new camera facing direction
     */
    fun setCameraFacing(facing: CameraFacing) {
        _cameraFacing.value = facing
        Log.d(TAG, "Camera facing updated to: $facing")
    }

    /**
     * Send a text message to the conversation service.
     */
    fun sendText(message: String) {
        serviceScope.launch {
            try {
                conversationService?.sendText(message)

                val timestamp = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US)
                    .format(java.util.Date())

                addLogEntry(
                    LogEntry(
                        timestamp = timestamp,
                        toolName = "Quick Message",
                        parameters = "User Quick Message",
                        success = true,
                        result = "Sent: $message"
                    )
                )
            } catch (e: Exception) {
                val timestamp = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US)
                    .format(java.util.Date())

                addLogEntry(
                    LogEntry(
                        timestamp = timestamp,
                        toolName = "Quick Message",
                        parameters = "User Quick Message",
                        success = false,
                        result = "Failed to send: ${e.message}"
                    )
                )
                Log.e(TAG, "Error sending message: ${e.message}", e)
            }
        }
    }

    /**
     * Clear all transcription logs.
     */
    fun clearTranscriptionLogs() {
        _transcriptionLogs.value = emptyList()
    }

    override fun addLogEntry(log: LogEntry) {
        _toolLogs.value += log
    }

    private fun resetPendingVoiceTurn() {
        synchronized(turnBufferLock) {
            pendingTurnSpeaker = null
            pendingTurnText.clear()
            pendingTurnId = ""
            pendingTurnTs = 0.0
        }
    }

    private fun bufferSpeechChunk(speaker: TranscriptionSpeaker, chunk: String) {
        if (chunk.isEmpty()) return
        val completed: VoiceContextTurn? = synchronized(turnBufferLock) {
            var flushed: VoiceContextTurn? = null
            if (pendingTurnSpeaker != null && pendingTurnSpeaker != speaker) {
                flushed = takePendingTurnLocked()
            }
            if (pendingTurnSpeaker == null) {
                pendingTurnSpeaker = speaker
                pendingTurnId = java.util.UUID.randomUUID().toString()
                pendingTurnTs = System.currentTimeMillis() / 1000.0
            }
            pendingTurnText.append(chunk)
            flushed
        }
        if (completed != null) {
            dispatchContextTurnAsync(completed)
        }
    }

    override fun flushPendingVoiceTurn() {
        val completed = synchronized(turnBufferLock) { takePendingTurnLocked() }
        if (completed != null) {
            dispatchContextTurnAsync(completed)
        }
    }

    override suspend fun flushPendingVoiceTurnAndSync(syncToBridge: Boolean, timeoutMs: Long) {
        val completed = synchronized(turnBufferLock) { takePendingTurnLocked() }
        if (completed != null) {
            dispatchContextTurnAsync(completed)
        }
        val localJob = lastLocalTurnSaveJob
        if (localJob != null && !localJob.isCompleted) {
            withTimeoutOrNull(timeoutMs) { localJob.join() }
        }
        if (syncToBridge) {
            val bridgeJob = lastBridgeTurnSyncJob
            if (bridgeJob != null && !bridgeJob.isCompleted) {
                withTimeoutOrNull(timeoutMs) { bridgeJob.join() }
            }
        }
    }

    private fun takePendingTurnLocked(): VoiceContextTurn? {
        val speaker = pendingTurnSpeaker ?: return null
        val text = pendingTurnText.toString().trim()
        val id = pendingTurnId
        val ts = pendingTurnTs
        pendingTurnSpeaker = null
        pendingTurnText.clear()
        pendingTurnId = ""
        pendingTurnTs = 0.0
        if (text.isEmpty()) return null
        val role = if (speaker == TranscriptionSpeaker.USER) "user" else "assistant"
        return VoiceContextTurn(id = id, role = role, text = text, ts = ts)
    }

    private fun savePhoneTurnAsync(
        turnId: String,
        sessionId: String,
        speaker: String,
        text: String,
        createdAtMs: Long
    ): Job? {
        val incognito = activeFleetIncognito || FleetConfig.incognito(this)
        if (incognito || text.isBlank()) return null
        val profileName = currentProfile?.name ?: ""
        val localWriteJob = contextSyncScope.launch {
            // 1. Store immediately on-device with offline 256-dim trigram/token vector (<1ms)
            phoneTranscriptStore.appendTurn(
                id = turnId,
                sessionId = sessionId,
                speaker = speaker,
                text = text,
                createdAtMs = createdAtMs,
                profileName = profileName
            )
            // 2. Best-effort async 256-dim Gemini neural semantic embedding upgrade (detached so sync barrier doesn't block on network)
            contextSyncScope.launch {
                val apiKey = GeminiConfig.getApiKey(this@LiveSessionService)
                val semanticVec = embeddingClient.embed(text, apiKey)
                if (semanticVec != null) {
                    phoneTranscriptStore.updateSemanticEmbedding(turnId, semanticVec)
                }
            }
        }
        lastLocalTurnSaveJob = localWriteJob
        return localWriteJob
    }

    private fun dispatchContextTurnAsync(turn: VoiceContextTurn) {
        val incognito = activeFleetIncognito || FleetConfig.incognito(this)
        if (incognito) return
        val sessionId = activeFleetSessionId

        // Always persist locally on the phone first (works even offline or across bridges)
        savePhoneTurnAsync(
            turnId = turn.id,
            sessionId = sessionId,
            speaker = turn.role,
            text = turn.text,
            createdAtMs = (turn.ts * 1000.0).toLong()
        )

        val app = application as? HAGeminiApp ?: return
        val targets = multiBridgeMcp?.connectedSessionTargets().orEmpty()
        if (targets.isEmpty()) return
        lastBridgeTurnSyncJob = contextSyncScope.launch {
            targets.map { target ->
                async {
                    val token = target.bridge.bearerToken.takeIf { it.isNotBlank() }
                    postFleetContextTurns(
                        sharedHttpClient = app.sharedHttpClient,
                        baseUrl = target.bridge.url,
                        bearerToken = token,
                        incognito = incognito,
                        sessionId = target.sessionId,
                        turns = listOf(turn),
                        requestSigner = app.getFleetRequestSigner(target.bridge)
                    )
                }
            }.awaitAll()
        }
    }

    private val glassesUtteranceBuffer = StringBuilder()

    override fun addModelTranscription(chunk: String, isThought: Boolean) {
        if (!isThought) {
            synchronized(glassesUtteranceBuffer) { glassesUtteranceBuffer.clear() }
        }
        _transcriptionLogs.value += TranscriptItem.Speech(
            speaker = if (isThought) TranscriptionSpeaker.MODELTHOUGHT else TranscriptionSpeaker.MODEL,
            chunk = chunk,
        )
        if (!isThought) {
            bufferSpeechChunk(TranscriptionSpeaker.MODEL, chunk)
        }
    }

    override fun addUserTranscription(chunk: String) {
        _transcriptionLogs.value += TranscriptItem.Speech(
            speaker = TranscriptionSpeaker.USER,
            chunk = chunk,
        )
        bufferSpeechChunk(TranscriptionSpeaker.USER, chunk)

        // Route "Pax, take a look" (and natural variations) locally into GlassesCaptureCoordinator
        // so single-still capture works standalone even when the fleet bridge is unreachable.
        val candidate = synchronized(glassesUtteranceBuffer) {
            if (glassesUtteranceBuffer.isNotEmpty() && !chunk.startsWith(" ")) {
                glassesUtteranceBuffer.append(' ')
            }
            glassesUtteranceBuffer.append(chunk)
            if (glassesUtteranceBuffer.length > 240) {
                glassesUtteranceBuffer.delete(0, glassesUtteranceBuffer.length - 240)
            }
            glassesUtteranceBuffer.toString()
        }
        val match = GlassesVoiceTrigger.match(candidate)
        if (match.matched) {
            synchronized(glassesUtteranceBuffer) { glassesUtteranceBuffer.clear() }
            val app = application as? HAGeminiApp
            if (app != null) {
                serviceScope.launch(Dispatchers.IO) {
                    val outcome = app.glassesCaptureCoordinator.requestCapture(
                        spokenCaption = match.spokenCaption,
                        source = "voice_transcript"
                    )
                    forwardGlassesStillToLane2IfActive(app, outcome, match.spokenCaption)
                }
            }
        }
    }

    private suspend fun forwardGlassesStillToLane2IfActive(
        app: HAGeminiApp,
        outcome: uk.co.mrsheep.halive.services.glasses.GlassesCaptureOutcome,
        spokenCaption: String?
    ) {
        val pipecatService = conversationService as? PipecatWebRtcConversationService ?: return
        val captured = outcome as? uk.co.mrsheep.halive.services.glasses.GlassesCaptureOutcome.CapturedLocally
            ?: return
        runCatching {
            val imageFile = app.glassesCaptureStore.imageFile(captured.captureId)
            if (imageFile.isFile) {
                val bytes = imageFile.readBytes()
                pipecatService.sendStillImage(
                    jpegBytes = bytes,
                    caption = spokenCaption?.takeIf { it.isNotBlank() } ?: captured.caption,
                    captureId = captured.captureId,
                    source = "meta_glasses"
                )
            }
        }.onFailure { err ->
            Log.w(TAG, "Failed forwarding Meta glasses still to Lane 2 Pipecat session: ${err.message}")
        }
    }

    override fun addToolCallToTranscript(toolName: String, targetName: String?, parameters: String, success: Boolean, result: String) {
        addToolCallToTranscriptWithLinks(toolName, targetName, parameters, success, result, emptyList())
    }

    private fun addToolCallToTranscriptWithLinks(
        toolName: String,
        targetName: String?,
        parameters: String,
        success: Boolean,
        result: String,
        links: List<uk.co.mrsheep.halive.services.mcp.FleetLink>
    ) {
        flushPendingVoiceTurn()
        val safeParams = SecretRedactor.redact(parameters)
        val safeResult = SecretRedactor.redact(result)
        val nowMs = System.currentTimeMillis()
        _transcriptionLogs.value += TranscriptItem.ToolCall(
            toolName = toolName,
            targetName = targetName,
            parameters = safeParams,
            success = success,
            result = safeResult,
            timestamp = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US).format(java.util.Date(nowMs)),
            links = links
        )
        val sessionId = activeFleetSessionId
        if (!sessionId.isNullOrBlank()) {
            val profileName = currentProfile?.name ?: ""
            val encoded = TranscriptTurnMapper.encodeToolTurn(
                toolName = toolName,
                targetName = targetName,
                success = success,
                parameters = safeParams,
                result = safeResult
            )
            serviceScope.launch(Dispatchers.IO) {
                phoneTranscriptStore.markSessionFlags(sessionId, hasToolCalls = true)
                phoneTranscriptStore.appendTurn(
                    id = "tool_${nowMs}_${java.util.UUID.randomUUID().toString().take(6)}",
                    sessionId = sessionId,
                    speaker = TranscriptTurnMapper.SPEAKER_TOOL,
                    text = encoded,
                    createdAtMs = nowMs,
                    profileName = profileName
                )
            }
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        releaseSessionWakeLock()
        flushPendingVoiceTurn()
        // Clean up conversation service
        conversationService?.cleanup()
        conversationService = null

        // Clean up MCP connections
        bridgeSyncObserverJob?.cancel()
        bridgeSyncObserverJob = null
        bridgeStateObserverJob?.cancel()
        bridgeStateObserverJob = null
        multiBridgeMcp?.shutdown()
        multiBridgeMcp = null

        // Clear profile
        currentProfile = null

        // Cancel all coroutines
        serviceScope.cancel()
    }

    /**
     * Start watching a camera (called by model via tool).
     * Returns result indicating success or failure.
     */
    fun modelStartWatchingCamera(entityId: String): ToolCallResult {
        // Check if camera is in allowed list
        if (entityId !in allowedModelCameras) {
            return ToolCallResult(
                isError = true,
                content = listOf(ToolContent(type = "text", text = "Camera '$entityId' is not in your allowed camera list. Check the <available_cameras> section in your system prompt to see which cameras you can access."))
            )
        }

        // Find camera info
        val camera = _availableHACameras.value.find { it.entityId == entityId }
        if (camera == null) {
            return ToolCallResult(
                isError = true,
                content = listOf(ToolContent(type = "text", text = "Camera '$entityId' not found in available cameras."))
            )
        }

        // Check if user has device camera active - need to prompt
        if (_isCameraEnabled.value && _modelWatchingCamera.value == null) {
            // User has a camera active, need to request permission via callback
            val callback = onModelCameraRequest
            if (callback == null) {
                // No callback set up yet - just proceed without prompting
                // This shouldn't happen in normal flow, but handle gracefully
            } else {
                var approved = false
                val latch = CountDownLatch(1)

                callback.invoke(
                    entityId,
                    camera.friendlyName,
                    { approved = true; latch.countDown() },
                    { approved = false; latch.countDown() }
                )

                // This is synchronous for simplicity - the callback will be called on main thread
                // In practice, this should complete quickly as user sees dialog
                try {
                    latch.await(30, TimeUnit.SECONDS)
                } catch (e: Exception) {
                    return ToolCallResult(
                        isError = true,
                        content = listOf(ToolContent(type = "text", text = "Timeout waiting for user approval to switch camera view."))
                    )
                }

                if (!approved) {
                    return ToolCallResult(
                        isError = false,
                        content = listOf(ToolContent(type = "text", text = "The user declined the request to switch to camera '${camera.friendlyName}'."))
                    )
                }
            }
        }

        // Set model watching state
        _modelWatchingCamera.value = entityId

        return ToolCallResult(
            isError = false,
            content = listOf(ToolContent(type = "text", text = "Now viewing camera '${camera.friendlyName}' (${entityId}). Video frames are being streamed to you. Call StopWatchingCamera when you no longer need to see this view."))
        )
    }

    /**
     * Stop watching the current camera.
     */
    fun modelStopWatchingCamera(): ToolCallResult {
        val wasWatching = _modelWatchingCamera.value
        _modelWatchingCamera.value = null

        return if (wasWatching != null) {
            ToolCallResult(
                isError = false,
                content = listOf(ToolContent(type = "text", text = "Stopped viewing camera. Video streaming has ended."))
            )
        } else {
            ToolCallResult(
                isError = false,
                content = listOf(ToolContent(type = "text", text = "No camera was being viewed."))
            )
        }
    }

    /**
     * Clear model watching state (called when user overrides camera selection).
     */
    fun clearModelWatchingCamera() {
        _modelWatchingCamera.value = null
    }

    /**
     * Returns on-device local tools (EndConversation + phone transcript storage & vector recall).
     */
    private fun getLocalTools(): Map<String, LocalTool> {
        fun formatTime(ms: Long): String =
            java.text.SimpleDateFormat("yyyy-MM-dd HH:mm", java.util.Locale.US).format(java.util.Date(ms))
        val controlRuntime = AndroidAppControlRuntime(
            context = applicationContext,
            logsProvider = { _toolLogs.value },
            sendTextAction = { msg -> sendText(msg) },
            archiveAction = {
                flushPendingVoiceTurn()
                val sid = activeFleetSessionId
                if (!sid.isNullOrBlank()) {
                    serviceScope.launch(Dispatchers.IO) {
                        phoneTranscriptStore.markSessionFlags(sid, archived = true)
                    }
                    true
                } else {
                    false
                }
            }
        )
        val coreTools = mapOf(
            "search_phone_transcripts" to LocalTool(
                definition = McpTool(
                    name = "search_phone_transcripts",
                    description = "Search BOTH the current ongoing call and past voice conversation transcripts stored directly on this phone using hybrid semantic + trigram vector search. Use whenever the user asks about something said earlier in this call or in a prior call.",
                    inputSchema = McpInputSchema(
                        type = "object",
                        properties = mapOf(
                            "query" to McpProperty(
                                type = "string",
                                description = "Topic, phrase, entity, or question to recall from phone conversation history"
                            ),
                            "limit" to McpProperty(
                                type = "integer",
                                description = "Maximum matching excerpts to return (default 6, max 15)"
                            ),
                            "session_id" to McpProperty(
                                type = "string",
                                description = "Optional session_id (or 'current' / 'previous') to restrict search to one conversation"
                            )
                        ),
                        required = listOf("query")
                    )
                ),
                execute = { _, arguments ->
                    val query = arguments["query"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
                    val limit = (arguments["limit"]?.jsonPrimitive?.intOrNull ?: 6).coerceIn(1, 15)
                    val rawSessionFilter = arguments["session_id"]?.jsonPrimitive?.contentOrNull?.trim()
                    val sessionFilter = when (rawSessionFilter?.lowercase(java.util.Locale.US)) {
                        "current", "this", "active", "now" -> activeFleetSessionId
                        else -> rawSessionFilter
                    }
                    if (query.isEmpty()) {
                        ToolCallResult(
                            isError = true,
                            content = listOf(ToolContent(type = "text", text = """{"error":"query is required"}"""))
                        )
                    } else {
                        val apiKey = GeminiConfig.getApiKey(this@LiveSessionService)
                        val querySemVec = embeddingClient.embed(query, apiKey)
                        val hits = withContext(Dispatchers.IO) {
                            phoneTranscriptStore.searchTranscripts(
                                query = query,
                                querySemanticVec = querySemVec,
                                limit = limit,
                                sessionId = sessionFilter,
                                activeSessionId = activeFleetSessionId
                            )
                        }
                        val (totalSessions, totalTurns) = withContext(Dispatchers.IO) {
                            phoneTranscriptStore.getCounts()
                        }
                        val payload = buildJsonObject {
                            put("query", query)
                            put("semantic_vector_used", querySemVec != null)
                            put("stored_sessions", totalSessions)
                            put("stored_turns", totalTurns)
                            put("match_count", hits.size)
                            put("matches", buildJsonArray {
                                for (hit in hits) {
                                    add(buildJsonObject {
                                        put("session_id", hit.turn.sessionId)
                                        put("time", formatTime(hit.turn.createdAtMs))
                                        put("speaker", hit.turn.speaker)
                                        put("text", hit.turn.text)
                                        put("score", ((hit.score * 1000).toInt() / 1000.0))
                                        hit.contextBefore?.let {
                                            put("context_before", "${it.speaker}: ${it.text.take(220)}")
                                        }
                                        hit.contextAfter?.let {
                                            put("context_after", "${it.speaker}: ${it.text.take(220)}")
                                        }
                                    })
                                }
                            })
                        }.toString()
                        ToolCallResult(
                            isError = false,
                            content = listOf(ToolContent(type = "text", text = payload))
                        )
                    }
                }
            ),
            "list_phone_conversations" to LocalTool(
                definition = McpTool(
                    name = "list_phone_conversations",
                    description = "List recent voice conversations stored directly on this phone (with timestamps, turn counts, and opening topic previews).",
                    inputSchema = McpInputSchema(
                        type = "object",
                        properties = mapOf(
                            "limit" to McpProperty(
                                type = "integer",
                                description = "How many recent conversations to list (default 8, max 25)"
                            )
                        )
                    )
                ),
                execute = { _, arguments ->
                    val limit = (arguments["limit"]?.jsonPrimitive?.intOrNull ?: 8).coerceIn(1, 25)
                    val sessions = withContext(Dispatchers.IO) {
                        phoneTranscriptStore.listSessions(limit)
                    }
                    val payload = buildJsonObject {
                        put("count", sessions.size)
                        put("conversations", buildJsonArray {
                            for (s in sessions) {
                                add(buildJsonObject {
                                    put("session_id", s.sessionId)
                                    put("is_current", s.sessionId == activeFleetSessionId)
                                    put("profile", s.profileName)
                                    put("started", formatTime(s.startedAtMs))
                                    put("updated", formatTime(s.updatedAtMs))
                                    put("turn_count", s.turnCount)
                                    put("preview", s.preview)
                                })
                            }
                        })
                    }.toString()
                    ToolCallResult(
                        isError = false,
                        content = listOf(ToolContent(type = "text", text = payload))
                    )
                }
            ),
            "get_phone_transcript" to LocalTool(
                definition = McpTool(
                    name = "get_phone_transcript",
                    description = "Read the exact turn-by-turn transcript from turn 1 onward for THIS ongoing call or any prior saved call on this phone. Pass session_id='current' to read/quote earlier turns of THIS active call verbatim, 'previous' for the prior call, 'latest', or an exact session_id.",
                    inputSchema = McpInputSchema(
                        type = "object",
                        properties = mapOf(
                            "session_id" to McpProperty(
                                type = "string",
                                description = "'current' for THIS ongoing call from turn 1, 'previous' for the prior call, 'latest', or an exact session_id"
                            ),
                            "limit" to McpProperty(
                                type = "integer",
                                description = "Maximum turns to return (default 60, max 150)"
                            )
                        ),
                        required = listOf("session_id")
                    )
                ),
                execute = { _, arguments ->
                    val requestedId = arguments["session_id"]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()
                    val limit = (arguments["limit"]?.jsonPrimitive?.intOrNull ?: 60).coerceIn(1, 150)
                    val (resolvedId, turns) = withContext(Dispatchers.IO) {
                        phoneTranscriptStore.getSessionTranscript(
                            sessionId = requestedId.ifEmpty { "current" },
                            limit = limit,
                            activeSessionId = activeFleetSessionId
                        )
                    }
                    val payload = buildJsonObject {
                        put("found", resolvedId != null && turns.isNotEmpty())
                        if (resolvedId != null) put("session_id", resolvedId)
                        put("turn_count", turns.size)
                        put("turns", buildJsonArray {
                            for (t in turns) {
                                add(buildJsonObject {
                                    put("time", formatTime(t.createdAtMs))
                                    put("speaker", t.speaker)
                                    put("text", t.text)
                                })
                            }
                        })
                    }.toString()
                    ToolCallResult(
                        isError = false,
                        content = listOf(ToolContent(type = "text", text = payload))
                    )
                }
            ),
            "get_media_volume" to LocalTool(
                definition = McpTool(
                    name = "get_media_volume",
                    description = "Read the phone's current Android media volume (STREAM_MUSIC), scale, call volume (STREAM_VOICE_CALL), and active communication/Bluetooth audio routing state.",
                    inputSchema = McpInputSchema(
                        type = "object",
                        properties = emptyMap()
                    )
                ),
                execute = { _, _ ->
                    val controller = MediaVolumeController.fromContext(this@LiveSessionService)
                    if (controller == null) {
                        ToolCallResult(
                            isError = true,
                            content = listOf(ToolContent(type = "text", text = """{"error":"AudioManager unavailable"}"""))
                        )
                    } else {
                        val snap = controller.getSnapshot()
                        val payload = buildJsonObject {
                            put("volume_scope", "android_media_stream")
                            put("media_volume", snap.mediaVolume)
                            put("media_min_volume", snap.mediaMinVolume)
                            put("media_max_volume", snap.mediaMaxVolume)
                            put("media_percent", snap.mediaPercent)
                            put("call_volume", snap.callVolume)
                            put("call_max_volume", snap.callMaxVolume)
                            put("audio_mode", snap.audioMode)
                            put("in_communication_mode", snap.isInCommunicationMode)
                            put("bluetooth_sco_active", snap.bluetoothScoActive)
                            snap.communicationDevice?.let { put("communication_device", it) }
                            put("is_volume_fixed", snap.isVolumeFixed)
                        }.toString()
                        ToolCallResult(
                            isError = false,
                            content = listOf(ToolContent(type = "text", text = payload))
                        )
                    }
                }
            ),
            "set_media_volume" to LocalTool(
                definition = McpTool(
                    name = "set_media_volume",
                    description = "Adjust the phone's Android system media volume (STREAM_MUSIC) explicitly without changing the active voice call volume (STREAM_VOICE_CALL). Provide exactly one of percent (0-100), level (raw stream index), or step (signed integer delta like -1 or +1). Verifies the post-change volume and reports an accurate error if Android/Bluetooth SCO keeps media volume locked during a call.",
                    inputSchema = McpInputSchema(
                        type = "object",
                        properties = mapOf(
                            "percent" to McpProperty(
                                type = "integer",
                                description = "Target media volume percentage from 0 to 100 (scaled to the device's live STREAM_MUSIC range, e.g. 0-25 on Pixel Bluetooth)"
                            ),
                            "level" to McpProperty(
                                type = "integer",
                                description = "Exact raw STREAM_MUSIC volume index"
                            ),
                            "step" to McpProperty(
                                type = "integer",
                                description = "Relative step adjustment on STREAM_MUSIC (e.g. -1 to lower one step, +1 to raise one step)"
                            ),
                            "show_ui" to McpProperty(
                                type = "boolean",
                                description = "Whether to display the Android volume slider overlay (default false)"
                            )
                        )
                    )
                ),
                execute = { _, arguments ->
                    val controller = MediaVolumeController.fromContext(this@LiveSessionService)
                    val percent = arguments["percent"]?.jsonPrimitive?.intOrNull
                    val level = arguments["level"]?.jsonPrimitive?.intOrNull
                    val step = arguments["step"]?.jsonPrimitive?.intOrNull
                    val showUi = arguments["show_ui"]?.jsonPrimitive?.booleanOrNull ?: false
                    val providedTargets = listOfNotNull(percent, level, step).size
                    if (controller == null) {
                        ToolCallResult(
                            isError = true,
                            content = listOf(ToolContent(type = "text", text = """{"error":"AudioManager unavailable"}"""))
                        )
                    } else if (providedTargets != 1) {
                        ToolCallResult(
                            isError = true,
                            content = listOf(ToolContent(type = "text", text = """{"error":"Provide exactly one of percent, level, or step"}"""))
                        )
                    } else {
                        val result = when {
                            percent != null -> controller.setMediaVolumePercent(percent, showUi = showUi)
                            step != null -> controller.adjustMediaVolumeSteps(step, showUi = showUi)
                            else -> controller.setMediaVolumeIndex(level!!, showUi = showUi)
                        }
                        val payload = buildJsonObject {
                            put("volume_scope", "android_media_stream")
                            put("applied", result.applied)
                            put("partial", result.partial)
                            put("method_used", result.methodUsed)
                            put("before_volume", result.before.mediaVolume)
                            put("target_volume", result.targetVolume)
                            put("target_percent", result.targetPercent)
                            put("after_volume", result.after.mediaVolume)
                            put("max_volume", result.after.mediaMaxVolume)
                            put("after_percent", result.after.mediaPercent)
                            put("call_volume", result.after.callVolume)
                            put("call_max_volume", result.after.callMaxVolume)
                            put("call_volume_unchanged", result.callVolumeUnchanged)
                            put("audio_mode", result.after.audioMode)
                            put("in_communication_mode", result.after.isInCommunicationMode)
                            put("bluetooth_sco_active", result.after.bluetoothScoActive)
                            result.after.communicationDevice?.let { put("communication_device", it) }
                            result.failureReason?.let { put("error", it) }
                        }.toString()
                        ToolCallResult(
                            isError = !result.applied,
                            content = listOf(ToolContent(type = "text", text = payload))
                        )
                    }
                }
            ),
            "EndConversation" to LocalTool(
                definition = McpTool(
                    name = "EndConversation",
                    description = """
                    Immediately ends the conversation.

                    Use when the conversation has come to its natural end, for example, if the user says "that's all", or "thanks" with no obvious follow up.

                    Tell the user 'goodbye' and call this tool to end the conversation.
                    """.trimIndent(),
                    inputSchema = McpInputSchema(
                        type = "object",
                        properties = mapOf("reason" to McpProperty(
                            type = "string",
                            description = "Brief reason why this conversation has come to an end"
                        ))
                    ),
                ),
                execute = { _: String, arguments: Map<String, JsonElement> ->
                    val reason = arguments["reason"]?.jsonPrimitive?.content ?: "Natural conclusion"

                    serviceScope.launch {
                        // Allow conversation service to send the function response
                        delay(2500)
                        stopSession()
                    }

                    // Return success response immediately
                    ToolCallResult(
                        isError = false,
                        content = listOf(ToolContent(type = "text", text = "Conversation ended: $reason"))
                    )
                }
            )
        )
        return LocalUiControlToolProvider.buildAll(controlRuntime) + coreTools
    }
}
