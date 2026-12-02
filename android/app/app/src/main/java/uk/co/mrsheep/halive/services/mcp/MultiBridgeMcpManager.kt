package uk.co.mrsheep.halive.services.mcp

import android.util.Log
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.services.ToolExecutor
import java.util.concurrent.ConcurrentHashMap

enum class BridgeConnectionState {
    CONNECTING,
    CONNECTED,
    OFFLINE
}

data class BridgeConnectionInfo(
    val bridgeId: String,
    val bridgeName: String,
    val url: String,
    val state: BridgeConnectionState,
    val sessionId: String? = null,
    val error: String? = null
)

data class BridgeSessionTarget(
    val bridge: FleetConfig.PairedBridge,
    val sessionId: String
)

/**
 * Simultaneous multi-bridge MCP aggregator implementing [ToolExecutor] (#60).
 *
 * Connects in parallel to all enabled paired bridges, deduplicates exposed MCP tools,
 * fans out read/discovery calls (`list_agents`, `list_sessions`, `check_status`,
 * `manage_skills(list|search)`, `list_rooms`) with `bridge_id`/`bridge_name` attribution,
 * deterministically routes agent/job/room calls via live routing tables or an explicit
 * `bridge` parameter, merges `serverInstructions`, and supports dynamic hot-attach/detach.
 */
class MultiBridgeMcpManager(
    private val endpointFactory: (FleetConfig.PairedBridge) -> BridgeMcpEndpoint
) : ToolExecutor {

    private data class BridgeSlot(
        val bridge: FleetConfig.PairedBridge,
        val endpoint: BridgeMcpEndpoint,
        @Volatile var state: BridgeConnectionState = BridgeConnectionState.CONNECTING,
        @Volatile var lastError: String? = null,
        @Volatile var tools: List<McpTool> = emptyList()
    )

    private val slots = ConcurrentHashMap<String, BridgeSlot>()

    // Live routing tables
    private val agentOwners = ConcurrentHashMap<String, MutableSet<String>>() // lower(agent/alias) -> set of bridgeIds
    private val sessionOwners = ConcurrentHashMap<String, String>() // job_id or qualified handle -> bridgeId
    private val handleOwners = ConcurrentHashMap<String, MutableSet<String>>() // raw short handle (e.g. "s1") -> set of bridgeIds
    private val roomOwners = ConcurrentHashMap<String, String>() // room_id -> bridgeId
    private val toolOwners = ConcurrentHashMap<String, MutableSet<String>>() // toolName -> set of bridgeIds
    private val browserClientOwners = ConcurrentHashMap<String, String>() // clientId -> bridgeId
    private val bridgesWithBrowsers = ConcurrentHashMap.newKeySet<String>() // bridgeIds with >=1 connected browser extension

    private val _connectionStates = MutableStateFlow<List<BridgeConnectionInfo>>(emptyList())
    val connectionStates: StateFlow<List<BridgeConnectionInfo>> = _connectionStates.asStateFlow()

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
    }

    /**
     * Connects to all provided enabled bridges in parallel.
     * Succeeds even if some (or temporarily all) bridges are offline — offline bridges are
     * recorded as [BridgeConnectionState.OFFLINE] while online bridges remain usable.
     */
    suspend fun connectAll(bridges: List<FleetConfig.PairedBridge>): List<BridgeConnectionInfo> = coroutineScope {
        val jobs = bridges.map { bridge ->
            async { attachBridge(bridge) }
        }
        jobs.awaitAll()
        refreshConnectionStates()
    }

    /**
     * Dynamically attaches and connects a single bridge (e.g. newly paired or enabled mid-call).
     */
    suspend fun attachBridge(bridge: FleetConfig.PairedBridge): BridgeConnectionInfo {
        val existing = slots[bridge.bridgeId]
        if (existing != null && existing.state == BridgeConnectionState.CONNECTED && existing.endpoint.isConnected && existing.bridge.url == bridge.url) {
            return BridgeConnectionInfo(
                bridgeId = bridge.bridgeId,
                bridgeName = bridge.name.ifBlank { bridge.bridgeId },
                url = bridge.url,
                state = BridgeConnectionState.CONNECTED,
                sessionId = existing.endpoint.currentSessionId
            )
        }
        existing?.endpoint?.shutdown()

        val endpoint = endpointFactory(bridge)
        val slot = BridgeSlot(bridge = bridge, endpoint = endpoint, state = BridgeConnectionState.CONNECTING)
        slots[bridge.bridgeId] = slot
        refreshConnectionStates()

        try {
            endpoint.connect()
            slot.state = BridgeConnectionState.CONNECTED
            slot.lastError = null
            // Best-effort tool discovery and agent routing warm-up
            runCatching {
                val tools = endpoint.getTools()
                slot.tools = tools
                for (tool in tools) {
                    toolOwners.computeIfAbsent(tool.name) { ConcurrentHashMap.newKeySet() }.add(bridge.bridgeId)
                }
            }
        } catch (e: Exception) {
            runCatching { Log.w(TAG, "Bridge ${bridge.name} (${bridge.bridgeId}) offline during connect: ${e.message}") }
            slot.state = BridgeConnectionState.OFFLINE
            slot.lastError = e.message ?: "Connection failed"
        }

        refreshConnectionStates()
        return BridgeConnectionInfo(
            bridgeId = bridge.bridgeId,
            bridgeName = bridge.name.ifBlank { bridge.bridgeId },
            url = bridge.url,
            state = slot.state,
            sessionId = if (slot.state == BridgeConnectionState.CONNECTED) endpoint.currentSessionId else null,
            error = slot.lastError
        )
    }

    /**
     * Detaches and shuts down a bridge by [bridgeId].
     */
    fun detachBridge(bridgeId: String) {
        val removed = slots.remove(bridgeId) ?: return
        removed.endpoint.shutdown()
        // Prune routing entries owned by this bridge
        agentOwners.values.forEach { it.remove(bridgeId) }
        handleOwners.values.forEach { it.remove(bridgeId) }
        toolOwners.values.forEach { it.remove(bridgeId) }
        sessionOwners.entries.removeIf { it.value == bridgeId }
        roomOwners.entries.removeIf { it.value == bridgeId }
        browserClientOwners.entries.removeIf { it.value == bridgeId }
        bridgesWithBrowsers.remove(bridgeId)
        refreshConnectionStates()
    }

    /**
     * Synchronizes active bridge connections to match [enabledBridges]:
     * detaches disabled/removed bridges and hot-attaches newly enabled/paired bridges.
     */
    suspend fun syncBridges(enabledBridges: List<FleetConfig.PairedBridge>): List<BridgeConnectionInfo> = coroutineScope {
        val desiredIds = enabledBridges.map { it.bridgeId }.toSet()
        for (existingId in slots.keys.toList()) {
            if (existingId !in desiredIds) {
                detachBridge(existingId)
            }
        }
        val toAttach = enabledBridges.filter { bridge ->
            val current = slots[bridge.bridgeId]
            current == null || current.state != BridgeConnectionState.CONNECTED || !current.endpoint.isConnected || current.bridge.url != bridge.url
        }
        toAttach.map { bridge -> async { attachBridge(bridge) } }.awaitAll()
        refreshConnectionStates()
    }

    fun connectedBridgeInfos(): List<BridgeConnectionInfo> =
        _connectionStates.value.filter { it.state == BridgeConnectionState.CONNECTED }

    fun connectedSessionTargets(): List<BridgeSessionTarget> =
        connectedSlots().map { slot ->
            BridgeSessionTarget(bridge = slot.bridge, sessionId = slot.endpoint.currentSessionId)
        }

    /**
     * Combines `serverInstructions` from all connected bridges into a clearly sectioned
     * multi-machine briefing for Gemini Live.
     */
    fun mergedServerInstructions(): String? {
        val connected = connectedSlots()
        if (connected.isEmpty()) return null
        if (connected.size == 1) {
            return connected.first().endpoint.serverInstructions
        }
        val sb = StringBuilder()
        sb.append("## Multi-Bridge Fleet Mode (").append(connected.size).append(" bridges connected simultaneously)\n")
        sb.append("You are connected directly to multiple machines at once: ")
        sb.append(connected.joinToString(", ") { "${it.displayName()} (bridge_id=${it.bridge.bridgeId})" })
        sb.append(".\n")
        sb.append("- Tools like `list_agents`, `list_sessions`, `check_status`, `browser_status`, `check_bridge_updates`, and `manage_skills(list|search)` automatically fan out across all connected bridges.\n")
        sb.append("- When dispatching a task or targeting an agent/browser on a specific machine (or if the same agent name exists on multiple machines), pass the optional `bridge` parameter (machine name or bridge_id).\n\n")
        for (slot in connected) {
            val inst = slot.endpoint.serverInstructions?.trim().orEmpty()
            if (inst.isNotEmpty()) {
                sb.append("=== Bridge: ").append(slot.displayName())
                    .append(" (").append(slot.bridge.bridgeId).append(") ===\n")
                sb.append(inst).append("\n\n")
            }
        }
        return sb.toString().trim().takeIf { it.isNotEmpty() }
    }

    override suspend fun getTools(): List<McpTool> = coroutineScope {
        val connected = connectedSlots()
        if (connected.isEmpty()) return@coroutineScope emptyList()

        // Fetch tools in parallel from all connected bridges
        val fetched = connected.map { slot ->
            async {
                val tools = runCatching { slot.endpoint.getTools() }.getOrElse { slot.tools }
                slot.tools = tools
                for (t in tools) {
                    toolOwners.computeIfAbsent(t.name) { ConcurrentHashMap.newKeySet() }.add(slot.bridge.bridgeId)
                }
                slot to tools
            }
        }.awaitAll()

        // Warm up agent routing table in best-effort parallel fan-out so dispatch_task can route immediately
        if (connected.size > 1) {
            runCatching { fanOutListAgents(connected, emptyMap()) }
        }

        // Deduplicate by tool name and inject optional `bridge` targeting param where useful
        val seen = LinkedHashMap<String, McpTool>()
        for ((_, tools) in fetched) {
            for (tool in tools) {
                if (!seen.containsKey(tool.name)) {
                    seen[tool.name] = maybeInjectBridgeParam(tool)
                }
            }
        }
        seen.values.toList()
    }

    override suspend fun callTool(
        name: String,
        arguments: Map<String, JsonElement>
    ): ToolCallResult {
        val connected = connectedSlots()
        if (connected.isEmpty()) {
            return errResult("No fleet bridges are currently connected. Check your Paired Machines in Settings.")
        }

        val explicitBridgeQuery = arguments.str("bridge")
        val forwardedArgs = if (arguments.containsKey("bridge")) {
            arguments.filterKeys { it != "bridge" }
        } else {
            arguments
        }

        // Intercept multi-bridge update fan-out / bridge="all" routing before single-slot resolution
        if (name == "check_bridge_updates" && (explicitBridgeQuery == null || explicitBridgeQuery.equals("all", ignoreCase = true))) {
            return fanOutCheckBridgeUpdates(connected, forwardedArgs)
        }
        if (name == "update_bridge" && explicitBridgeQuery.equals("all", ignoreCase = true)) {
            return updateAllOutdatedBridges(connected, forwardedArgs)
        }

        // If an explicit bridge target was requested, resolve it first
        if (explicitBridgeQuery != null) {
            val targetSlot = resolveSlotByQuery(connected, explicitBridgeQuery)
                ?: return errResult(
                    "Bridge '$explicitBridgeQuery' is not connected. Connected bridges: " +
                        connected.joinToString(", ") { "${it.displayName()} (${it.bridge.bridgeId})" }
                )
            val result = executeOnSlot(targetSlot, name, forwardedArgs)
            recordRoutingMetadata(name, targetSlot, result)
            return result
        }

        return when (name) {
            "list_agents" -> fanOutListAgents(connected, forwardedArgs)
            "list_sessions" -> fanOutListSessions(connected, forwardedArgs)
            "list_rooms" -> fanOutListRooms(connected, forwardedArgs)
            "check_status" -> routeOrFanOutCheckStatus(connected, forwardedArgs)
            "manage_skills" -> routeOrFanOutManageSkills(connected, forwardedArgs)
            "dispatch_task" -> routeDispatchTask(connected, forwardedArgs)
            "cancel_job" -> routeBySessionOrJobId(connected, name, forwardedArgs)
            "create_room" -> {
                val target = resolveRoomCreateTarget(connected, forwardedArgs)
                    ?: return errResult("Ambiguous room participants across multiple bridges; specify the 'bridge' parameter.")
                val res = executeOnSlot(target, name, forwardedArgs)
                recordRoutingMetadata(name, target, res)
                res
            }
            "send_room_turn", "interrupt_room", "end_room", "get_room_turns" -> {
                routeByRoomId(connected, name, forwardedArgs)
            }
            "browser_status" -> fanOutBrowserStatus(connected, forwardedArgs)
            "browser_inspect", "browser_command" -> routeBrowserTool(connected, name, forwardedArgs)
            "check_bridge_updates" -> fanOutCheckBridgeUpdates(connected, forwardedArgs)
            "update_bridge" -> routeUpdateBridge(connected, forwardedArgs)
            else -> routeGenericTool(connected, name, forwardedArgs)
        }
    }

    fun shutdown() {
        for (slot in slots.values) {
            runCatching { slot.endpoint.shutdown() }
        }
        slots.clear()
        agentOwners.clear()
        sessionOwners.clear()
        handleOwners.clear()
        roomOwners.clear()
        toolOwners.clear()
        browserClientOwners.clear()
        bridgesWithBrowsers.clear()
        _connectionStates.value = emptyList()
    }

    // ==================== Fan-Out Read Tools ====================

    private suspend fun fanOutListAgents(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult = coroutineScope {
        val perBridge = connected.map { slot ->
            async { slot to runCatching { slot.endpoint.callTool("list_agents", args) } }
        }.awaitAll()

        val mergedAgents = mutableListOf<JsonObject>()
        val errors = mutableListOf<String>()

        for ((slot, res) in perBridge) {
            val toolRes = res.getOrNull()
            if (toolRes == null || toolRes.isError == true) {
                errors.add("${slot.displayName()}: ${res.exceptionOrNull()?.message ?: extractText(toolRes)}")
                continue
            }
            val parsed = parseFirstJsonObject(toolRes)
            val agentsArr = (parsed?.get("agents") as? JsonArray) ?: continue
            for (elem in agentsArr) {
                val obj = elem as? JsonObject ?: continue
                val agentName = obj.str("name")
                if (!agentName.isNullOrBlank()) {
                    agentOwners.computeIfAbsent(agentName.lowercase()) { ConcurrentHashMap.newKeySet() }
                        .add(slot.bridge.bridgeId)
                }
                (obj["aliases"] as? JsonArray)?.forEach { aliasElem ->
                    val alias = aliasElem.jsonPrimitive.contentOrNull?.trim()?.lowercase()
                    if (!alias.isNullOrBlank()) {
                        agentOwners.computeIfAbsent(alias) { ConcurrentHashMap.newKeySet() }
                            .add(slot.bridge.bridgeId)
                    }
                }
                mergedAgents.add(attachBridgeAttribution(obj, slot))
            }
        }

        val payload = buildJsonObject {
            put("bridge_count", connected.size)
            put("agents", JsonArray(mergedAgents))
            if (errors.isNotEmpty()) {
                put("bridge_errors", buildJsonArray { errors.forEach { add(JsonPrimitive(it)) } })
            }
        }
        okResult(payload.toString())
    }

    private suspend fun fanOutListSessions(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult = coroutineScope {
        val perBridge = connected.map { slot ->
            async { slot to runCatching { slot.endpoint.callTool("list_sessions", args) } }
        }.awaitAll()

        val rawEntries = mutableListOf<Pair<BridgeSlot, JsonObject>>()
        val handleCounts = mutableMapOf<String, Int>()
        val errors = mutableListOf<String>()

        for ((slot, res) in perBridge) {
            val toolRes = res.getOrNull()
            if (toolRes == null || toolRes.isError == true) {
                errors.add("${slot.displayName()}: ${res.exceptionOrNull()?.message ?: extractText(toolRes)}")
                continue
            }
            val parsed = parseFirstJsonObject(toolRes)
            val arr = (parsed?.get("sessions") as? JsonArray)
                ?: (parsed?.get("jobs") as? JsonArray)
                ?: continue
            for (elem in arr) {
                val obj = elem as? JsonObject ?: continue
                rawEntries.add(slot to obj)
                val jobId = obj.str("job_id") ?: obj.str("id")
                if (!jobId.isNullOrBlank()) {
                    sessionOwners[jobId] = slot.bridge.bridgeId
                }
                val handle = obj.str("handle")
                if (!handle.isNullOrBlank()) {
                    val key = handle.lowercase()
                    handleCounts[key] = (handleCounts[key] ?: 0) + 1
                    handleOwners.computeIfAbsent(key) { ConcurrentHashMap.newKeySet() }
                        .add(slot.bridge.bridgeId)
                    sessionOwners["${slot.displayName().lowercase()}:$key"] = slot.bridge.bridgeId
                }
            }
        }

        val mergedSessions = rawEntries.map { (slot, obj) ->
            val handle = obj.str("handle")
            val collided = handle != null && (handleCounts[handle.lowercase()] ?: 0) > 1
            buildJsonObject {
                for ((k, v) in obj) put(k, v)
                put("bridge_id", slot.bridge.bridgeId)
                put("bridge_name", slot.displayName())
                if (collided && handle != null) {
                    put("qualified_handle", "${slot.displayName()}:$handle")
                }
            }
        }

        val payload = buildJsonObject {
            put("bridge_count", connected.size)
            put("sessions", JsonArray(mergedSessions))
            if (errors.isNotEmpty()) {
                put("bridge_errors", buildJsonArray { errors.forEach { add(JsonPrimitive(it)) } })
            }
        }
        okResult(payload.toString())
    }

    private suspend fun fanOutListRooms(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult = coroutineScope {
        val perBridge = connected.map { slot ->
            async { slot to runCatching { slot.endpoint.callTool("list_rooms", args) } }
        }.awaitAll()

        val mergedRooms = mutableListOf<JsonObject>()
        val errors = mutableListOf<String>()

        for ((slot, res) in perBridge) {
            val toolRes = res.getOrNull()
            if (toolRes == null || toolRes.isError == true) {
                errors.add("${slot.displayName()}: ${res.exceptionOrNull()?.message ?: extractText(toolRes)}")
                continue
            }
            val parsed = parseFirstJsonObject(toolRes)
            val arr = (parsed?.get("rooms") as? JsonArray) ?: continue
            for (elem in arr) {
                val obj = elem as? JsonObject ?: continue
                val roomId = obj.str("room_id") ?: obj.str("id")
                if (!roomId.isNullOrBlank()) {
                    roomOwners[roomId] = slot.bridge.bridgeId
                }
                mergedRooms.add(attachBridgeAttribution(obj, slot))
            }
        }

        val payload = buildJsonObject {
            put("bridge_count", connected.size)
            put("rooms", JsonArray(mergedRooms))
            if (errors.isNotEmpty()) {
                put("bridge_errors", buildJsonArray { errors.forEach { add(JsonPrimitive(it)) } })
            }
        }
        okResult(payload.toString())
    }

    private suspend fun routeOrFanOutCheckStatus(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult = coroutineScope {
        val jobOrHandle = args.str("job_id") ?: args.str("handle") ?: args.str("session_id")
        if (jobOrHandle != null) {
            val resolved = resolveSlotByJobOrHandle(connected, jobOrHandle)
            if (resolved != null) {
                val cleanArgs = stripQualifiedHandlePrefix(args, resolved)
                val res = executeOnSlot(resolved, "check_status", cleanArgs)
                recordRoutingMetadata("check_status", resolved, res)
                return@coroutineScope res
            }
        }

        // Fan out check_status across all connected bridges
        val perBridge = connected.map { slot ->
            async { slot to runCatching { slot.endpoint.callTool("check_status", args) } }
        }.awaitAll()

        // If looking for a specific job/handle, return the first non-error hit
        if (jobOrHandle != null) {
            val hit = perBridge.firstOrNull { (_, r) ->
                val tr = r.getOrNull()
                tr != null && tr.isError != true && !extractText(tr).contains("not found", ignoreCase = true)
            }
            if (hit != null) {
                val (slot, res) = hit
                val tr = res.getOrThrow()
                recordRoutingMetadata("check_status", slot, tr)
                return@coroutineScope decorateResultWithBridge(tr, slot)
            }
        }

        // Otherwise merge all bridge status payloads
        val results = buildJsonArray {
            for ((slot, res) in perBridge) {
                val tr = res.getOrNull()
                val parsed = if (tr != null) parseFirstJsonObject(tr) else null
                add(
                    buildJsonObject {
                        put("bridge_id", slot.bridge.bridgeId)
                        put("bridge_name", slot.displayName())
                        if (parsed != null) {
                            for ((k, v) in parsed) put(k, v)
                        } else if (tr != null) {
                            put("text", extractText(tr))
                        } else {
                            put("error", res.exceptionOrNull()?.message ?: "offline")
                        }
                    }
                )
            }
        }
        okResult(buildJsonObject { put("bridge_count", connected.size); put("bridges", results) }.toString())
    }

    private suspend fun routeOrFanOutManageSkills(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult = coroutineScope {
        val action = args.str("action")?.lowercase() ?: "list"
        if (action == "list" || action == "search") {
            val perBridge = connected.map { slot ->
                async { slot to runCatching { slot.endpoint.callTool("manage_skills", args) } }
            }.awaitAll()

            val mergedSkills = mutableListOf<JsonObject>()
            for ((slot, res) in perBridge) {
                val tr = res.getOrNull() ?: continue
                if (tr.isError == true) continue
                val parsed = parseFirstJsonObject(tr) ?: continue
                val arr = (parsed["skills"] as? JsonArray) ?: (parsed["items"] as? JsonArray) ?: continue
                for (elem in arr) {
                    val obj = elem as? JsonObject ?: continue
                    mergedSkills.add(attachBridgeAttribution(obj, slot))
                }
            }
            return@coroutineScope okResult(
                buildJsonObject {
                    put("bridge_count", connected.size)
                    put("skills", JsonArray(mergedSkills))
                }.toString()
            )
        }

        // For get/load/activate, try connected bridges until one succeeds
        for (slot in connected) {
            val res = runCatching { slot.endpoint.callTool("manage_skills", args) }.getOrNull()
            if (res != null && res.isError != true) {
                return@coroutineScope decorateResultWithBridge(res, slot)
            }
        }
        executeOnSlot(connected.first(), "manage_skills", args)
    }

    // ==================== Bridge Update Fan-Out & Routing ====================

    private suspend fun fanOutCheckBridgeUpdates(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult = coroutineScope {
        val perBridge = connected.map { slot ->
            async { slot to runCatching { slot.endpoint.callTool("check_bridge_updates", args) } }
        }.awaitAll()

        val bridgesArr = mutableListOf<JsonObject>()
        val errors = mutableListOf<String>()
        var outdatedCount = 0

        for ((slot, res) in perBridge) {
            val toolRes = res.getOrNull()
            if (toolRes == null || toolRes.isError == true) {
                val msg = res.exceptionOrNull()?.message ?: extractText(toolRes)
                errors.add("${slot.displayName()}: $msg")
                bridgesArr.add(
                    buildJsonObject {
                        put("bridge_id", slot.bridge.bridgeId)
                        put("bridge_name", slot.displayName())
                        put("error", msg)
                    }
                )
                continue
            }
            val parsed = parseFirstJsonObject(toolRes)
            if (parsed != null) {
                if ((parsed["update_available"] as? JsonPrimitive)?.booleanOrNull == true) {
                    outdatedCount += 1
                }
                bridgesArr.add(attachBridgeAttribution(parsed, slot))
            } else {
                bridgesArr.add(
                    buildJsonObject {
                        put("bridge_id", slot.bridge.bridgeId)
                        put("bridge_name", slot.displayName())
                        put("text", extractText(toolRes))
                    }
                )
            }
        }

        val payload = buildJsonObject {
            put("bridge_count", connected.size)
            put("outdated_count", outdatedCount)
            put("any_update_available", outdatedCount > 0)
            put("bridges", JsonArray(bridgesArr))
            if (errors.isNotEmpty()) {
                put("bridge_errors", buildJsonArray { errors.forEach { add(JsonPrimitive(it)) } })
            }
        }
        okResult(payload.toString())
    }

    private suspend fun routeUpdateBridge(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult {
        if (connected.size == 1) {
            return executeOnSlot(connected.first(), "update_bridge", args)
        }
        val names = connected.joinToString(", ") { it.displayName() }
        return errResult(
            "Multiple bridges are connected ($names). Specify the 'bridge' parameter with a machine name, " +
                "bridge_id, or 'all' to update all outdated bridges sequentially."
        )
    }

    private suspend fun updateAllOutdatedBridges(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult = coroutineScope {
        val explicitTarget = args.str("target")
        val confirmed = (args["confirmed"] as? JsonPrimitive)?.booleanOrNull == true

        // Check update status in parallel so only outdated bridges are updated sequentially
        val checkArgs = mapOf("refresh" to JsonPrimitive(true))
        val checks = connected.map { slot ->
            async { slot to runCatching { slot.endpoint.callTool("check_bridge_updates", checkArgs) } }
        }.awaitAll()

        val outdatedSlots = mutableListOf<Pair<BridgeSlot, JsonObject?>>()
        val skippedUpToDate = mutableListOf<JsonObject>()
        val checkErrors = mutableListOf<String>()

        for ((slot, res) in checks) {
            val tr = res.getOrNull()
            if (tr == null || tr.isError == true) {
                checkErrors.add("${slot.displayName()}: ${res.exceptionOrNull()?.message ?: extractText(tr)}")
                continue
            }
            val parsed = parseFirstJsonObject(tr)
            val needsUpdate = explicitTarget != null ||
                (parsed?.get("update_available") as? JsonPrimitive)?.booleanOrNull == true ||
                (parsed?.get("extensions_stale") as? JsonPrimitive)?.booleanOrNull == true
            if (needsUpdate) {
                outdatedSlots.add(slot to parsed)
            } else {
                skippedUpToDate.add(
                    buildJsonObject {
                        put("bridge_id", slot.bridge.bridgeId)
                        put("bridge_name", slot.displayName())
                        put("status", "up_to_date")
                        parsed?.str("current_version")?.let { put("current_version", it) }
                        parsed?.str("current_sha")?.let { put("current_sha", it) }
                    }
                )
            }
        }

        if (outdatedSlots.isEmpty()) {
            val payload = buildJsonObject {
                put("bridge_count", connected.size)
                put("updated_count", 0)
                put("status", "up_to_date")
                put("skipped", JsonArray(skippedUpToDate))
                if (checkErrors.isNotEmpty()) {
                    put("bridge_errors", buildJsonArray { checkErrors.forEach { add(JsonPrimitive(it)) } })
                }
            }
            return@coroutineScope okResult(payload.toString())
        }

        if (!confirmed) {
            val pending = outdatedSlots.map { (slot, parsed) ->
                buildJsonObject {
                    put("bridge_id", slot.bridge.bridgeId)
                    put("bridge_name", slot.displayName())
                    parsed?.str("current_version")?.let { put("current_version", it) }
                    parsed?.str("latest_version")?.let { put("latest_version", it) }
                    parsed?.str("current_sha")?.let { put("current_sha", it) }
                    parsed?.str("latest_sha")?.let { put("latest_sha", it) }
                    parsed?.get("blocking_reasons")?.let { put("blocking_reasons", it) }
                }
            }
            val payload = buildJsonObject {
                put("applied", false)
                put("confirmation_required", true)
                put("target_bridges", JsonArray(pending))
                put("skipped", JsonArray(skippedUpToDate))
                put(
                    "message",
                    "Updating ${outdatedSlots.size} bridge(s) (${outdatedSlots.joinToString(", ") { it.first.displayName() }}) " +
                        "requires explicit confirmation (confirmed=true)."
                )
            }
            return@coroutineScope okResult(payload.toString())
        }

        // Apply sequentially across outdated bridges so we never drop all bridges simultaneously
        val results = mutableListOf<JsonObject>()
        var updatedCount = 0
        for ((slot, _) in outdatedSlots) {
            val res = executeOnSlot(slot, "update_bridge", args)
            val parsed = parseFirstJsonObject(res)
            if (parsed != null) {
                if ((parsed["applied"] as? JsonPrimitive)?.booleanOrNull == true) {
                    updatedCount += 1
                }
                results.add(
                    if (parsed.containsKey("bridge_id")) parsed else attachBridgeAttribution(parsed, slot)
                )
            } else {
                results.add(
                    buildJsonObject {
                        put("bridge_id", slot.bridge.bridgeId)
                        put("bridge_name", slot.displayName())
                        put("is_error", res.isError == true)
                        put("text", extractText(res))
                    }
                )
            }
        }

        val payload = buildJsonObject {
            put("bridge_count", connected.size)
            put("updated_count", updatedCount)
            put("results", JsonArray(results))
            put("skipped", JsonArray(skippedUpToDate))
            if (checkErrors.isNotEmpty()) {
                put("bridge_errors", buildJsonArray { checkErrors.forEach { add(JsonPrimitive(it)) } })
            }
        }
        okResult(payload.toString())
    }

    // ==================== Browser Extension Fan-Out & Routing ====================

    private suspend fun fanOutBrowserStatus(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult = coroutineScope {
        if (connected.size == 1) {
            val slot = connected.first()
            val res = executeOnSlot(slot, "browser_status", args)
            recordBrowserStatusFromResult(slot, res)
            return@coroutineScope res
        }

        val requestedClientId = args.str("client_id") ?: args.str("clientId")
        if (requestedClientId != null) {
            val ownerId = browserClientOwners[requestedClientId]
            val target = connected.firstOrNull { it.bridge.bridgeId == ownerId }
            if (target != null) {
                val res = executeOnSlot(target, "browser_status", args)
                recordBrowserStatusFromResult(target, res)
                return@coroutineScope res
            }
        }

        val perBridge = connected.map { slot ->
            async { slot to runCatching { slot.endpoint.callTool("browser_status", args) } }
        }.awaitAll()

        val mergedClients = mutableListOf<JsonObject>()
        val mergedTabs = mutableListOf<JsonObject>()
        var hasTabs = false
        val errors = mutableListOf<String>()

        for ((slot, res) in perBridge) {
            val toolRes = res.getOrNull()
            if (toolRes == null || toolRes.isError == true) {
                errors.add("${slot.displayName()}: ${res.exceptionOrNull()?.message ?: extractText(toolRes)}")
                continue
            }
            val parsed = parseFirstJsonObject(toolRes) ?: continue
            val clientsArr = parsed["clients"] as? JsonArray
            val foundClientIds = mutableListOf<String>()
            if (clientsArr != null) {
                for (elem in clientsArr) {
                    val obj = elem as? JsonObject ?: continue
                    val cid = obj.str("clientId") ?: obj.str("client_id")
                    if (!cid.isNullOrBlank()) {
                        browserClientOwners[cid] = slot.bridge.bridgeId
                        foundClientIds.add(cid)
                    }
                    mergedClients.add(attachBridgeAttribution(obj, slot))
                }
            }
            val isConnectedOnBridge = (parsed["connected"] as? JsonPrimitive)?.contentOrNull?.toBooleanStrictOrNull()
                ?: foundClientIds.isNotEmpty()
            if (isConnectedOnBridge || foundClientIds.isNotEmpty()) {
                bridgesWithBrowsers.add(slot.bridge.bridgeId)
            } else {
                bridgesWithBrowsers.remove(slot.bridge.bridgeId)
                browserClientOwners.entries.removeIf { it.value == slot.bridge.bridgeId }
            }

            val tabsElem = parsed["tabs"]
            val tabItems: JsonArray? = when (tabsElem) {
                is JsonArray -> tabsElem
                is JsonObject -> tabsElem["tabs"] as? JsonArray
                else -> null
            }
            if (tabItems != null) {
                hasTabs = true
                for (elem in tabItems) {
                    val tabObj = elem as? JsonObject ?: continue
                    mergedTabs.add(attachBridgeAttribution(tabObj, slot))
                }
            }
        }

        val payload = buildJsonObject {
            put("connected", mergedClients.isNotEmpty())
            put("bridge_count", connected.size)
            put("clients", JsonArray(mergedClients))
            if (hasTabs) {
                put("tabs", JsonArray(mergedTabs))
            }
            if (errors.isNotEmpty()) {
                put("bridge_errors", buildJsonArray { errors.forEach { add(JsonPrimitive(it)) } })
            }
        }
        okResult(payload.toString())
    }

    private suspend fun discoverBrowserOwners(connected: List<BridgeSlot>) = coroutineScope {
        val probeArgs = mapOf("include_tabs" to JsonPrimitive(false))
        val perBridge = connected.map { slot ->
            async { slot to runCatching { slot.endpoint.callTool("browser_status", probeArgs) } }
        }.awaitAll()

        for ((slot, res) in perBridge) {
            val toolRes = res.getOrNull() ?: continue
            if (toolRes.isError == true) continue
            recordBrowserStatusFromResult(slot, toolRes)
        }
    }

    private fun recordBrowserStatusFromResult(slot: BridgeSlot, result: ToolCallResult) {
        if (result.isError == true) return
        val parsed = parseFirstJsonObject(result) ?: return
        val clientsArr = parsed["clients"] as? JsonArray
        val foundIds = mutableListOf<String>()
        if (clientsArr != null) {
            for (elem in clientsArr) {
                val obj = elem as? JsonObject ?: continue
                val cid = obj.str("clientId") ?: obj.str("client_id")
                if (!cid.isNullOrBlank()) {
                    browserClientOwners[cid] = slot.bridge.bridgeId
                    foundIds.add(cid)
                }
            }
        }
        val isConnectedOnBridge = (parsed["connected"] as? JsonPrimitive)?.contentOrNull?.toBooleanStrictOrNull()
            ?: foundIds.isNotEmpty()
        if (isConnectedOnBridge || foundIds.isNotEmpty()) {
            bridgesWithBrowsers.add(slot.bridge.bridgeId)
        } else {
            bridgesWithBrowsers.remove(slot.bridge.bridgeId)
            browserClientOwners.entries.removeIf { it.value == slot.bridge.bridgeId }
        }
    }

    private suspend fun routeBrowserTool(
        connected: List<BridgeSlot>,
        name: String,
        args: Map<String, JsonElement>
    ): ToolCallResult {
        if (connected.size == 1) {
            return executeOnSlot(connected.first(), name, args)
        }

        val requestedClientId = args.str("client_id") ?: args.str("clientId")
        if (requestedClientId != null) {
            val ownerId = browserClientOwners[requestedClientId]
            val target = connected.firstOrNull { it.bridge.bridgeId == ownerId }
            if (target != null) {
                return executeOnSlot(target, name, args)
            }
        }

        var activeBrowserSlots = connected.filter { it.bridge.bridgeId in bridgesWithBrowsers }
        var discoveredNow = false
        if (activeBrowserSlots.isEmpty()) {
            discoverBrowserOwners(connected)
            discoveredNow = true
            if (requestedClientId != null) {
                val ownerId = browserClientOwners[requestedClientId]
                val target = connected.firstOrNull { it.bridge.bridgeId == ownerId }
                if (target != null) {
                    return executeOnSlot(target, name, args)
                }
            }
            activeBrowserSlots = connected.filter { it.bridge.bridgeId in bridgesWithBrowsers }
        }

        if (activeBrowserSlots.size == 1) {
            val target = activeBrowserSlots.first()
            val res = executeOnSlot(target, name, args)
            if (res.isError == true && !discoveredNow && isNoBrowserExtensionError(res)) {
                bridgesWithBrowsers.remove(target.bridge.bridgeId)
                discoverBrowserOwners(connected)
                val refreshed = connected.filter { it.bridge.bridgeId in bridgesWithBrowsers }
                if (refreshed.size == 1 && refreshed.first().bridge.bridgeId != target.bridge.bridgeId) {
                    return executeOnSlot(refreshed.first(), name, args)
                }
            }
            return res
        }

        if (activeBrowserSlots.size > 1) {
            val names = activeBrowserSlots.joinToString(", ") { it.displayName() }
            return errResult(
                "Multiple connected bridges have active browser extensions ($names). " +
                    "Re-call $name with the 'bridge' parameter set to the target machine name."
            )
        }

        val checked = connected.joinToString(", ") { it.displayName() }
        return errResult("No browser extension is currently connected on any connected bridge ($checked).")
    }

    private fun isNoBrowserExtensionError(result: ToolCallResult): Boolean {
        val text = extractText(result).lowercase()
        return text.contains("no_extension") ||
            text.contains("no browser extension") ||
            text.contains("extension is not connected")
    }

    // ==================== Targeted Routing ====================

    private suspend fun routeDispatchTask(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): ToolCallResult {
        if (connected.size == 1) {
            val slot = connected.first()
            val res = executeOnSlot(slot, "dispatch_task", args)
            recordRoutingMetadata("dispatch_task", slot, res)
            return res
        }

        // Check if continuing an existing session/job
        val sessionRef = args.str("session_id") ?: args.str("job_id") ?: args.str("handle")
        if (sessionRef != null) {
            val existingOwner = resolveSlotByJobOrHandle(connected, sessionRef)
            if (existingOwner != null) {
                val res = executeOnSlot(existingOwner, "dispatch_task", stripQualifiedHandlePrefix(args, existingOwner))
                recordRoutingMetadata("dispatch_task", existingOwner, res)
                return res
            }
        }

        val agent = args.str("agent")?.lowercase()
        if (agent != null) {
            // Refresh agent routing table if empty
            if (agentOwners.isEmpty()) {
                runCatching { fanOutListAgents(connected, emptyMap()) }
            }
            val matchingIds = agentOwners[agent]?.filter { id -> connected.any { it.bridge.bridgeId == id } }.orEmpty()
            if (matchingIds.size == 1) {
                val target = connected.first { it.bridge.bridgeId == matchingIds.first() }
                val res = executeOnSlot(target, "dispatch_task", args)
                recordRoutingMetadata("dispatch_task", target, res)
                return res
            }
            if (matchingIds.size > 1) {
                val names = matchingIds.mapNotNull { id -> connected.firstOrNull { it.bridge.bridgeId == id }?.displayName() }
                return errResult(
                    "Agent '$agent' is available on multiple connected bridges (${names.joinToString(", ")}). " +
                        "Re-call dispatch_task with the 'bridge' parameter set to the target machine name."
                )
            }
        }

        // Fallback to first connected bridge
        val fallback = connected.first()
        val res = executeOnSlot(fallback, "dispatch_task", args)
        recordRoutingMetadata("dispatch_task", fallback, res)
        return res
    }

    private suspend fun routeBySessionOrJobId(
        connected: List<BridgeSlot>,
        name: String,
        args: Map<String, JsonElement>
    ): ToolCallResult {
        val ref = args.str("job_id") ?: args.str("handle") ?: args.str("session_id")
        if (ref != null) {
            val target = resolveSlotByJobOrHandle(connected, ref)
            if (target != null) {
                return executeOnSlot(target, name, stripQualifiedHandlePrefix(args, target))
            }
        }
        return executeOnSlot(connected.first(), name, args)
    }

    private suspend fun routeByRoomId(
        connected: List<BridgeSlot>,
        name: String,
        args: Map<String, JsonElement>
    ): ToolCallResult {
        val roomId = args.str("room_id")
        if (roomId != null) {
            val ownerId = roomOwners[roomId]
            val target = connected.firstOrNull { it.bridge.bridgeId == ownerId }
            if (target != null) {
                return executeOnSlot(target, name, args)
            }
        }
        return executeOnSlot(connected.first(), name, args)
    }

    private fun resolveRoomCreateTarget(
        connected: List<BridgeSlot>,
        args: Map<String, JsonElement>
    ): BridgeSlot? {
        if (connected.size == 1) return connected.first()
        val participants = (args["participants"] as? JsonArray)
            ?.mapNotNull { it.jsonPrimitive.contentOrNull?.trim()?.lowercase() }
            .orEmpty()
        if (participants.isNotEmpty()) {
            val candidateSets = participants.mapNotNull { p ->
                agentOwners[p]?.filter { id -> connected.any { it.bridge.bridgeId == id } }?.toSet()
                    ?.takeIf { it.isNotEmpty() }
            }
            if (candidateSets.isNotEmpty()) {
                val intersection = candidateSets.reduce { acc, set -> acc.intersect(set) }
                if (intersection.size == 1) {
                    return connected.firstOrNull { it.bridge.bridgeId == intersection.first() }
                }
            }
        }
        return connected.first()
    }

    private suspend fun routeGenericTool(
        connected: List<BridgeSlot>,
        name: String,
        args: Map<String, JsonElement>
    ): ToolCallResult {
        val owners = toolOwners[name]?.filter { id -> connected.any { it.bridge.bridgeId == id } }.orEmpty()
        val target = if (owners.isNotEmpty()) {
            connected.first { it.bridge.bridgeId == owners.first() }
        } else {
            connected.first()
        }
        val res = executeOnSlot(target, name, args)
        recordRoutingMetadata(name, target, res)
        return res
    }

    // ==================== Helpers ====================

    private suspend fun executeOnSlot(
        slot: BridgeSlot,
        toolName: String,
        args: Map<String, JsonElement>
    ): ToolCallResult {
        return try {
            val res = slot.endpoint.callTool(toolName, args)
            decorateResultWithBridge(res, slot)
        } catch (e: Exception) {
            errResult("Bridge ${slot.displayName()} failed executing $toolName: ${e.message}")
        }
    }

    private fun decorateResultWithBridge(result: ToolCallResult, slot: BridgeSlot): ToolCallResult {
        if (result.isError == true) return result
        val obj = parseFirstJsonObject(result) ?: return result
        if (obj.containsKey("bridge_id")) return result
        val decorated = attachBridgeAttribution(obj, slot)
        return ToolCallResult(
            isError = result.isError,
            content = listOf(ToolContent(type = "text", text = decorated.toString()))
        )
    }

    private fun recordRoutingMetadata(toolName: String, slot: BridgeSlot, result: ToolCallResult) {
        if (result.isError == true) return
        val obj = parseFirstJsonObject(result) ?: return
        val jobId = obj.str("job_id") ?: obj.str("id")
        if (!jobId.isNullOrBlank()) {
            sessionOwners[jobId] = slot.bridge.bridgeId
        }
        val handle = obj.str("handle")
        if (!handle.isNullOrBlank()) {
            val key = handle.lowercase()
            handleOwners.computeIfAbsent(key) { ConcurrentHashMap.newKeySet() }.add(slot.bridge.bridgeId)
            sessionOwners["${slot.displayName().lowercase()}:$key"] = slot.bridge.bridgeId
        }
        val roomId = obj.str("room_id")
        if (!roomId.isNullOrBlank()) {
            roomOwners[roomId] = slot.bridge.bridgeId
        }
    }

    private fun resolveSlotByQuery(connected: List<BridgeSlot>, query: String): BridgeSlot? {
        val needle = query.trim()
        return connected.firstOrNull { it.bridge.bridgeId.equals(needle, ignoreCase = true) }
            ?: connected.firstOrNull { it.displayName().equals(needle, ignoreCase = true) }
            ?: connected.firstOrNull { it.displayName().contains(needle, ignoreCase = true) }
    }

    private fun resolveSlotByJobOrHandle(connected: List<BridgeSlot>, ref: String): BridgeSlot? {
        val cleaned = ref.trim()
        // Direct job_id or qualified handle ("Studio Mac:s1")
        val directOwner = sessionOwners[cleaned] ?: sessionOwners[cleaned.lowercase()]
        if (directOwner != null) {
            return connected.firstOrNull { it.bridge.bridgeId == directOwner }
        }
        // Prefix syntax: "<bridgeName>:<handle>"
        if (cleaned.contains(":")) {
            val prefix = cleaned.substringBefore(":").trim()
            val byPrefix = resolveSlotByQuery(connected, prefix)
            if (byPrefix != null) return byPrefix
        }
        // Unambiguous raw handle (e.g. "S1")
        val owners = handleOwners[cleaned.lowercase()]
            ?.filter { id -> connected.any { it.bridge.bridgeId == id } }
            .orEmpty()
        if (owners.size == 1) {
            return connected.firstOrNull { it.bridge.bridgeId == owners.first() }
        }
        return null
    }

    private fun stripQualifiedHandlePrefix(
        args: Map<String, JsonElement>,
        slot: BridgeSlot
    ): Map<String, JsonElement> {
        val prefix = "${slot.displayName()}:"
        return args.mapValues { (k, v) ->
            if (k == "job_id" || k == "handle" || k == "session_id") {
                val raw = v.jsonPrimitive.contentOrNull
                if (raw != null && raw.startsWith(prefix, ignoreCase = true)) {
                    JsonPrimitive(raw.substring(prefix.length))
                } else {
                    v
                }
            } else {
                v
            }
        }
    }

    private fun maybeInjectBridgeParam(tool: McpTool): McpTool {
        if (tool.name !in BRIDGE_TARGETABLE_TOOLS) return tool
        val existingProps = tool.inputSchema.properties ?: emptyMap()
        if (existingProps.containsKey("bridge")) return tool
        val updatedProps = LinkedHashMap(existingProps)
        updatedProps["bridge"] = McpProperty(
            type = "string",
            description = "Optional target machine name or bridge_id when multiple bridges are connected"
        )
        return tool.copy(
            inputSchema = tool.inputSchema.copy(properties = updatedProps)
        )
    }

    private fun attachBridgeAttribution(obj: JsonObject, slot: BridgeSlot): JsonObject = buildJsonObject {
        for ((k, v) in obj) put(k, v)
        put("bridge_id", slot.bridge.bridgeId)
        put("bridge_name", slot.displayName())
    }

    private fun connectedSlots(): List<BridgeSlot> =
        slots.values.filter { it.state == BridgeConnectionState.CONNECTED && it.endpoint.isConnected }

    private fun refreshConnectionStates(): List<BridgeConnectionInfo> {
        val list = slots.values.map { slot ->
            val effectiveState = when {
                slot.state == BridgeConnectionState.CONNECTED && slot.endpoint.isConnected -> BridgeConnectionState.CONNECTED
                slot.state == BridgeConnectionState.CONNECTING -> BridgeConnectionState.CONNECTING
                else -> BridgeConnectionState.OFFLINE
            }
            BridgeConnectionInfo(
                bridgeId = slot.bridge.bridgeId,
                bridgeName = slot.displayName(),
                url = slot.bridge.url,
                state = effectiveState,
                sessionId = if (effectiveState == BridgeConnectionState.CONNECTED) slot.endpoint.currentSessionId else null,
                error = slot.lastError
            )
        }.sortedBy { it.bridgeName.lowercase() }
        _connectionStates.value = list
        return list
    }

    private fun BridgeSlot.displayName(): String = bridge.name.ifBlank { bridge.bridgeId }

    private fun parseFirstJsonObject(result: ToolCallResult): JsonObject? {
        val text = extractText(result).trim()
        if (!text.startsWith("{")) return null
        return runCatching { json.parseToJsonElement(text).jsonObject }.getOrNull()
    }

    private fun extractText(result: ToolCallResult?): String =
        result?.content?.filter { it.type == "text" }?.mapNotNull { it.text }?.joinToString("\n").orEmpty()

    private fun Map<String, JsonElement>.str(key: String): String? =
        this[key]?.jsonPrimitive?.contentOrNull?.trim()?.takeIf { it.isNotEmpty() }

    private fun JsonObject.str(key: String): String? =
        (this[key] as? JsonPrimitive)?.contentOrNull?.trim()?.takeIf { it.isNotEmpty() }

    private fun okResult(text: String) = ToolCallResult(
        isError = false,
        content = listOf(ToolContent(type = "text", text = text))
    )

    private fun errResult(message: String) = ToolCallResult(
        isError = true,
        content = listOf(
            ToolContent(
                type = "text",
                text = buildJsonObject {
                    put("ok", false)
                    put("error", message)
                }.toString()
            )
        )
    )

    companion object {
        private const val TAG = "MultiBridgeMcpManager"

        private val BRIDGE_TARGETABLE_TOOLS = setOf(
            "dispatch_task",
            "list_agents",
            "list_sessions",
            "check_status",
            "cancel_job",
            "manage_skills",
            "create_room",
            "list_rooms",
            "get_room_turns",
            "send_room_turn",
            "interrupt_room",
            "end_room",
            "browser_command",
            "browser_inspect",
            "browser_status",
            "get_bridge_config",
            "update_bridge_config",
            "reset_bridge_config",
            "manage_fleet_agents",
            "check_bridge_updates",
            "update_bridge"
        )
    }
}
