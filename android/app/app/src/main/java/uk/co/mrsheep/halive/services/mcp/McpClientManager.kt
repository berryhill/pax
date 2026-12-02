package uk.co.mrsheep.halive.services.mcp

import android.util.Log
import kotlinx.coroutines.*
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.*
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.sse.EventSource
import okhttp3.sse.EventSourceListener
import okhttp3.sse.EventSources
import uk.co.mrsheep.halive.BuildConfig
import uk.co.mrsheep.halive.services.ToolExecutor
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * Minimal contract for a single bridge MCP endpoint so [MultiBridgeMcpManager] can
 * manage live [McpClientManager] instances and be unit-tested on pure JVM with fakes.
 */
interface BridgeMcpEndpoint : ToolExecutor {
    val bridgeId: String
    val bridgeName: String
    val currentSessionId: String
    val serverInstructions: String?
    val isConnected: Boolean
    suspend fun connect(): Boolean
    fun shutdown()
}

class McpClientManager(
    baseUrl: String,
    private val bearerToken: String?,
    sharedHttpClient: OkHttpClient,
    private val incognito: Boolean = false,
    private val onServerNotification: ((String) -> Unit)? = null,
    private val onFleetUpdate: ((FleetUpdateNotification) -> Unit)? = null,
    private val onRoomTurn: ((RoomTurnNotification) -> Unit)? = null,
    private val requestSigner: PaxRequestSigner? = null,
    override val bridgeId: String = "",
    override val bridgeName: String = ""
) : BridgeMcpEndpoint {

    private val baseUrl: String = baseUrl.trim().trimEnd('/')

    private val json = Json {
        encodeDefaults = true
        ignoreUnknownKeys = true
        prettyPrint = false
        isLenient = true
    }

    // Derive from shared client to reuse connection pool and thread pool
    private val client = sharedHttpClient.newBuilder()
        .followRedirects(false)
        .addInterceptor { chain ->
            chain.proceed(
                verifiedFleetRequest(
                    request = chain.request(),
                    origin = this.baseUrl.toHttpUrl(),
                    token = bearerToken,
                    privateMode = incognito,
                    requestSigner = requestSigner
                )
            )
        }
        .readTimeout(0, TimeUnit.SECONDS) // Infinite for SSE
        .build()

    private var eventSource: EventSource? = null
    private var endpoint: String? = null
    private val fallbackSessionId: String = java.util.UUID.randomUUID().toString()
    @Volatile
    private var isInitialized = false
    @Volatile
    override var serverInstructions: String? = null
        private set
    @Volatile
    var serverBridgeId: String? = null
        private set
    @Volatile
    var serverBridgeName: String? = null
        private set

    override val isConnected: Boolean
        get() = isInitialized && isConnectionAlive

    override val currentSessionId: String
        get() {
            val ep = endpoint ?: return fallbackSessionId
            val targetUrl = if (ep.startsWith("http://") || ep.startsWith("https://")) ep else "$baseUrl$ep"
            return try {
                targetUrl.toHttpUrl().queryParameter("session_id")?.takeIf { it.isNotBlank() }
                    ?: fallbackSessionId
            } catch (_: Exception) {
                fallbackSessionId
            }
        }
    private val nextRequestId = AtomicInteger(1)
    private val pendingRequests = ConcurrentHashMap<Int, CompletableDeferred<JsonRpcResponse>>()
    private val lastRoomSeqByRoom = ConcurrentHashMap<String, Int>()

    // Coroutine scope for background processing
    private val scope = CoroutineScope(Dispatchers.IO + SupervisorJob())

    // Connection state tracking
    @Volatile
    private var isConnectionAlive: Boolean = false
    private val reconnectionMutex = Mutex()

    /**
     * Phase 1: Initialize the MCP connection.
     * Opens SSE connection and performs the handshake.
     */
    override suspend fun connect(): Boolean = withContext(Dispatchers.IO) {
        reconnectionMutex.withLock {
            try {
                connectInternal()
            } catch (e: Exception) {
                Log.e(TAG, "Failed to initialize MCP connection: $e", e)
                shutdown()
                throw McpException("Failed to initialize MCP connection: ${e.message}", e)
            }
        }
    }

    /**
     * Internal connect routine. MUST be called while holding reconnectionMutex.
     * Uses postRawMessage directly so it never re-enters reconnectionMutex (no deadlock).
     */
    private suspend fun connectInternal(): Boolean {
        Log.d(TAG, "Connecting to: \"$baseUrl/mcp_server/sse\"")

        // 1. Open SSE connection (authentication headers are attached by verifiedFleetRequest interceptor)
        val requestBuilder = Request.Builder()
            .url("$baseUrl/mcp_server/sse")
            .header("Accept", "text/event-stream")

        val sseListener = McpEventSourceListener()
        eventSource = EventSources.createFactory(client)
            .newEventSource(requestBuilder.build(), sseListener)

        // Wait for connection to open and endpoint event to arrive
        withTimeout(15_000) {
            sseListener.waitForConnection()
            endpoint = sseListener.waitForEndpoint()
        }

        // 2. Send initialize request directly without re-acquiring reconnectionMutex
        val initParams = InitializeParams(
            capabilities = ClientCapabilities(),
            clientInfo = ClientInfo(
                name = "PaxAndroid",
                version = BuildConfig.VERSION_NAME
            )
        )

        val initRequest = JsonRpcRequest(
            id = nextRequestId.getAndIncrement(),
            method = "initialize",
            params = json.encodeToJsonElement(InitializeParams.serializer(), initParams)
        )

        val initResponse = sendAndAwaitResponse(initRequest, allowReconnect = false)
        if (initResponse.error != null) {
            throw McpException("Initialize failed: ${initResponse.error.message}")
        }

        val initResult = json.decodeFromJsonElement(
            InitializeResult.serializer(),
            initResponse.result!!
        )
        if (incognito && !initResult.privateSession) throw McpException("Bridge did not confirm incognito mode")
        serverInstructions = initResult.instructions
        serverBridgeId = initResult.serverInfo.bridge_id
        serverBridgeName = initResult.serverInfo.bridge_name

        Log.d(
            TAG,
            "MCP initialized with server: ${initResult.serverInfo.name} v${initResult.serverInfo.version} " +
                "(instructions=${serverInstructions?.length ?: 0} chars)"
        )

        // 3. Send initialized notification directly
        val initializedNotification = JsonRpcNotification(
            method = "notifications/initialized"
        )
        postRawMessage(json.encodeToString(initializedNotification))

        isInitialized = true
        return true
    }

    /**
     * Fetch tools from the MCP server.
     */
    override suspend fun getTools(): List<McpTool> = withContext(Dispatchers.IO) {
        require(isInitialized) { "Must call connect() first" }

        val request = JsonRpcRequest(
            id = nextRequestId.getAndIncrement(),
            method = "tools/list",
            params = null
        )

        val response = sendAndAwaitResponse(request)

        if (response.error != null) {
            throw McpException("tools/list failed: ${response.error.message}")
        }

        json.decodeFromJsonElement(
            McpToolsListResult.serializer(),
            response.result!!
        ).tools
    }

    /**
     * Execute a tool on the MCP server.
     */
    override suspend fun callTool(
        name: String,
        arguments: Map<String, JsonElement>
    ): ToolCallResult = withContext(Dispatchers.IO) {
        require(isInitialized) { "Must call connect() first" }

        val toolCallParams = ToolCallParams(
            name = name,
            arguments = arguments
        )

        val request = JsonRpcRequest(
            jsonrpc = "2.0",
            id = nextRequestId.getAndIncrement(),
            method = "tools/call",
            params = json.encodeToJsonElement(ToolCallParams.serializer(), toolCallParams)
        )

        val response = sendAndAwaitResponse(request, timeout = 60_000)

        if (response.error != null) {
            throw McpException("tools/call failed: ${response.error.message}")
        }

        json.decodeFromJsonElement(
            ToolCallResult.serializer(),
            response.result!!
        )
    }

    /**
     * Send a JSON-RPC request and suspend until response arrives.
     */
    private suspend fun sendAndAwaitResponse(
        request: JsonRpcRequest,
        timeout: Long = 30_000,
        allowReconnect: Boolean = true
    ): JsonRpcResponse = withTimeout(timeout) {
        val deferred = CompletableDeferred<JsonRpcResponse>()
        pendingRequests[request.id] = deferred

        val message = json.encodeToString(request)
        try {
            if (allowReconnect) {
                sendMessage(message)
            } else {
                postRawMessage(message)
            }
            deferred.await()
        } finally {
            pendingRequests.remove(request.id)
        }
    }

    /**
     * Send a raw message over the MCP HTTP POST endpoint.
     * Reconnects cleanly without re-entering reconnectionMutex.
     */
    private suspend fun sendMessage(message: String) = withContext(Dispatchers.IO) {
        if (!isConnectionAlive) {
            reconnectionMutex.withLock {
                if (!isConnectionAlive) {
                    Log.w(TAG, "SSE connection lost, attempting reconnection...")
                    try {
                        resetConnection()
                        connectInternal()
                        Log.i(TAG, "Auto-reconnection successful")
                    } catch (e: Exception) {
                        Log.e(TAG, "Auto-reconnection failed", e)
                        throw McpException("Failed to reconnect: ${e.message}", e)
                    }
                }
            }
        }

        postRawMessage(message)
    }

    private fun postRawMessage(message: String) {
        val currentEndpoint = endpoint ?: throw McpException("MCP endpoint not initialized")
        try {
            Log.d(TAG, "Sending Fleet request")
            val targetUrl = if (currentEndpoint.startsWith("http://") || currentEndpoint.startsWith("https://")) {
                currentEndpoint
            } else {
                "$baseUrl$currentEndpoint"
            }

            val requestBuilder = Request.Builder()
                .url(targetUrl)
                .header("Content-Type", "application/json")
                .post(message.toRequestBody("application/json".toMediaType()))

            client.newCall(requestBuilder.build()).execute().use { response ->
                if (response.code == 401 || response.code == 403) {
                    Log.w(TAG, "Received 401 Unauthorized from Fleet MCP bridge")
                    isConnectionAlive = false
                    throw McpException("Unauthorized (401) - check your Bearer token")
                }

                if (!response.isSuccessful) {
                    Log.e(TAG, "Failed to send message: ${response.code}")
                    throw McpException("Failed to send message: HTTP ${response.code}")
                }
            }
        } catch (e: Exception) {
            if (e is McpException) throw e
            Log.e(TAG, "Error sending message", e)
            throw McpException("Error sending message: ${e.message}", e)
        }
    }

    private fun resetConnection() {
        isInitialized = false
        isConnectionAlive = false
        eventSource?.cancel()
        eventSource = null
        endpoint = null
        pendingRequests.values.forEach {
            it.completeExceptionally(McpException("Connection reset for reconnection"))
        }
        pendingRequests.clear()
        Log.d(TAG, "MCP connection reset for reconnection")
    }

    override fun shutdown() {
        isInitialized = false
        isConnectionAlive = false
        eventSource?.cancel()
        eventSource = null
        endpoint = null
        pendingRequests.values.forEach {
            it.completeExceptionally(McpException("MCP client shut down"))
        }
        pendingRequests.clear()
        scope.cancel()
        Log.d(TAG, "MCP client shut down")
    }

    private inner class McpEventSourceListener : EventSourceListener() {
        private val connectionEstablished = CompletableDeferred<Unit>()
        private val endpointSet = CompletableDeferred<String>()

        suspend fun waitForConnection() {
            connectionEstablished.await()
        }

        suspend fun waitForEndpoint(): String {
            return endpointSet.await()
        }

        override fun onOpen(eventSource: EventSource, response: Response) {
            Log.d(TAG, "SSE connection opened (HTTP ${response.code})")
            isConnectionAlive = true
            connectionEstablished.complete(Unit)
        }

        override fun onEvent(
            eventSource: EventSource,
            id: String?,
            type: String?,
            data: String
        ) {
            Log.d(TAG, "Received SSE event type=$type id=$id")
            when (type) {
                "endpoint" -> {
                    endpointSet.complete(data.trim())
                    Log.d(TAG, "Endpoint set to ${data.trim()}")
                    return
                }
            }

            scope.launch {
                try {
                    val jsonObject = json.parseToJsonElement(data).jsonObject

                    if (jsonObject.containsKey("id") && (jsonObject.containsKey("result") || jsonObject.containsKey("error"))) {
                        val response = json.decodeFromString<JsonRpcResponse>(data)
                        pendingRequests.remove(response.id)?.complete(response)
                    } else if (jsonObject.containsKey("method")) {
                        handleServerMessage(data)
                    }
                } catch (e: Exception) {
                    Log.w(TAG, "Malformed SSE message ignored")
                }
            }
        }

        override fun onFailure(
            eventSource: EventSource,
            t: Throwable?,
            response: Response?
        ) {
            val detail = response?.let { "HTTP ${it.code} ${it.message}" } ?: (t?.message ?: "SSE connection failed")
            Log.e(TAG, "SSE connection failed: $detail", t)
            isConnectionAlive = false
            val exception = if (response?.code == 401) {
                McpException("Unauthorized (401) - check your Bearer token", t)
            } else {
                McpException(detail, t)
            }
            connectionEstablished.completeExceptionally(exception)
            endpointSet.completeExceptionally(exception)

            pendingRequests.values.forEach {
                it.completeExceptionally(exception)
            }
            pendingRequests.clear()
        }

        override fun onClosed(eventSource: EventSource) {
            Log.d(TAG, "SSE connection closed")
            isConnectionAlive = false

            pendingRequests.values.forEach {
                it.completeExceptionally(McpException("Connection closed, will auto-reconnect on retry"))
            }
            pendingRequests.clear()
        }
    }

    /**
     * Handle server-initiated JSON-RPC notifications (e.g., notifications/fleet_update,
     * notifications/room_turn, notifications/room_event).
     */
    private fun handleServerMessage(data: String) {
        Log.d(TAG, "Received server notification")
        try {
            val obj = json.parseToJsonElement(data).jsonObject
            val method = obj["method"]?.jsonPrimitive?.content ?: return
            when (method) {
                "notifications/fleet_update" -> {
                    val params = obj["params"]?.jsonObject
                    val summary = params?.get("summary")?.jsonPrimitive?.content
                        ?: params?.toString()
                        ?: return
                    val parsedLinks = parseFleetLinks(params?.get("links"))
                    val notifBridgeId = params?.get("bridge_id")?.jsonPrimitive?.content?.takeIf { it.isNotBlank() }
                        ?: serverBridgeId?.takeIf { it.isNotBlank() }
                        ?: bridgeId.takeIf { it.isNotBlank() }
                    val notifBridgeName = params?.get("bridge_name")?.jsonPrimitive?.content?.takeIf { it.isNotBlank() }
                        ?: bridgeName.takeIf { it.isNotBlank() }
                        ?: serverBridgeName?.takeIf { it.isNotBlank() }
                    val notification = FleetUpdateNotification(
                        jobId = params?.get("job_id")?.jsonPrimitive?.content,
                        handle = params?.get("handle")?.jsonPrimitive?.content,
                        agent = params?.get("agent")?.jsonPrimitive?.content,
                        status = params?.get("status")?.jsonPrimitive?.content,
                        title = params?.get("title")?.jsonPrimitive?.content,
                        branch = params?.get("branch")?.jsonPrimitive?.content,
                        conversationId = params?.get("conversation_id")?.jsonPrimitive?.content,
                        summary = summary,
                        links = parsedLinks,
                        bridgeId = notifBridgeId,
                        bridgeName = notifBridgeName
                    )
                    Log.i(
                        TAG,
                        "Fleet update notification: handle=${notification.handle ?: "?"} agent=${notification.agent ?: "?"} status=${notification.status ?: "?"}"
                    )
                    if (onFleetUpdate != null) {
                        onFleetUpdate.invoke(notification)
                    } else {
                        onServerNotification?.invoke(notification.formatForVoice())
                    }
                }
                "notifications/room_turn" -> {
                    val params = obj["params"]?.jsonObject ?: return
                    val roomId = params["room_id"]?.jsonPrimitive?.content ?: return
                    val seq = params["seq"]?.jsonPrimitive?.content?.toIntOrNull() ?: return
                    val prevSeq = lastRoomSeqByRoom[roomId] ?: 0
                    if (seq <= prevSeq) {
                        Log.d(TAG, "Skipping duplicate/stale room turn $roomId #$seq (last=$prevSeq)")
                        return
                    }
                    lastRoomSeqByRoom[roomId] = seq
                    val speaker = params["speaker"]?.jsonPrimitive?.content ?: "agent"
                    val addressee = params["addressee"]?.jsonPrimitive?.content
                    val text = params["text"]?.jsonPrimitive?.content ?: ""
                    val spokenPrompt = params["spoken_prompt"]?.jsonPrimitive?.content
                        ?: "[Room turn #$seq | $speaker]: $text"
                    val notifBridgeId = params["bridge_id"]?.jsonPrimitive?.content?.takeIf { it.isNotBlank() }
                        ?: serverBridgeId?.takeIf { it.isNotBlank() }
                        ?: bridgeId.takeIf { it.isNotBlank() }
                    val notifBridgeName = params["bridge_name"]?.jsonPrimitive?.content?.takeIf { it.isNotBlank() }
                        ?: bridgeName.takeIf { it.isNotBlank() }
                        ?: serverBridgeName?.takeIf { it.isNotBlank() }
                    val notification = RoomTurnNotification(
                        roomId = roomId,
                        seq = seq,
                        speaker = speaker,
                        addressee = addressee,
                        text = text,
                        spokenPrompt = spokenPrompt,
                        bridgeId = notifBridgeId,
                        bridgeName = notifBridgeName
                    )
                    Log.i(TAG, "Room turn notification: $roomId #$seq from $speaker")
                    if (onRoomTurn != null) {
                        onRoomTurn.invoke(notification)
                    } else {
                        onServerNotification?.invoke(spokenPrompt)
                    }
                }
                "notifications/room_event" -> {
                    val params = obj["params"]?.jsonObject ?: return
                    val roomId = params["room_id"]?.jsonPrimitive?.content ?: return
                    val event = params["event"]?.jsonPrimitive?.content ?: return
                    if (event == "ended") {
                        lastRoomSeqByRoom.remove(roomId)
                    }
                    Log.i(TAG, "Room event notification: $roomId ($event)")
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Failed to handle server message: ${e.message}", e)
        }
    }

    companion object {
        private const val TAG = "McpClientManager"
    }
}

data class FleetLink(
    val url: String,
    val label: String = ""
) {
    fun displayLabel(): String {
        val clean = label.trim()
        if (clean.isNotEmpty()) return clean
        return try {
            val uri = java.net.URI(url)
            val host = uri.host?.takeIf { it.isNotBlank() } ?: url
            val path = uri.path?.takeIf { it.isNotBlank() && it != "/" } ?: ""
            val combined = "$host$path"
            if (combined.length > 42) combined.take(39) + "..." else combined
        } catch (_: Exception) {
            if (url.length > 42) url.take(39) + "..." else url
        }
    }
}

internal fun parseFleetLinks(element: JsonElement?): List<FleetLink> {
    val array = runCatching { element?.jsonArray }.getOrNull() ?: return emptyList()
    val seen = linkedSetOf<String>()
    val out = mutableListOf<FleetLink>()
    for (item in array) {
        val obj = runCatching { item.jsonObject }.getOrNull() ?: continue
        val url = obj["url"]?.jsonPrimitive?.content?.trim().orEmpty()
        if (url.isEmpty()) continue
        val lower = url.lowercase()
        if (!lower.startsWith("http://") && !lower.startsWith("https://")) continue
        if (!seen.add(url)) continue
        val label = obj["label"]?.jsonPrimitive?.content?.trim().orEmpty()
        out.add(FleetLink(url = url, label = label))
    }
    return out
}

data class FleetUpdateNotification(
    val jobId: String?,
    val handle: String?,
    val agent: String?,
    val status: String?,
    val title: String?,
    val branch: String?,
    val conversationId: String?,
    val summary: String,
    val links: List<FleetLink> = emptyList(),
    val bridgeId: String? = null,
    val bridgeName: String? = null
) {
    fun displaySummary(): String =
        summary.replace(Regex("""\s*\[Links for tools[^\]]*\]"""), "").trim()

    fun formatForVoice(): String {
        val headerParts = listOfNotNull(
            bridgeName?.takeIf { it.isNotBlank() },
            handle?.takeIf { it.isNotBlank() },
            agent?.takeIf { it.isNotBlank() },
            status?.takeIf { it.isNotBlank() }
        )
        val linksBlock = if (links.isNotEmpty() && !summary.contains("[Links for tools")) {
            val formatted = links.joinToString(" | ") { link ->
                if (link.label.isNotBlank()) "${link.label} -> ${link.url}" else link.url
            }
            " [Links for tools — do not read URLs aloud: $formatted]"
        } else {
            ""
        }
        return if (headerParts.isNotEmpty()) {
            "[Fleet update | ${headerParts.joinToString(" | ")}]: $summary$linksBlock"
        } else {
            "[Fleet update]: $summary$linksBlock"
        }
    }
}

data class RoomTurnNotification(
    val roomId: String,
    val seq: Int,
    val speaker: String,
    val addressee: String?,
    val text: String,
    val spokenPrompt: String,
    val bridgeId: String? = null,
    val bridgeName: String? = null
)

data class VoiceContextTurn(
    val id: String,
    val role: String,
    val text: String,
    val ts: Double
)

internal fun isLoopbackHost(host: String): Boolean {
    val normalized = host.trim().lowercase()
    return normalized == "127.0.0.1" || normalized == "localhost" || normalized == "::1"
}

internal fun verifiedFleetRequest(
    request: Request,
    origin: HttpUrl,
    token: String?,
    privateMode: Boolean,
    requestSigner: PaxRequestSigner? = null
): Request {
    val url = request.url
    val sameOrigin = url.host == origin.host && url.scheme == origin.scheme && url.port == origin.port
    val authOk = requestSigner != null || !token.isNullOrBlank() || isLoopbackHost(origin.host)
    if (!sameOrigin || !authOk) {
        throw java.io.IOException("Verified Fleet credentials and a same-origin endpoint are required")
    }
    val builder = request.newBuilder()
        .header("X-Fleet-Incognito", if (privateMode) "1" else "0")
    if (requestSigner != null) {
        builder.removeHeader("Authorization")
        return requestSigner.sign(builder.build())
    }
    if (!token.isNullOrBlank()) {
        builder.header("Authorization", "Bearer $token")
    } else {
        builder.removeHeader("Authorization")
    }
    return builder.build()
}

internal fun postFleetContextTurns(
    sharedHttpClient: OkHttpClient,
    baseUrl: String,
    bearerToken: String?,
    incognito: Boolean,
    sessionId: String,
    turns: List<VoiceContextTurn>,
    requestSigner: PaxRequestSigner? = null
) {
    if (incognito || turns.isEmpty()) return
    try {
        val normalizedBase = baseUrl.trim().trimEnd('/')
        val origin = normalizedBase.toHttpUrl()
        val turnsArray = org.json.JSONArray()
        for (turn in turns) {
            val trimmed = turn.text.trim()
            if (trimmed.isEmpty()) continue
            turnsArray.put(
                org.json.JSONObject()
                    .put("id", turn.id)
                    .put("role", turn.role)
                    .put("text", trimmed)
                    .put("ts", turn.ts)
            )
        }
        if (turnsArray.length() == 0) return
        val payload = org.json.JSONObject()
            .put("session_id", sessionId)
            .put("turns", turnsArray)
            .toString()
        val rawRequest = Request.Builder()
            .url("$normalizedBase/api/v1/context/turns")
            .header("Content-Type", "application/json")
            .post(payload.toRequestBody("application/json".toMediaType()))
            .build()
        val verified = verifiedFleetRequest(
            request = rawRequest,
            origin = origin,
            token = bearerToken,
            privateMode = false,
            requestSigner = requestSigner
        )
        sharedHttpClient.newBuilder()
            .followRedirects(false)
            .build()
            .newCall(verified)
            .execute()
            .use { response ->
                if (!response.isSuccessful && response.code != 204) {
                    Log.w("McpClientManager", "Context turn sync returned HTTP ${response.code}")
                }
            }
    } catch (e: Exception) {
        Log.w("McpClientManager", "Context turn sync dropped: ${e.message}")
    }
}

class McpException(message: String, cause: Throwable? = null) : Exception(message, cause)
