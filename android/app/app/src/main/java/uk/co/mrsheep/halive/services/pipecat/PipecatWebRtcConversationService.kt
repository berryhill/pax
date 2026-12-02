package uk.co.mrsheep.halive.services.pipecat

import ai.pipecat.client.PipecatClient
import ai.pipecat.client.PipecatClientOptions
import ai.pipecat.client.PipecatEventCallbacks
import ai.pipecat.client.small_webrtc_transport.IceConfig
import ai.pipecat.client.small_webrtc_transport.IceServer
import ai.pipecat.client.small_webrtc_transport.SmallWebRTCTransport
import ai.pipecat.client.small_webrtc_transport.SmallWebRTCTransportConnectParams
import ai.pipecat.client.types.APIRequest
import ai.pipecat.client.types.BotOutputData
import ai.pipecat.client.types.BotReadyData
import ai.pipecat.client.types.Participant
import ai.pipecat.client.types.SendTextOptions
import ai.pipecat.client.types.Transcript
import ai.pipecat.client.types.TransportState
import ai.pipecat.client.types.Value
import android.content.Context
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.AppLogger
import uk.co.mrsheep.halive.core.DeviceIdentityStore
import uk.co.mrsheep.halive.core.Lane2Settings
import uk.co.mrsheep.halive.core.LaneConfig
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.SecretRedactor
import uk.co.mrsheep.halive.services.ToolExecutor
import uk.co.mrsheep.halive.services.audio.MicrophoneHelper
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import uk.co.mrsheep.halive.services.camera.CameraFacing
import uk.co.mrsheep.halive.services.camera.VideoSource
import uk.co.mrsheep.halive.services.conversation.ConversationService
import uk.co.mrsheep.halive.services.conversation.SessionConnectionState
import uk.co.mrsheep.halive.services.mcp.McpTool
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Isolated Lane 2 (Pipecat Multi-Model) thin Android client implementing [ConversationService]
 * over first-party `ai.pipecat:small-webrtc-transport`.
 *
 * Strictly independent from Lane 1 (`services/geminidirect`):
 * - Streams bidirectional WebRTC audio with hardware AEC/NS and Bluetooth SCO/BLE routing.
 * - Authenticates signaling & fetches server-minted ephemeral Coturn TURN credentials using
 *   Pax v1 Ed25519 request signatures (`X-Pax-*`).
 * - Supports >=1 FPS camera video streaming (native WebRTC video track or `VideoSource` JPEG frames)
 *   and Meta Ray-Ban glasses single-still submission (`/api/v1/sessions/{id}/image`).
 * - Provides bounded outbound buffering (`BoundedOutboundQueue`) and exponential-backoff reconnect.
 */
class PipecatWebRtcConversationService(
    private val context: Context
) : ConversationService {

    private val appContext = context.applicationContext
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val connectMutex = Mutex()
    private val pendingOutbound = BoundedOutboundQueue<PipecatPendingItem>(BoundedOutboundQueue.DEFAULT_MAX_SIZE)

    private var lane2Settings: Lane2Settings = LaneConfig.getLane2Settings(appContext)
    private var systemPrompt: String = ""
    private var fallbackModelName: String = ""
    private var fallbackVoiceName: String = ""
    private var transcriptor: ((String?, String?, Boolean) -> Unit)? = null
    private var onAudioLevel: ((Float) -> Unit)? = null
    private var logger: AppLogger? = null
    private var onConnectionStateChanged: ((SessionConnectionState) -> Unit)? = null

    override fun setConnectionStateListener(listener: ((SessionConnectionState) -> Unit)?) {
        this.onConnectionStateChanged = listener
    }

    private var signalingClient: PipecatSignalingClient? = null
    private var audioRouter: PipecatAudioRouter? = null
    private var transport: SmallWebRTCTransport? = null
    private var client: PipecatClient<SmallWebRTCTransport, SmallWebRTCTransportConnectParams>? = null

    @Volatile
    private var activeSessionId: String? = null

    @Volatile
    private var activeSignalingToken: String? = null

    @Volatile
    private var isConnected = false

    @Volatile
    private var isStopping = false

    private val reconnectInProgress = AtomicBoolean(false)
    private var reconnectJob: Job? = null
    private var videoCaptureJob: Job? = null
    private var activeVideoSource: VideoSource? = null
    private var lastBotText: String = ""

    private fun buildDeviceSigner(): PaxRequestSigner? {
        return runCatching {
            val app = appContext as? HAGeminiApp
            val identity = app?.deviceIdentity ?: DeviceIdentityStore.getOrCreate(appContext)
            PaxRequestSigner(
                deviceId = identity.deviceId,
                seedBytes = identity.seedBytes
            )
        }.getOrNull()
    }

    private fun getOrCreateSignalingClient(): PipecatSignalingClient {
        signalingClient?.let { return it }
        val baseHttp = (appContext as? HAGeminiApp)?.sharedHttpClient ?: okhttp3.OkHttpClient()
        return PipecatSignalingClient(
            sharedHttpClient = baseHttp,
            requestSignerProvider = ::buildDeviceSigner
        ).also { signalingClient = it }
    }

    override suspend fun initialize(
        tools: List<McpTool>,
        systemPrompt: String,
        modelName: String,
        voiceName: String,
        toolExecutor: ToolExecutor,
        transcriptor: ((String?, String?, Boolean) -> Unit)?,
        interruptable: Boolean,
        thinkingLevel: String?,
        onAudioLevel: ((Float) -> Unit)?,
        logger: AppLogger?
    ) {
        this.lane2Settings = LaneConfig.getLane2Settings(appContext)
        require(this.lane2Settings.isConfigured) {
            "Lane 2 Pipecat server URL is not configured. Open Settings -> Conversational Lane to configure it."
        }
        this.systemPrompt = systemPrompt
        this.fallbackModelName = modelName
        this.fallbackVoiceName = voiceName
        this.transcriptor = transcriptor
        this.onAudioLevel = onAudioLevel
        this.logger = logger
        this.isStopping = false

        logEvent(
            toolName = "Lane 2 (Pipecat)",
            parameters = lane2Settings.normalizedServerUrl,
            success = true,
            result = buildString {
                append("Initialized Lane 2 WebRTC thin client")
                if (lane2Settings.providerId.isNotBlank()) append(" · provider=${lane2Settings.providerId}")
                if (lane2Settings.modelName.isNotBlank()) append(" · model=${lane2Settings.modelName}")
                append(" · camera_fps=${lane2Settings.cameraFps}")
            }
        )
    }

    override suspend fun startSession(microphoneHelper: MicrophoneHelper?) {
        // Release handed-over wake-word mic cleanly so WebRTC JavaAudioDeviceModule (hardware AEC)
        // takes exclusive ownership of Android microphone capture.
        if (microphoneHelper != null) {
            runCatching { microphoneHelper.release() }
                .onFailure { Log.w(TAG, "Error releasing handed-over MicrophoneHelper: ${it.message}") }
        }

        isStopping = false
        val router = PipecatAudioRouter(
            context = appContext,
            onNetworkChanged = { transportLabel ->
                logEvent(
                    toolName = "Lane 2 Network",
                    parameters = "Network transition -> $transportLabel",
                    success = true,
                    result = "Active network switched; monitoring WebRTC ICE recovery"
                )
                scheduleReconnectIfNeeded("network switch ($transportLabel)")
            }
        )
        audioRouter = router
        router.start()

        connectInternal(attemptReason = "initial")
    }

    private suspend fun connectInternal(attemptReason: String) = connectMutex.withLock {
        if (isStopping) return@withLock

        val settings = LaneConfig.getLane2Settings(appContext).also { lane2Settings = it }
        val baseUrl = settings.normalizedServerUrl
        require(LaneConfig.isValidServerUrl(baseUrl)) {
            "Invalid Lane 2 Pipecat server URL"
        }

        val http = getOrCreateSignalingClient()

        // 1. Authenticate with /api/v1/ice-config (Ed25519) to obtain ephemeral TURN + signaling token
        val iceResp = http.fetchIceConfig(baseUrl).getOrElse { err ->
            Log.w(TAG, "ICE config endpoint unavailable (${err.message}); falling back to default STUN")
            PipecatIceConfigResponse(
                iceServers = listOf(PipecatIceServerSpec(urls = listOf(DEFAULT_STUN_URL))),
                turnTtlSeconds = 600,
                authRequired = false,
                authenticatedDeviceId = null,
                signalingToken = null,
                signalingTokenExpiresAt = null
            )
        }
        activeSignalingToken = iceResp.signalingToken

        val mergedIceServers = buildMergedIceServers(iceResp.iceServers, settings)
        val iceConfig = IceConfig(iceServers = mergedIceServers)

        // 2. Build session-start offer payload (`request_data` parsed by pax-pipecat-server)
        val requestDataMap = linkedMapOf<String, Value>(
            "camera_fps" to Value.Number(settings.cameraFps.toDouble()),
            "enable_video" to Value.Bool(true)
        )
        if (settings.providerId.isNotBlank()) {
            requestDataMap["provider"] = Value.Str(settings.providerId)
        }
        val chosenModel = settings.modelName.takeIf { it.isNotBlank() }
        if (chosenModel != null) {
            requestDataMap["model"] = Value.Str(chosenModel)
        }
        val chosenVoice = settings.voiceName.takeIf { it.isNotBlank() }
            ?: fallbackVoiceName.takeIf { it.isNotBlank() }
        if (chosenVoice != null) {
            requestDataMap["voice"] = Value.Str(chosenVoice)
        }
        if (systemPrompt.isNotBlank()) {
            requestDataMap["system_instruction"] = Value.Str(systemPrompt)
        }

        val offerHeaders = buildMap {
            iceResp.signalingToken?.takeIf { it.isNotBlank() }?.let { token ->
                put("Authorization", "Bearer $token")
            }
        }
        val apiRequest = APIRequest(
            endpoint = "$baseUrl/api/offer",
            requestData = Value.Object(requestDataMap),
            headers = offerHeaders,
            timeoutMs = OFFER_TIMEOUT_MS
        )

        // Tear down any stale client before opening a fresh WebRTC peer connection
        teardownWebRtcClientOnly()

        val callbacks = createCallbacks(baseUrl)
        val options = PipecatClientOptions(
            callbacks = callbacks,
            enableMic = true,
            enableCam = false
        )
        val webrtcTransport = SmallWebRTCTransport(appContext, iceConfig)
        val pipecatClient = PipecatClient(webrtcTransport, options)
        transport = webrtcTransport
        client = pipecatClient

        val connectParams = SmallWebRTCTransportConnectParams(
            webrtcRequestParams = apiRequest,
            iceConfig = iceConfig
        )

        Log.i(TAG, "Connecting Lane 2 WebRTC ($attemptReason) to $baseUrl with ${mergedIceServers.size} ICE servers")
        pipecatClient.connect(connectParams).await()
        isConnected = true

        // Resolve server session_id for sideband context / image / interrupt calls
        scope.launch {
            activeSessionId = http.fetchLatestActiveSessionId(baseUrl, activeSignalingToken).getOrNull()
            flushPendingOutbound()
        }

        logEvent(
            toolName = "Lane 2 WebRTC",
            parameters = "$attemptReason · ${mergedIceServers.size} ICE servers",
            success = true,
            result = buildString {
                append("Connected to $baseUrl")
                if (!iceResp.authenticatedDeviceId.isNullOrBlank()) {
                    append(" (Ed25519 device=${iceResp.authenticatedDeviceId})")
                }
            }
        )
    }

    private fun createCallbacks(baseUrl: String): PipecatEventCallbacks {
        return object : PipecatEventCallbacks() {
            override fun onConnected() {
                isConnected = true
                Log.i(TAG, "Pipecat WebRTC connected")
                scope.launch {
                    if (activeSessionId.isNullOrBlank()) {
                        activeSessionId = getOrCreateSignalingClient()
                            .fetchLatestActiveSessionId(baseUrl, activeSignalingToken)
                            .getOrNull()
                    }
                    flushPendingOutbound()
                }
            }

            override fun onBotReady(data: BotReadyData) {
                isConnected = true
                Log.i(TAG, "Pipecat bot ready: $data")
                scope.launch {
                    if (activeSessionId.isNullOrBlank()) {
                        activeSessionId = getOrCreateSignalingClient()
                            .fetchLatestActiveSessionId(baseUrl, activeSignalingToken)
                            .getOrNull()
                    }
                    flushPendingOutbound()
                }
            }

            override fun onDisconnected() {
                isConnected = false
                Log.w(TAG, "Pipecat WebRTC disconnected (isStopping=$isStopping)")
                if (!isStopping) {
                    scheduleReconnectIfNeeded("transport disconnected")
                }
            }

            override fun onTransportStateChanged(state: TransportState) {
                Log.d(TAG, "Lane 2 transport state -> $state")
            }

            override fun onBackendError(message: String) {
                val safe = SecretRedactor.redact(message)
                Log.e(TAG, "Lane 2 backend error: $safe")
                logEvent(
                    toolName = "Lane 2 Error",
                    parameters = "Pipecat backend",
                    success = false,
                    result = safe
                )
            }

            override fun onUserAudioLevel(level: Float) {
                onAudioLevel?.invoke(level.coerceIn(0f, 1f))
            }

            override fun onRemoteAudioLevel(level: Float, participant: Participant) {
                onAudioLevel?.invoke(level.coerceIn(0f, 1f))
            }

            override fun onUserTranscript(data: Transcript) {
                val text = data.text.trim()
                if (data.final && text.isNotEmpty()) {
                    transcriptor?.invoke(text, null, false)
                }
            }

            override fun onBotOutput(data: BotOutputData) {
                if (data.willBeSpoken == true || data.willBeSpoken == null) {
                    emitBotTranscript(data.text)
                }
            }

            override fun onUserStartedSpeaking() {
                // WebRTC full-duplex audio + Pipecat VAD handle speech-only barge-in natively.
                Log.d(TAG, "User started speaking (full-duplex barge-in)")
            }

            override fun onBotStartedSpeaking() {
                lastBotText = ""
            }
        }
    }

    private fun emitBotTranscript(raw: String) {
        val text = raw.trim()
        if (text.isEmpty() || text == lastBotText) return
        lastBotText = text
        transcriptor?.invoke(null, text, false)
    }

    private fun scheduleReconnectIfNeeded(reason: String) {
        if (isStopping) return
        if (!reconnectInProgress.compareAndSet(false, true)) return

        reconnectJob?.cancel()
        reconnectJob = scope.launch {
            var lastError: String? = null
            try {
                for (attempt in 1..MAX_RECONNECT_ATTEMPTS) {
                    if (isStopping || isConnected) break
                    onConnectionStateChanged?.invoke(
                        SessionConnectionState.Reconnecting(
                            attempt = attempt,
                            maxAttempts = MAX_RECONNECT_ATTEMPTS,
                            reason = reason
                        )
                    )
                    val backoffMs = RECONNECT_BASE_DELAY_MS * (1L shl (attempt - 1))
                    Log.i(TAG, "Scheduling Lane 2 reconnect attempt $attempt/$MAX_RECONNECT_ATTEMPTS in ${backoffMs}ms ($reason)")
                    delay(backoffMs)
                    if (isStopping || isConnected) break
                    val result = runCatching {
                        connectInternal("reconnect #$attempt ($reason)")
                    }
                    if (result.isSuccess) {
                        Log.i(TAG, "Lane 2 reconnect succeeded on attempt $attempt")
                        onConnectionStateChanged?.invoke(SessionConnectionState.Connected)
                        break
                    } else {
                        val safeErr = SecretRedactor.redact(result.exceptionOrNull()?.message ?: "unknown error")
                        lastError = safeErr
                        Log.w(TAG, "Lane 2 reconnect attempt $attempt failed: $safeErr")
                        logEvent(
                            toolName = "Lane 2 Reconnect",
                            parameters = "Attempt $attempt/$MAX_RECONNECT_ATTEMPTS",
                            success = false,
                            result = safeErr
                        )
                    }
                }
                if (!isStopping && !isConnected) {
                    val detail = lastError ?: "Lost connection to Lane 2 server ($reason)"
                    onConnectionStateChanged?.invoke(SessionConnectionState.Failed(detail))
                }
            } finally {
                reconnectInProgress.set(false)
            }
        }
    }

    override fun yieldMicrophoneHelper(): MicrophoneHelper? = null

    override suspend fun sendText(message: String) {
        val cleaned = message.trim()
        if (cleaned.isEmpty()) return

        if (!isConnected) {
            pendingOutbound.enqueue(PipecatPendingItem.TextMessage(cleaned, isFleetUpdate = false))
            return
        }

        val activeClient = client
        val sentViaDataChannel = if (activeClient != null) {
            val res = runCatching {
                activeClient.sendText(
                    cleaned,
                    SendTextOptions(runImmediately = true, audioResponse = true)
                ).awaitNoThrow()
            }.getOrNull()
            res?.ok == true
        } else {
            false
        }

        if (!sentViaDataChannel) {
            val sid = resolveSessionId()
            if (sid != null) {
                getOrCreateSignalingClient().injectContext(
                    baseUrl = lane2Settings.normalizedServerUrl,
                    sessionId = sid,
                    text = cleaned,
                    role = "user",
                    runLlm = true,
                    signalingToken = activeSignalingToken
                ).getOrThrow()
            } else {
                pendingOutbound.enqueue(PipecatPendingItem.TextMessage(cleaned, isFleetUpdate = false))
            }
        }
    }

    override suspend fun sendFleetUpdate(message: String) {
        val cleaned = message.trim()
        if (cleaned.isEmpty()) return

        if (!isConnected) {
            pendingOutbound.enqueue(PipecatPendingItem.TextMessage(cleaned, isFleetUpdate = true))
            return
        }

        val sid = resolveSessionId()
        if (sid != null) {
            val delivered = getOrCreateSignalingClient().injectContext(
                baseUrl = lane2Settings.normalizedServerUrl,
                sessionId = sid,
                text = cleaned,
                role = "developer",
                runLlm = true,
                signalingToken = activeSignalingToken,
                provenance = mapOf("source" to "android_fleet_update")
            ).getOrDefault(false)
            if (delivered) return
        }

        // Fallback over RTVI DataChannel if session_id was not yet resolved
        val activeClient = client
        if (activeClient != null) {
            val res = runCatching {
                activeClient.sendText(
                    cleaned,
                    SendTextOptions(runImmediately = true, audioResponse = true)
                ).awaitNoThrow()
            }.getOrNull()
            if (res?.ok == true) return
        }

        pendingOutbound.enqueue(PipecatPendingItem.TextMessage(cleaned, isFleetUpdate = true))
    }

    /**
     * Requests speech-only interruption of the primary S2S model without cancelling async background tasks.
     */
    suspend fun interruptSpeech(): Boolean {
        val sid = resolveSessionId() ?: return false
        return getOrCreateSignalingClient()
            .interruptSpeech(
                baseUrl = lane2Settings.normalizedServerUrl,
                sessionId = sid,
                signalingToken = activeSignalingToken
            )
            .getOrDefault(false)
    }

    /**
     * Submits a single still image (e.g., from Ray-Ban Meta glasses capture) to the active
     * Lane 2 session so the primary conversational model can inspect and speak about it.
     */
    suspend fun sendStillImage(
        jpegBytes: ByteArray,
        caption: String? = null,
        captureId: String? = null,
        source: String = "meta_glasses"
    ): Boolean {
        if (jpegBytes.isEmpty()) return false
        if (!isConnected) {
            pendingOutbound.enqueue(
                PipecatPendingItem.StillImage(
                    jpegBytes = jpegBytes.copyOf(),
                    caption = caption,
                    captureId = captureId,
                    source = source
                )
            )
            return false
        }

        val sid = resolveSessionId()
        if (sid == null) {
            pendingOutbound.enqueue(
                PipecatPendingItem.StillImage(
                    jpegBytes = jpegBytes.copyOf(),
                    caption = caption,
                    captureId = captureId,
                    source = source
                )
            )
            return false
        }

        val ok = getOrCreateSignalingClient().sendImage(
            baseUrl = lane2Settings.normalizedServerUrl,
            sessionId = sid,
            jpegBytes = jpegBytes,
            caption = caption,
            runLlm = true,
            mode = "still",
            source = source,
            captureId = captureId,
            signalingToken = activeSignalingToken
        ).getOrDefault(false)

        if (ok) {
            logEvent(
                toolName = "Lane 2 Vision Still",
                parameters = "$source (${(jpegBytes.size / 1024).coerceAtLeast(1)} KB)",
                success = true,
                result = caption?.takeIf { it.isNotBlank() } ?: "Sent still image to Lane 2 Pipecat session"
            )
        }
        return ok
    }

    /**
     * Toggles the native WebRTC camera video track on `SmallWebRTCTransport` when CameraX is not
     * holding the Android camera hardware.
     */
    suspend fun setNativeWebRtcCamera(enabled: Boolean, facing: CameraFacing = CameraFacing.FRONT) {
        val activeClient = client ?: return
        if (enabled) {
            val cams = runCatching { activeClient.getAllCams().awaitNoThrow().valueOrNull }.getOrNull().orEmpty()
            val targetName = if (facing == CameraFacing.FRONT) "front" else "rear"
            val match = cams.firstOrNull { it.name.contains(targetName, ignoreCase = true) }
                ?: cams.firstOrNull()
            if (match != null) {
                runCatching { activeClient.updateCam(match.id).awaitNoThrow() }
            }
        }
        runCatching { activeClient.enableCam(enabled).awaitNoThrow() }
    }

    override fun startVideoCapture(source: VideoSource, onFrameSent: ((ByteArray) -> Unit)?) {
        stopVideoCapture()
        activeVideoSource = source

        val minIntervalMs = (1000L / lane2Settings.cameraFps.coerceIn(1, 15)).coerceAtLeast(66L)
        videoCaptureJob = scope.launch {
            var lastSentMs = 0L
            source.frameFlow.collect { jpegBytes ->
                if (!isActive || isStopping || jpegBytes.isEmpty()) return@collect
                val nowMs = System.currentTimeMillis()
                if (nowMs - lastSentMs < minIntervalMs) return@collect
                lastSentMs = nowMs

                onFrameSent?.invoke(jpegBytes)
                if (!isConnected) return@collect

                val sid = resolveSessionId() ?: return@collect
                getOrCreateSignalingClient().sendImage(
                    baseUrl = lane2Settings.normalizedServerUrl,
                    sessionId = sid,
                    jpegBytes = jpegBytes,
                    caption = null,
                    runLlm = false,
                    mode = "stream",
                    source = source.sourceId,
                    signalingToken = activeSignalingToken
                ).onFailure { err ->
                    Log.w(TAG, "Lane 2 stream frame upload failed: ${err.message}")
                }
            }
        }
    }

    override fun stopVideoCapture() {
        videoCaptureJob?.cancel()
        videoCaptureJob = null
        activeVideoSource = null
        scope.launch {
            runCatching { client?.enableCam(false)?.awaitNoThrow() }
        }
    }

    override fun stopSession() {
        isStopping = true
        isConnected = false
        reconnectJob?.cancel()
        reconnectJob = null
        stopVideoCapture()
        pendingOutbound.clear()
        audioRouter?.stop()
        audioRouter = null
        teardownWebRtcClientOnly()
        activeSessionId = null
        activeSignalingToken = null
    }

    override fun cleanup() {
        stopSession()
        scope.cancel()
    }

    private fun teardownWebRtcClientOnly() {
        val currentClient = client
        client = null
        transport = null
        if (currentClient != null) {
            runCatching { currentClient.disconnect() }
            runCatching { currentClient.release() }
        }
    }

    private suspend fun resolveSessionId(): String? {
        activeSessionId?.takeIf { it.isNotBlank() }?.let { return it }
        val baseUrl = lane2Settings.normalizedServerUrl
        if (!LaneConfig.isValidServerUrl(baseUrl)) return null
        return getOrCreateSignalingClient()
            .fetchLatestActiveSessionId(baseUrl, activeSignalingToken)
            .getOrNull()
            ?.also { activeSessionId = it }
    }

    private suspend fun flushPendingOutbound() {
        if (!isConnected || isStopping) return
        val pending = pendingOutbound.drainAll()
        for (item in pending) {
            when (item) {
                is PipecatPendingItem.TextMessage -> {
                    runCatching {
                        if (item.isFleetUpdate) sendFleetUpdate(item.text) else sendText(item.text)
                    }.onFailure { err ->
                        Log.w(TAG, "Failed flushing buffered text item: ${err.message}")
                    }
                }
                is PipecatPendingItem.StillImage -> {
                    runCatching {
                        sendStillImage(
                            jpegBytes = item.jpegBytes,
                            caption = item.caption,
                            captureId = item.captureId,
                            source = item.source
                        )
                    }.onFailure { err ->
                        Log.w(TAG, "Failed flushing buffered still image: ${err.message}")
                    }
                }
            }
        }
    }

    private fun logEvent(
        toolName: String,
        parameters: String,
        success: Boolean,
        result: String
    ) {
        val ts = SimpleDateFormat("HH:mm:ss", Locale.US).format(Date())
        logger?.addLogEntry(
            LogEntry(
                timestamp = ts,
                toolName = toolName,
                parameters = SecretRedactor.redact(parameters),
                success = success,
                result = SecretRedactor.redact(result)
            )
        )
    }

    companion object {
        private const val TAG = "PipecatWebRtcService"
        private const val DEFAULT_STUN_URL = "stun:stun.l.google.com:19302"
        private const val OFFER_TIMEOUT_MS = 20_000L
        private const val MAX_RECONNECT_ATTEMPTS = 3
        private const val RECONNECT_BASE_DELAY_MS = 1_500L

        internal fun buildMergedIceServers(
            serverIceSpecs: List<PipecatIceServerSpec>,
            settings: Lane2Settings
        ): List<IceServer> {
            val out = mutableListOf<IceServer>()
            for (spec in serverIceSpecs) {
                if (spec.urls.isEmpty()) continue
                out.add(
                    IceServer(
                        urls = spec.urls,
                        username = spec.username,
                        credential = spec.credential
                    )
                )
            }
            if (settings.customIceServerUrl.isNotBlank()) {
                val urls = settings.customIceServerUrl
                    .split(",")
                    .map { it.trim() }
                    .filter { it.isNotEmpty() }
                if (urls.isNotEmpty()) {
                    out.add(
                        IceServer(
                            urls = urls,
                            username = settings.customIceUsername.takeIf { it.isNotBlank() },
                            credential = settings.customIceCredential.takeIf { it.isNotBlank() }
                        )
                    )
                }
            }
            if (out.isEmpty()) {
                out.add(IceServer(urls = listOf(DEFAULT_STUN_URL)))
            }
            return out
        }
    }
}
