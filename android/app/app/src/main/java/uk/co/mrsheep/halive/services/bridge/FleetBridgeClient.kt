package uk.co.mrsheep.halive.services.bridge

import android.content.Context
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.services.mcp.verifiedFleetRequest
import java.io.IOException
import java.util.concurrent.TimeUnit

data class BridgeSkillSummary(
    val name: String,
    val description: String = "",
    val category: String = "",
    val source: String = "",
    val tags: List<String> = emptyList(),
    val locality: String = "local-bridge",
    val defaultActive: Boolean = false,
    val promptBudgetTier: String = "on-demand",
    val requiredLocalTools: List<String> = emptyList(),
    val requiredMcp: List<String> = emptyList(),
    val ready: Boolean = true,
    val missingMcp: List<String> = emptyList(),
    val missingLocalTools: List<String> = emptyList(),
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeSkillDetail(
    val name: String,
    val description: String = "",
    val category: String = "",
    val source: String = "",
    val tags: List<String> = emptyList(),
    val content: String = "",
    val path: String? = null,
    val locality: String = "local-bridge",
    val defaultActive: Boolean = false,
    val requiredLocalTools: List<String> = emptyList(),
    val requiredMcp: List<String> = emptyList(),
    val ready: Boolean = true,
    val missingMcp: List<String> = emptyList(),
    val missingLocalTools: List<String> = emptyList(),
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeJob(
    val jobId: String,
    val agent: String,
    val status: String,
    val elapsedSeconds: Double = 0.0,
    val taskPreview: String = "",
    val currentStep: String? = null,
    val stepsCompleted: Int = 0,
    val summary: String? = null,
    val rawOutput: String? = null,
    val error: String? = null,
    val skills: List<String> = emptyList(),
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeAgent(
    val name: String,
    val kind: String = "",
    val available: Boolean = true,
    val busy: Boolean = false,
    val description: String = "",
    val aliases: List<String> = emptyList(),
    val profile: String? = null,
    val requiresApproval: Boolean = false,
    val gatewayOnly: Boolean = false,
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeRoom(
    val roomId: String,
    val topic: String = "",
    val status: String = "active",
    val participants: List<String> = emptyList(),
    val turnCount: Int = 0,
    val createdAt: Double = 0.0,
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeRoomTurn(
    val roomId: String,
    val seq: Int,
    val speaker: String,
    val text: String,
    val kind: String = "agent",
    val addressee: String? = null,
    val replyTo: Int? = null,
    val ts: Double = 0.0,
    val latencyMs: Double? = null,
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeMemoryStatus(
    val enabled: Boolean,
    val recordCount: Int? = null,
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeMemoryItem(
    val id: String,
    val sessionId: String = "",
    val kind: String = "",
    val text: String = "",
    val createdAt: Double = 0.0,
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class ConnectedBrowserExtension(
    val clientId: String,
    val extensionVersion: String = "unknown",
    val repoVersion: String? = null,
    val stale: Boolean = false
)

data class BridgeHealthResult(
    val ok: Boolean,
    val status: String,
    val latencyMs: Long,
    val termuxMode: Boolean = false,
    val authEnabled: Boolean = false,
    val memoryEnabled: Boolean = false,
    val skillsIndexed: Int = 0,
    val activeJobs: Int = 0,
    val activeRooms: Int = 0,
    val agentsCount: Int = 0,
    val error: String? = null,
    val bridgeId: String = "",
    val bridgeName: String = "",
    val serverVersion: String? = null,
    val gitSha: String? = null,
    val gitBranch: String? = null,
    val gitDirty: Boolean = false,
    val updateChannel: String? = null,
    val installMode: String? = null,
    val supervisor: String? = null,
    val browserExtensions: List<ConnectedBrowserExtension> = emptyList()
)

data class BridgeUpdateStatus(
    val updateChannel: String = "main",
    val installMode: String = "git",
    val supervisor: String = "standalone",
    val currentVersion: String = "",
    val currentSha: String? = null,
    val gitBranch: String? = null,
    val gitDirty: Boolean = false,
    val latestVersion: String = "",
    val latestSha: String? = null,
    val targetRef: String? = null,
    val commitsBehind: Int = 0,
    val updateAvailable: Boolean = false,
    val summary: String = "",
    val recentCommits: List<String> = emptyList(),
    val canUpdate: Boolean = false,
    val blockingReasons: List<String> = emptyList(),
    val activeJobs: Int = 0,
    val activeRooms: Int = 0,
    val repoExtensionVersion: String? = null,
    val browserExtensions: List<ConnectedBrowserExtension> = emptyList(),
    val extensionsStale: Boolean = false,
    val cached: Boolean = false,
    val fetchWarning: String? = null,
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeUpdateApplyResult(
    val applied: Boolean,
    val status: String,
    val confirmationRequired: Boolean = false,
    val restarting: Boolean = false,
    val rolledBack: Boolean = false,
    val fromVersion: String? = null,
    val toVersion: String? = null,
    val fromSha: String? = null,
    val toSha: String? = null,
    val targetRef: String? = null,
    val blockingReasons: List<String> = emptyList(),
    val extensionsReloadedCount: Int = 0,
    val extensionWarnings: List<String> = emptyList(),
    val message: String? = null,
    val error: String? = null,
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeConfigFieldSchema(
    val key: String,
    val type: String,
    val tier: Int = 1,
    val requiresConfirmation: Boolean = tier == 2,
    val description: String = "",
    val min: Double? = null,
    val max: Double? = null,
    val choices: List<String> = emptyList(),
    val maxLength: Int? = null
)

data class BridgeConfigChange(
    val oldValue: JsonElement? = null,
    val newValue: JsonElement? = null
)

data class BridgeConfigSnapshot(
    val effective: Map<String, JsonElement>,
    val defaults: Map<String, JsonElement>,
    val overrides: Map<String, JsonElement>,
    val schema: Map<String, BridgeConfigFieldSchema>,
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeConfigUpdateResult(
    val applied: Boolean,
    val confirmationRequired: Boolean = false,
    val applyMode: String = "hot_apply",
    val tier2Keys: List<String> = emptyList(),
    val changes: Map<String, BridgeConfigChange> = emptyMap(),
    val effective: Map<String, JsonElement> = emptyMap(),
    val overrides: Map<String, JsonElement> = emptyMap(),
    val message: String? = null,
    val bridgeId: String = "",
    val bridgeName: String = ""
)

data class BridgeConfigResetResult(
    val resetKeys: List<String> = emptyList(),
    val changes: Map<String, BridgeConfigChange> = emptyMap(),
    val effective: Map<String, JsonElement> = emptyMap(),
    val overrides: Map<String, JsonElement> = emptyMap(),
    val bridgeId: String = "",
    val bridgeName: String = ""
)

/**
 * Non-blocking suspend REST client for the Fleet Bridge API.
 * Uses HAGeminiApp.sharedHttpClient and enforces fail-closed Ed25519 / Bearer authentication
 * and same-origin pinning via [verifiedFleetRequest].
 */
class FleetBridgeClient(
    sharedHttpClient: OkHttpClient,
    private val baseUrlProvider: () -> String?,
    private val bearerTokenProvider: () -> String?,
    private val incognitoProvider: () -> Boolean = { false },
    private val geminiApiKeyProvider: () -> String? = { null },
    private val requestSignerProvider: () -> PaxRequestSigner? = { null },
    val bridgeId: String = "",
    val bridgeName: String = ""
) {
    private val client: OkHttpClient = sharedHttpClient.newBuilder()
        .followRedirects(false)
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .writeTimeout(15, TimeUnit.SECONDS)
        .build()

    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
    }

    private val jsonMediaType = "application/json; charset=utf-8".toMediaType()

    companion object {
        fun fromContext(context: Context): FleetBridgeClient {
            val app = context.applicationContext as HAGeminiApp
            val primary = FleetConfig.getEnabledBridges(app).firstOrNull()
                ?: FleetConfig.getPairedBridges(app).firstOrNull()
            return if (primary != null) {
                app.createBridgeClient(primary)
            } else {
                FleetBridgeClient(
                    sharedHttpClient = app.sharedHttpClient,
                    baseUrlProvider = { FleetConfig.getBaseUrl(app) ?: app.fleetBaseUrl },
                    bearerTokenProvider = { FleetConfig.getBearerToken(app) ?: app.fleetBearerToken },
                    incognitoProvider = { FleetConfig.incognito(app) },
                    geminiApiKeyProvider = { GeminiConfig.getApiKey(app) },
                    requestSignerProvider = { app.getFleetRequestSigner(FleetConfig.getBaseUrl(app) ?: app.fleetBaseUrl) }
                )
            }
        }

        fun forBridge(context: Context, bridge: FleetConfig.PairedBridge): FleetBridgeClient {
            val app = context.applicationContext as HAGeminiApp
            return app.createBridgeClient(bridge)
        }

        fun allEnabledFromContext(context: Context): List<FleetBridgeClient> {
            val app = context.applicationContext as HAGeminiApp
            return app.getEnabledBridgeClients().map { it.second }
        }
    }

    private fun resolveOrigin(): HttpUrl {
        val raw = baseUrlProvider()?.trim()?.trimEnd('/')
            ?: throw IOException("Fleet bridge URL is not configured")
        if (raw.isEmpty()) throw IOException("Fleet bridge URL is not configured")
        return raw.toHttpUrl()
    }

    private fun buildVerifiedRequest(
        origin: HttpUrl,
        url: HttpUrl,
        method: String = "GET",
        jsonBody: String? = null,
        extraHeaders: Map<String, String> = emptyMap()
    ): Request {
        val builder = Request.Builder().url(url)
        for ((k, v) in extraHeaders) {
            if (v.isNotBlank()) builder.header(k, v)
        }
        when (method) {
            "GET" -> builder.get()
            "DELETE" -> builder.delete()
            "POST" -> builder.post((jsonBody ?: "{}").toRequestBody(jsonMediaType))
            "PATCH" -> builder.patch((jsonBody ?: "{}").toRequestBody(jsonMediaType))
            else -> builder.method(method, jsonBody?.toRequestBody(jsonMediaType))
        }
        return verifiedFleetRequest(
            request = builder.build(),
            origin = origin,
            token = bearerTokenProvider(),
            privateMode = incognitoProvider(),
            requestSigner = requestSignerProvider()
        )
    }

    private suspend fun executeJson(
        pathSegments: List<String>,
        queryParams: Map<String, String?> = emptyMap(),
        method: String = "GET",
        jsonBody: String? = null,
        extraHeaders: Map<String, String> = emptyMap()
    ): JsonObject = withContext(Dispatchers.IO) {
        val origin = resolveOrigin()
        val urlBuilder = origin.newBuilder()
        for (segment in pathSegments) {
            urlBuilder.addPathSegment(segment)
        }
        for ((k, v) in queryParams) {
            if (!v.isNullOrBlank()) {
                urlBuilder.addQueryParameter(k, v)
            }
        }
        val request = buildVerifiedRequest(
            origin = origin,
            url = urlBuilder.build(),
            method = method,
            jsonBody = jsonBody,
            extraHeaders = extraHeaders
        )
        client.newCall(request).execute().use { response ->
            val bodyStr = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw IOException("Bridge HTTP ${response.code}: ${bodyStr.take(300)}")
            }
            if (bodyStr.isBlank()) {
                return@use JsonObject(emptyMap())
            }
            val parsed = json.parseToJsonElement(bodyStr)
            if (parsed is JsonObject) parsed else buildJsonObject { put("data", parsed) }
        }
    }

    suspend fun testHealth(): Result<BridgeHealthResult> = withContext(Dispatchers.IO) {
        val start = System.currentTimeMillis()
        runCatching {
            val origin = resolveOrigin()
            val url = origin.newBuilder().addPathSegment("health").build()
            val rawRequest = Request.Builder().url(url).get().build()
            val token = bearerTokenProvider()
            val request = try {
                verifiedFleetRequest(
                    request = rawRequest,
                    origin = origin,
                    token = token,
                    privateMode = incognitoProvider(),
                    requestSigner = requestSignerProvider()
                )
            } catch (_: IOException) {
                // /health is unauthenticated; allow health probe even if credentials not yet set
                rawRequest
            }
            client.newCall(request).execute().use { response ->
                val latency = System.currentTimeMillis() - start
                val bodyStr = response.body?.string().orEmpty()
                if (!response.isSuccessful) {
                    return@use BridgeHealthResult(
                        ok = false,
                        status = "http_${response.code}",
                        latencyMs = latency,
                        error = bodyStr.take(200)
                    )
                }
                val obj = if (bodyStr.isNotBlank()) {
                    json.parseToJsonElement(bodyStr).jsonObject
                } else {
                    JsonObject(emptyMap())
                }
                val agentsCount = (obj["agents"] as? JsonArray)?.size ?: 0
                val serverObj = obj["server"] as? JsonObject
                BridgeHealthResult(
                    ok = obj.str("status") == "ok" || response.isSuccessful,
                    status = obj.str("status") ?: "ok",
                    latencyMs = latency,
                    termuxMode = obj.bool("termux_mode") ?: false,
                    authEnabled = obj.bool("auth_enabled") ?: false,
                    memoryEnabled = obj.bool("memory_enabled") ?: false,
                    skillsIndexed = obj.int("skills_indexed") ?: 0,
                    activeJobs = obj.int("active_jobs") ?: 0,
                    activeRooms = obj.int("active_rooms") ?: 0,
                    agentsCount = agentsCount,
                    bridgeId = obj.str("bridge_id") ?: bridgeId,
                    bridgeName = obj.str("bridge_name") ?: bridgeName,
                    serverVersion = serverObj?.str("version"),
                    gitSha = obj.str("git_sha"),
                    gitBranch = obj.str("git_branch"),
                    gitDirty = obj.bool("git_dirty") ?: false,
                    updateChannel = obj.str("update_channel"),
                    installMode = obj.str("install_mode"),
                    supervisor = obj.str("supervisor"),
                    browserExtensions = (obj["browser_extensions"] as? JsonArray).toBrowserExtensions()
                )
            }
        }
    }

    suspend fun listSkills(
        query: String? = null,
        category: String? = null,
        locality: String? = null,
        localTools: Collection<String>? = null
    ): Result<List<BridgeSkillSummary>> = runCatching {
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "skills"),
            queryParams = mapOf(
                "q" to query,
                "category" to category,
                "locality" to locality,
                "local_tools" to localTools?.joinToString(",")
            )
        )
        val arr = (obj["skills"] as? JsonArray) ?: (obj["items"] as? JsonArray) ?: JsonArray(emptyList())
        arr.mapNotNull { elem ->
            val item = elem as? JsonObject ?: return@mapNotNull null
            val name = item.str("name") ?: return@mapNotNull null
            BridgeSkillSummary(
                name = name,
                description = item.str("description").orEmpty(),
                category = item.str("category").orEmpty(),
                source = item.str("source").orEmpty(),
                tags = item.strList("tags"),
                locality = item.str("locality") ?: "local-bridge",
                defaultActive = item.bool("default_active") ?: false,
                promptBudgetTier = item.str("prompt_budget_tier") ?: "on-demand",
                requiredLocalTools = item.strList("required_local_tools"),
                requiredMcp = item.strList("required_mcp"),
                ready = item.bool("ready") ?: true,
                missingMcp = item.strList("missing_mcp"),
                missingLocalTools = item.strList("missing_local_tools"),
                bridgeId = bridgeId,
                bridgeName = bridgeName
            )
        }
    }

    suspend fun getSkill(name: String, localTools: Collection<String>? = null): Result<BridgeSkillDetail> = runCatching {
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "skills", name),
            queryParams = mapOf("local_tools" to localTools?.joinToString(","))
        )
        val target = (obj["skill"] as? JsonObject) ?: obj
        BridgeSkillDetail(
            name = target.str("name") ?: name,
            description = target.str("description").orEmpty(),
            category = target.str("category").orEmpty(),
            source = target.str("source").orEmpty(),
            tags = target.strList("tags"),
            content = target.str("content") ?: target.str("instructions") ?: target.str("body").orEmpty(),
            path = target.str("path"),
            locality = target.str("locality") ?: "local-bridge",
            defaultActive = target.bool("default_active") ?: false,
            requiredLocalTools = target.strList("required_local_tools"),
            requiredMcp = target.strList("required_mcp"),
            ready = target.bool("ready") ?: true,
            missingMcp = target.strList("missing_mcp"),
            missingLocalTools = target.strList("missing_local_tools"),
            bridgeId = bridgeId,
            bridgeName = bridgeName
        )
    }

    suspend fun listJobs(): Result<List<BridgeJob>> = runCatching {
        val obj = executeJson(pathSegments = listOf("api", "v1", "jobs"))
        val arr = (obj["jobs"] as? JsonArray) ?: JsonArray(emptyList())
        arr.mapNotNull { (it as? JsonObject)?.toBridgeJob() }
    }

    suspend fun getJob(jobId: String): Result<BridgeJob> = runCatching {
        val obj = executeJson(pathSegments = listOf("api", "v1", "jobs", jobId))
        val target = (obj["job"] as? JsonObject) ?: obj
        target.toBridgeJob() ?: throw IOException("Malformed job payload for $jobId")
    }

    suspend fun dispatchJob(
        agent: String,
        prompt: String,
        skills: List<String> = emptyList()
    ): Result<BridgeJob> = runCatching {
        val payload = buildJsonObject {
            put("agent", agent)
            put("prompt", prompt)
            if (skills.isNotEmpty()) {
                put("skills", buildJsonArray { skills.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) } })
            }
        }.toString()
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "jobs"),
            method = "POST",
            jsonBody = payload
        )
        val target = (obj["job"] as? JsonObject) ?: obj
        target.toBridgeJob() ?: BridgeJob(
            jobId = target.str("job_id") ?: target.str("id").orEmpty(),
            agent = agent,
            status = target.str("status") ?: "running",
            taskPreview = prompt.take(80),
            skills = skills
        )
    }

    suspend fun cancelJob(jobId: String): Result<Boolean> = runCatching {
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "jobs", jobId, "cancel"),
            method = "POST"
        )
        obj.bool("cancelled") ?: (obj.str("status") == "cancelled") || true
    }

    suspend fun listAgents(): Result<List<BridgeAgent>> = runCatching {
        val obj = try {
            executeJson(pathSegments = listOf("api", "v1", "agents"))
        } catch (e: IOException) {
            // Fallback to /health agents metadata if /api/v1/agents is not exposed
            if (e.message?.contains("HTTP 404") == true) {
                executeJson(pathSegments = listOf("health"))
            } else {
                throw e
            }
        }
        val arr = (obj["agents"] as? JsonArray) ?: JsonArray(emptyList())
        arr.mapNotNull { elem ->
            val item = elem as? JsonObject ?: return@mapNotNull null
            val name = item.str("name") ?: return@mapNotNull null
            BridgeAgent(
                name = name,
                kind = item.str("kind").orEmpty(),
                available = item.bool("available") ?: true,
                busy = item.bool("busy") ?: false,
                description = item.str("description").orEmpty(),
                aliases = item.strList("aliases"),
                profile = item.str("profile"),
                requiresApproval = item.bool("requires_approval") ?: false,
                gatewayOnly = item.bool("gateway_only") ?: false,
                bridgeId = bridgeId,
                bridgeName = bridgeName
            )
        }
    }

    suspend fun listRooms(sessionId: String? = null): Result<List<BridgeRoom>> = runCatching {
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "rooms"),
            queryParams = mapOf("session_id" to sessionId)
        )
        val arr = (obj["rooms"] as? JsonArray) ?: JsonArray(emptyList())
        arr.mapNotNull { elem ->
            val item = elem as? JsonObject ?: return@mapNotNull null
            val roomId = item.str("room_id") ?: item.str("id") ?: return@mapNotNull null
            val participantsArr = item["participants"] as? JsonArray
            val participants = participantsArr?.mapNotNull { p ->
                when (p) {
                    is JsonObject -> p.str("name")
                    else -> p.jsonPrimitive.contentOrNull
                }
            } ?: emptyList()
            BridgeRoom(
                roomId = roomId,
                topic = item.str("topic") ?: item.str("title").orEmpty(),
                status = item.str("status") ?: "active",
                participants = participants,
                turnCount = item.int("turn_count") ?: item.int("turns_count") ?: 0,
                createdAt = item.dbl("created_at") ?: 0.0,
                bridgeId = bridgeId,
                bridgeName = bridgeName
            )
        }
    }

    suspend fun getRoomTurns(
        roomId: String,
        afterSeq: Int = 0,
        sessionId: String? = null
    ): Result<List<BridgeRoomTurn>> = runCatching {
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "rooms", roomId, "turns"),
            queryParams = mapOf(
                "after_seq" to afterSeq.coerceAtLeast(0).toString(),
                "session_id" to sessionId
            )
        )
        val arr = (obj["turns"] as? JsonArray) ?: JsonArray(emptyList())
        arr.mapNotNull { elem ->
            val item = elem as? JsonObject ?: return@mapNotNull null
            BridgeRoomTurn(
                roomId = item.str("room_id") ?: roomId,
                seq = item.int("seq") ?: 0,
                speaker = item.str("speaker").orEmpty(),
                text = item.str("text").orEmpty(),
                kind = item.str("kind") ?: "agent",
                addressee = item.str("addressee"),
                replyTo = item.int("reply_to"),
                ts = item.dbl("ts") ?: 0.0,
                latencyMs = item.dbl("latency_ms"),
                bridgeId = bridgeId,
                bridgeName = bridgeName
            )
        }
    }

    suspend fun sendRoomTurn(
        roomId: String,
        text: String,
        addressee: String? = null,
        sessionId: String? = null
    ): Result<Boolean> = runCatching {
        val payload = buildJsonObject {
            put("text", text)
            if (!addressee.isNullOrBlank()) put("addressee", addressee)
        }.toString()
        executeJson(
            pathSegments = listOf("api", "v1", "rooms", roomId, "turns"),
            queryParams = mapOf("session_id" to sessionId),
            method = "POST",
            jsonBody = payload
        )
        true
    }

    suspend fun interruptRoom(roomId: String, sessionId: String? = null): Result<Boolean> = runCatching {
        executeJson(
            pathSegments = listOf("api", "v1", "rooms", roomId, "interrupt"),
            queryParams = mapOf("session_id" to sessionId),
            method = "POST"
        )
        true
    }

    suspend fun getMemorySettings(): Result<BridgeMemoryStatus> = runCatching {
        val obj = executeJson(pathSegments = listOf("api", "v1", "memory", "settings"))
        BridgeMemoryStatus(
            enabled = obj.bool("memory_enabled") ?: false,
            recordCount = obj.int("record_count"),
            bridgeId = bridgeId,
            bridgeName = bridgeName
        )
    }

    suspend fun setMemoryEnabled(enabled: Boolean): Result<BridgeMemoryStatus> = runCatching {
        val payload = buildJsonObject { put("memory_enabled", enabled) }.toString()
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "memory", "settings"),
            method = "PATCH",
            jsonBody = payload
        )
        BridgeMemoryStatus(
            enabled = obj.bool("memory_enabled") ?: enabled,
            recordCount = obj.int("record_count"),
            bridgeId = bridgeId,
            bridgeName = bridgeName
        )
    }

    suspend fun listMemoryItems(
        query: String = "",
        limit: Int = 50
    ): Result<List<BridgeMemoryItem>> = runCatching {
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "memory"),
            queryParams = mapOf("q" to query.takeIf { it.isNotBlank() })
        )
        val arr = (obj["records"] as? JsonArray) ?: (obj["items"] as? JsonArray) ?: JsonArray(emptyList())
        val bounded = arr.take(limit.coerceIn(1, 500))
        bounded.mapNotNull { elem ->
            val item = elem as? JsonObject ?: return@mapNotNull null
            val id = item.str("id") ?: return@mapNotNull null
            BridgeMemoryItem(
                id = id,
                sessionId = item.str("session_id").orEmpty(),
                kind = item.str("kind") ?: item.str("type").orEmpty(),
                text = item.str("text") ?: item.str("content").orEmpty(),
                createdAt = item.dbl("created_at") ?: item.dbl("ts") ?: 0.0,
                bridgeId = bridgeId,
                bridgeName = bridgeName
            )
        }
    }

    suspend fun forgetMemoryItem(id: String): Result<Boolean> = runCatching {
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "memory"),
            queryParams = mapOf("id" to id),
            method = "DELETE"
        )
        obj.bool("forgotten") ?: true
    }

    suspend fun forgetAllMemory(): Result<Boolean> = runCatching {
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "memory"),
            method = "DELETE"
        )
        obj.bool("forgotten") ?: true
    }

    suspend fun getBridgeConfig(keys: Collection<String>? = null): Result<BridgeConfigSnapshot> = runCatching {
        val cleanedKeys = keys?.map { it.trim() }?.filter { it.isNotEmpty() }?.takeIf { it.isNotEmpty() }
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "config"),
            queryParams = mapOf("keys" to cleanedKeys?.joinToString(","))
        )
        val effective = (obj["effective"] as? JsonObject)?.toMap() ?: emptyMap()
        val defaults = (obj["defaults"] as? JsonObject)?.toMap() ?: emptyMap()
        val overrides = (obj["overrides"] as? JsonObject)?.toMap() ?: emptyMap()
        val schemaObj = obj["schema"] as? JsonObject
        val schema = buildMap {
            schemaObj?.forEach { (key, elem) ->
                val spec = elem as? JsonObject ?: return@forEach
                val tier = spec.int("tier") ?: 1
                put(
                    key,
                    BridgeConfigFieldSchema(
                        key = key,
                        type = spec.str("type") ?: "str",
                        tier = tier,
                        requiresConfirmation = spec.bool("requires_confirmation") ?: (tier == 2),
                        description = spec.str("description").orEmpty(),
                        min = spec.dbl("min"),
                        max = spec.dbl("max"),
                        choices = spec.strList("choices"),
                        maxLength = spec.int("max_length")
                    )
                )
            }
        }
        BridgeConfigSnapshot(
            effective = effective,
            defaults = defaults,
            overrides = overrides,
            schema = schema,
            bridgeId = bridgeId,
            bridgeName = bridgeName
        )
    }

    suspend fun updateBridgeConfig(
        updates: Map<String, JsonElement>,
        confirmed: Boolean = false
    ): Result<BridgeConfigUpdateResult> = runCatching {
        require(updates.isNotEmpty()) { "updates must not be empty" }
        val payload = buildJsonObject {
            put(
                "updates",
                buildJsonObject {
                    updates.forEach { (k, v) -> put(k, v) }
                }
            )
            put("confirmed", confirmed)
        }.toString()
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "config"),
            method = "PATCH",
            jsonBody = payload
        )
        BridgeConfigUpdateResult(
            applied = obj.bool("applied") ?: false,
            confirmationRequired = obj.bool("confirmation_required") ?: false,
            applyMode = obj.str("apply_mode") ?: "hot_apply",
            tier2Keys = obj.strList("tier2_keys"),
            changes = (obj["changes"] as? JsonObject).toConfigChanges(),
            effective = (obj["effective"] as? JsonObject)?.toMap() ?: emptyMap(),
            overrides = (obj["overrides"] as? JsonObject)?.toMap() ?: emptyMap(),
            message = obj.str("message"),
            bridgeId = bridgeId,
            bridgeName = bridgeName
        )
    }

    suspend fun resetBridgeConfig(keys: Collection<String>? = null): Result<BridgeConfigResetResult> = runCatching {
        val cleanedKeys = keys?.map { it.trim() }?.filter { it.isNotEmpty() }
        val payload = buildJsonObject {
            if (cleanedKeys != null) {
                put(
                    "keys",
                    buildJsonArray {
                        cleanedKeys.forEach { add(kotlinx.serialization.json.JsonPrimitive(it)) }
                    }
                )
            }
        }.toString()
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "config", "reset"),
            method = "POST",
            jsonBody = payload
        )
        BridgeConfigResetResult(
            resetKeys = obj.strList("reset_keys"),
            changes = (obj["changes"] as? JsonObject).toConfigChanges(),
            effective = (obj["effective"] as? JsonObject)?.toMap() ?: emptyMap(),
            overrides = (obj["overrides"] as? JsonObject)?.toMap() ?: emptyMap(),
            bridgeId = bridgeId,
            bridgeName = bridgeName
        )
    }

    suspend fun getBridgeUpdateStatus(
        refresh: Boolean = false,
        channel: String? = null
    ): Result<BridgeUpdateStatus> = runCatching {
        val obj = executeJson(
            pathSegments = listOf("api", "v1", "update", "status"),
            queryParams = buildMap {
                if (refresh) put("refresh", "1")
                if (!channel.isNullOrBlank()) put("channel", channel.trim())
            }
        )
        BridgeUpdateStatus(
            updateChannel = obj.str("update_channel") ?: "main",
            installMode = obj.str("install_mode") ?: "git",
            supervisor = obj.str("supervisor") ?: "standalone",
            currentVersion = obj.str("current_version").orEmpty(),
            currentSha = obj.str("current_sha"),
            gitBranch = obj.str("git_branch"),
            gitDirty = obj.bool("git_dirty") ?: false,
            latestVersion = obj.str("latest_version").orEmpty(),
            latestSha = obj.str("latest_sha"),
            targetRef = obj.str("target_ref"),
            commitsBehind = obj.int("commits_behind") ?: 0,
            updateAvailable = obj.bool("update_available") ?: false,
            summary = obj.str("summary").orEmpty(),
            recentCommits = obj.strList("recent_commits"),
            canUpdate = obj.bool("can_update") ?: false,
            blockingReasons = obj.strList("blocking_reasons"),
            activeJobs = obj.int("active_jobs") ?: 0,
            activeRooms = obj.int("active_rooms") ?: 0,
            repoExtensionVersion = obj.str("repo_extension_version"),
            browserExtensions = (obj["browser_extensions"] as? JsonArray).toBrowserExtensions(),
            extensionsStale = obj.bool("extensions_stale") ?: false,
            cached = obj.bool("cached") ?: false,
            fetchWarning = obj.str("fetch_warning"),
            bridgeId = bridgeId,
            bridgeName = bridgeName
        )
    }

    suspend fun applyBridgeUpdate(
        target: String? = null,
        force: Boolean = false,
        reloadExtensions: Boolean = true,
        confirmed: Boolean = false,
        channel: String? = null
    ): Result<BridgeUpdateApplyResult> = withContext(Dispatchers.IO) {
        runCatching {
            val payload = buildJsonObject {
                if (!target.isNullOrBlank()) put("target", target.trim())
                put("force", force)
                put("reload_extensions", reloadExtensions)
                put("confirmed", confirmed)
                if (!channel.isNullOrBlank()) put("channel", channel.trim())
            }.toString()
            val origin = resolveOrigin()
            val url = origin.newBuilder()
                .addPathSegment("api")
                .addPathSegment("v1")
                .addPathSegment("update")
                .addPathSegment("apply")
                .build()
            val request = buildVerifiedRequest(
                origin = origin,
                url = url,
                method = "POST",
                jsonBody = payload
            )
            client.newCall(request).execute().use { response ->
                val bodyStr = response.body?.string().orEmpty()
                val parsedObj = if (bodyStr.isNotBlank()) {
                    runCatching { json.parseToJsonElement(bodyStr) as? JsonObject }.getOrNull()
                } else {
                    null
                }
                val isStructuredOutcome = parsedObj != null && (
                    response.isSuccessful ||
                        response.code == 409 ||
                        (response.code == 500 && parsedObj.bool("rolled_back") == true)
                    )
                if (!isStructuredOutcome) {
                    throw IOException("Bridge HTTP ${response.code}: ${bodyStr.take(300)}")
                }
                val obj = parsedObj!!
                val reloadedCount = (obj["extensions_reloaded"] as? JsonArray)?.size ?: 0
                BridgeUpdateApplyResult(
                    applied = obj.bool("applied") ?: false,
                    status = obj.str("status") ?: if (response.isSuccessful) "ok" else "error",
                    confirmationRequired = obj.bool("confirmation_required") ?: false,
                    restarting = obj.bool("restarting") ?: (obj.str("status") == "restarting"),
                    rolledBack = obj.bool("rolled_back") ?: false,
                    fromVersion = obj.str("from_version") ?: obj.str("current_version"),
                    toVersion = obj.str("to_version"),
                    fromSha = obj.str("from_sha") ?: obj.str("current_sha"),
                    toSha = obj.str("to_sha"),
                    targetRef = obj.str("target_ref"),
                    blockingReasons = obj.strList("blocking_reasons"),
                    extensionsReloadedCount = reloadedCount,
                    extensionWarnings = obj.strList("extension_warnings"),
                    message = obj.str("message"),
                    error = obj.str("error"),
                    bridgeId = bridgeId,
                    bridgeName = bridgeName
                )
            }
        }
    }

    suspend fun fetchVoicePreviewBytes(
        voiceName: String,
        text: String? = null,
        refresh: Boolean = false
    ): Result<ByteArray> = withContext(Dispatchers.IO) {
        runCatching {
            val origin = resolveOrigin()
            val urlBuilder = origin.newBuilder()
                .addPathSegment("api")
                .addPathSegment("v1")
                .addPathSegment("voices")
                .addPathSegment(voiceName)
                .addPathSegment("preview")
            if (!text.isNullOrBlank()) {
                urlBuilder.addQueryParameter("text", text)
            }
            if (refresh) {
                urlBuilder.addQueryParameter("refresh", "true")
            }
            val extraHeaders = buildMap {
                geminiApiKeyProvider()?.takeIf { it.isNotBlank() }?.let {
                    put("X-Gemini-Api-Key", it)
                }
            }
            val request = buildVerifiedRequest(
                origin = origin,
                url = urlBuilder.build(),
                method = "GET",
                extraHeaders = extraHeaders
            )
            client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    val err = response.body?.string().orEmpty().take(200)
                    throw IOException("Voice preview HTTP ${response.code}: $err")
                }
                response.body?.bytes() ?: throw IOException("Empty voice preview body")
            }
        }
    }

    // ---- JSON parsing helpers ----

    private fun JsonObject.toBridgeJob(): BridgeJob? {
        val jobId = str("job_id") ?: str("id") ?: return null
        return BridgeJob(
            jobId = jobId,
            agent = str("agent").orEmpty(),
            status = str("status") ?: "unknown",
            elapsedSeconds = dbl("elapsed_seconds") ?: 0.0,
            taskPreview = str("task_preview") ?: str("prompt")?.take(80).orEmpty(),
            currentStep = str("current_step"),
            stepsCompleted = int("steps_completed") ?: int("step_count") ?: 0,
            summary = str("summary") ?: str("spoken_summary"),
            rawOutput = str("raw_output"),
            error = str("error"),
            skills = strList("skills"),
            bridgeId = bridgeId,
            bridgeName = bridgeName
        )
    }

    private fun JsonObject?.toConfigChanges(): Map<String, BridgeConfigChange> {
        if (this == null) return emptyMap()
        return buildMap {
            for ((k, elem) in this@toConfigChanges) {
                val item = elem as? JsonObject ?: continue
                put(k, BridgeConfigChange(oldValue = item["old"], newValue = item["new"]))
            }
        }
    }

    private fun JsonArray?.toBrowserExtensions(): List<ConnectedBrowserExtension> {
        if (this == null) return emptyList()
        return mapNotNull { elem ->
            val item = elem as? JsonObject ?: return@mapNotNull null
            val cid = item.str("clientId") ?: item.str("client_id") ?: return@mapNotNull null
            ConnectedBrowserExtension(
                clientId = cid,
                extensionVersion = item.str("extensionVersion") ?: item.str("extension_version") ?: "unknown",
                repoVersion = item.str("repoVersion") ?: item.str("repo_version"),
                stale = item.bool("stale") ?: false
            )
        }
    }

    private fun JsonObject.str(key: String): String? =
        (this[key] as? kotlinx.serialization.json.JsonPrimitive)?.contentOrNull

    private fun JsonObject.bool(key: String): Boolean? =
        (this[key] as? kotlinx.serialization.json.JsonPrimitive)?.booleanOrNull

    private fun JsonObject.int(key: String): Int? =
        (this[key] as? kotlinx.serialization.json.JsonPrimitive)?.intOrNull

    private fun JsonObject.dbl(key: String): Double? =
        (this[key] as? kotlinx.serialization.json.JsonPrimitive)?.doubleOrNull

    private fun JsonObject.strList(key: String): List<String> =
        (this[key] as? JsonArray)?.mapNotNull { it.jsonPrimitive.contentOrNull } ?: emptyList()
}
