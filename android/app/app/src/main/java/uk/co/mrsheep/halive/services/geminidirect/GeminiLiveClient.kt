package uk.co.mrsheep.halive.services.geminidirect

import android.util.Log
import kotlinx.coroutines.*
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.json.Json
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import uk.co.mrsheep.halive.core.AppLogger
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.services.geminidirect.protocol.ServerMessage
import java.nio.charset.Charset
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.TimeUnit

/**
 * WebSocket client for Gemini Live API
 * Manages connection, message serialization/deserialization, and event emission
 */
class GeminiLiveClient(
    private val apiKey: String,
    sharedHttpClient: OkHttpClient,
    private val logger: AppLogger? = null,
    private val scope: CoroutineScope = CoroutineScope(Dispatchers.IO + SupervisorJob())
) : WebSocketListener() {

    companion object {
        private const val TAG = "GeminiLiveClient"
        private const val API_ENDPOINT = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
        private const val MESSAGE_QUEUE_CAPACITY = 512
        private const val CONNECTION_TIMEOUT_MS = 5000L
    }

    private val json = Json {
        encodeDefaults = true
        ignoreUnknownKeys = true
        prettyPrint = false
    }

    // Derive from shared client to reuse connection pool and thread pool.
    // 20s WebSocket PING keepalive detects silent NAT/Wi-Fi/cellular drops promptly.
    private val httpClient = sharedHttpClient.newBuilder()
        .readTimeout(0, TimeUnit.SECONDS) // Infinite for bidirectional WebSocket
        .writeTimeout(0, TimeUnit.SECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    @Volatile
    private var webSocket: WebSocket? = null
    private val messageFlow = MutableSharedFlow<ServerMessage>(
        replay = 0,
        extraBufferCapacity = MESSAGE_QUEUE_CAPACITY,
        onBufferOverflow = BufferOverflow.SUSPEND
    )

    private val timestampFormat = SimpleDateFormat("HH:mm:ss.SSS", Locale.US)

    @Volatile
    private var isConnected = false
    @Volatile
    private var intentionalClose = false
    private val disconnectLock = Any()
    private var lastNotifiedDisconnectWs: WebSocket? = null
    private val connectionMutex = Mutex()

    private fun debugLog(name: String, detail: String, success: Boolean = true) {
        logger?.addLogEntry(LogEntry(
            timestamp = timestampFormat.format(Date()),
            toolName = "WS: $name",
            parameters = "",
            success = success,
            result = detail
        ))
    }

    // Deferred to signal when the WebSocket connection is actually open
    private var connectionDeferred: CompletableDeferred<Boolean>? = null

    /**
     * Expose the message flow for consumers
     */
    fun messages(): Flow<ServerMessage> = messageFlow

    /**
     * Establish WebSocket connection to Gemini Live API.
     *
     * This function initiates the WebSocket connection and waits for the onOpen callback
     * to be called before returning. It will timeout if the connection doesn't establish
     * within CONNECTION_TIMEOUT_MS.
     *
     * @return true if connection succeeded, false if it failed or timed out
     */
    suspend fun connect(): Boolean {
        return connectionMutex.withLock {
            try {
                if (isConnected) {
                    Log.d(TAG, "Already connected")
                    return@withLock true
                }

                Log.d(TAG, "Connecting to Gemini Live API...")
                debugLog("Connect", "Connecting to v1beta endpoint...")
                intentionalClose = false

                // Create a new deferred for this connection attempt
                connectionDeferred = CompletableDeferred()

                val url = "$API_ENDPOINT?key=$apiKey"
                val request = Request.Builder()
                    .url(url)
                    .build()

                // Initiate the WebSocket connection (asynchronous)
                val ws = httpClient.newWebSocket(request, this@GeminiLiveClient)
                webSocket = ws
                Log.d(TAG, "WebSocket connection initiated, waiting for onOpen...")

                // Wait for onOpen() to complete the deferred, or timeout
                val connected = withTimeoutOrNull(CONNECTION_TIMEOUT_MS) {
                    connectionDeferred?.await()
                } ?: false

                if (connected) {
                    Log.d(TAG, "WebSocket connected successfully")
                    debugLog("Connect", "WebSocket connected successfully")
                    isConnected = true
                    true
                } else {
                    Log.e(TAG, "WebSocket connection timed out after ${CONNECTION_TIMEOUT_MS}ms")
                    debugLog("Connect", "WebSocket connection timed out after ${CONNECTION_TIMEOUT_MS}ms", success = false)
                    intentionalClose = true
                    ws.close(1000, "Connection timeout")
                    if (webSocket === ws) webSocket = null
                    isConnected = false
                    false
                }
            } catch (e: Exception) {
                Log.e(TAG, "Connection failed", e)
                intentionalClose = true
                webSocket?.close(1000, "Connection error")
                webSocket = null
                isConnected = false
                false
            } finally {
                connectionDeferred = null
            }
        }
    }

    /**
     * Send a message to the server
     */
    suspend fun send(message: String) {
        withContext(Dispatchers.IO) {
            val ws = webSocket
            if (ws == null || !isConnected) {
                Log.v(TAG, "WebSocket not connected, skipping send")
                return@withContext
            }

            try {
                val enqueued = ws.send(message)
                if (!enqueued) {
                    Log.w(TAG, "WebSocket.send returned false — treating socket as disconnected")
                    notifyUnexpectedDisconnect(ws, -1, "WebSocket send rejected")
                } else {
                    Log.v(TAG, "Sent message: ${message.take(100)}...")
                }
            } catch (e: Exception) {
                Log.e(TAG, "Failed to send message", e)
                notifyUnexpectedDisconnect(ws, -1, e.message ?: "Send exception")
            }
        }
    }

    /**
     * Close the current WebSocket prior to opening a fresh one (keeps client scope alive).
     */
    suspend fun closeForReconnect() {
        withContext(Dispatchers.IO) {
            connectionMutex.withLock {
                intentionalClose = true
                val oldWs = webSocket
                webSocket = null
                isConnected = false
                try {
                    oldWs?.close(1000, "Reconnecting session")
                } catch (e: Exception) {
                    Log.w(TAG, "Error closing old WebSocket during reconnect: ${e.message}")
                }
            }
        }
    }

    /**
     * Close the WebSocket connection
     */
    suspend fun close() {
        withContext(Dispatchers.IO) {
            connectionMutex.withLock {
                try {
                    intentionalClose = true
                    webSocket?.close(1000, "Client closing")
                    webSocket = null
                    isConnected = false
                    Log.d(TAG, "WebSocket closed")
                } catch (e: Exception) {
                    Log.e(TAG, "Error closing WebSocket", e)
                }
            }
        }
    }

    /**
     * Shutdown the client scope and cancel all coroutines.
     * Call this after close() to ensure the scope is cleaned up.
     */
    fun shutdown() {
        scope.cancel()
        Log.d(TAG, "Client scope cancelled")
    }

    /**
     * Check if connected
     */
    fun isConnected(): Boolean = isConnected

    private fun emitCriticalMessage(message: ServerMessage) {
        if (!messageFlow.tryEmit(message)) {
            scope.launch {
                try {
                    messageFlow.emit(message)
                } catch (e: Exception) {
                    Log.w(TAG, "Failed to emit critical ${message.javaClass.simpleName}: ${e.message}")
                }
            }
        }
    }

    private fun notifyUnexpectedDisconnect(ws: WebSocket, code: Int, reason: String) {
        if (ws !== this.webSocket || intentionalClose) return
        synchronized(disconnectLock) {
            if (lastNotifiedDisconnectWs === ws) return
            lastNotifiedDisconnectWs = ws
        }
        isConnected = false
        Log.w(TAG, "WebSocket dropped unexpectedly (code=$code, reason=$reason) — signaling reconnect")
        emitCriticalMessage(ServerMessage.Disconnected(code = code, reason = reason))
    }

    // --- WebSocketListener Implementation ---

    override fun onOpen(webSocket: WebSocket, response: Response) {
        if (webSocket !== this.webSocket) return
        Log.d(TAG, "WebSocket opened")

        // Signal that the connection is ready FIRST (before acquiring mutex)
        // This prevents deadlock with connect() which holds the mutex while waiting
        connectionDeferred?.complete(true)
        super.onOpen(webSocket, response)
    }

    override fun onMessage(webSocket: WebSocket, text: String) {
        if (webSocket !== this.webSocket) return

        // Parse the JSON and deserialize to ServerMessage
        try {
            val message = json.decodeFromString(ServerMessage.serializer(), text)
            // Log non-audio messages to in-app debug (audio content is too noisy)
            when (message) {
                is ServerMessage.Ignored -> return
                is ServerMessage.SessionResumptionUpdate -> { /* frequent handle refresh; emitted silently */ }
                is ServerMessage.GoAway -> {
                    Log.w(TAG, "Server sent GoAway (timeLeft=${message.goAway.timeLeft})")
                    debugLog("GoAway", "Server rotating connection (timeLeft=${message.goAway.timeLeft})")
                }
                is ServerMessage.Disconnected -> return
                is ServerMessage.SetupComplete -> debugLog("Recv", "SetupComplete received")
                is ServerMessage.ToolCall -> debugLog("Recv", "ToolCall: ${text.take(300)}")
                is ServerMessage.ToolCallCancellation -> debugLog("Recv", "ToolCallCancellation")
                is ServerMessage.Content -> {
                    // Only log non-audio content (transcriptions, turn complete, interrupts)
                    val sc = message.serverContent
                    if (sc.turnComplete == true || sc.interrupted == true ||
                        sc.inputTranscription != null || sc.outputTranscription != null) {
                        debugLog("Recv", "Content: turnComplete=${sc.turnComplete} interrupted=${sc.interrupted} " +
                            "inputTranscript=${sc.inputTranscription?.text?.take(50)} " +
                            "outputTranscript=${sc.outputTranscription?.text?.take(50)}")
                    }
                }
            }
            // Guarantee delivery of critical lifecycle control frames even if audio traffic fills the buffer
            if (message is ServerMessage.GoAway || message is ServerMessage.SetupComplete) {
                emitCriticalMessage(message)
            } else if (!messageFlow.tryEmit(message)) {
                Log.w(TAG, "Message flow buffer full, dropping message")
                debugLog("Drop", "Message buffer full - DROPPED ${message.javaClass.simpleName} (audio may skip)", success = false)
            }
        } catch (e: Exception) {
            Log.e(TAG, "Failed to deserialize message", e)
            debugLog("Recv", "FAILED to deserialize: ${e.message}\nRaw JSON: ${text.take(500)}", success = false)
        }
        super.onMessage(webSocket, text)
    }

    override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
        if (webSocket !== this.webSocket) return
        try {
            val str = bytes.string(Charset.defaultCharset())
            val message = json.decodeFromString(ServerMessage.serializer(), str)
            when (message) {
                is ServerMessage.Ignored, is ServerMessage.Disconnected -> return
                is ServerMessage.SessionResumptionUpdate -> { /* frequent handle refresh; avoid logcat spam */ }
                is ServerMessage.GoAway -> {
                    Log.w(TAG, "Server sent GoAway (timeLeft=${message.goAway.timeLeft})")
                    debugLog("GoAway", "Server rotating connection (timeLeft=${message.goAway.timeLeft})")
                }
                is ServerMessage.SetupComplete -> {
                    Log.d(TAG, "Received SetupComplete (binary)")
                    debugLog("Recv", "SetupComplete received")
                }
                is ServerMessage.ToolCall -> {
                    Log.d(TAG, "Received ToolCall (binary)")
                    debugLog("Recv", "ToolCall: ${str.take(300)}")
                }
                is ServerMessage.ToolCallCancellation -> {
                    Log.d(TAG, "Received ToolCallCancellation (binary)")
                    debugLog("Recv", "ToolCallCancellation")
                }
                is ServerMessage.Content -> {
                    Log.v(TAG, "Received binary Content (${bytes.size} bytes)")
                }
            }
            // Guarantee delivery of critical lifecycle control frames even if audio traffic fills the buffer
            if (message is ServerMessage.GoAway || message is ServerMessage.SetupComplete) {
                emitCriticalMessage(message)
            } else if (!messageFlow.tryEmit(message)) {
                Log.w(TAG, "Message flow buffer full, dropping binary message")
                debugLog("Drop", "Message buffer full - DROPPED binary ${message.javaClass.simpleName} (audio may skip)", success = false)
            }
        } catch (e: Exception) {
            Log.e(TAG, "Failed to deserialize message", e)
        }
        super.onMessage(webSocket, bytes)
    }

    override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
        if (webSocket !== this.webSocket) return
        Log.w(TAG, "WebSocket closing: code=$code reason=$reason")
        debugLog("Close", "WebSocket closing: code=$code reason=$reason", success = false)
        // If we're still waiting for connection, mark it as failed
        connectionDeferred?.complete(false)
        try {
            webSocket.close(1000, null)
        } catch (_: Exception) {
        }
        notifyUnexpectedDisconnect(webSocket, code, reason)
        super.onClosing(webSocket, code, reason)
    }

    override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
        if (webSocket !== this.webSocket) return
        Log.w(TAG, "WebSocket closed: code=$code, reason=$reason")
        notifyUnexpectedDisconnect(webSocket, code, reason)
        scope.launch {
            connectionMutex.withLock {
                if (this@GeminiLiveClient.webSocket === webSocket) {
                    isConnected = false
                }
            }
        }
        super.onClosed(webSocket, code, reason)
    }

    override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
        if (webSocket !== this.webSocket) return
        val responseInfo = response?.let {
            "Response code: ${it.code}, message: ${it.message}, body: ${it.body?.string()}"
        } ?: "No response"

        Log.e(TAG, "WebSocket error - $responseInfo", t)
        Log.e(TAG, "Exception details: ${t.javaClass.simpleName}: ${t.message}")
        debugLog("Failure", "WebSocket error: $responseInfo\n${t.javaClass.simpleName}: ${t.message}", success = false)

        // Signal connection failure FIRST (before acquiring mutex)
        // This prevents deadlock with connect() which holds the mutex while waiting
        connectionDeferred?.complete(false)
        notifyUnexpectedDisconnect(webSocket, -1, "${t.javaClass.simpleName}: ${t.message}")

        // Then update isConnected under mutex
        scope.launch {
            connectionMutex.withLock {
                if (this@GeminiLiveClient.webSocket === webSocket) {
                    isConnected = false
                }
            }
        }
    }
}
