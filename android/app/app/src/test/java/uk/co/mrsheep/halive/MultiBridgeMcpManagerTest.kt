package uk.co.mrsheep.halive

import android.content.Context
import android.content.SharedPreferences
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.mockito.Mockito.mock
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.services.mcp.BridgeConnectionState
import uk.co.mrsheep.halive.services.mcp.BridgeMcpEndpoint
import uk.co.mrsheep.halive.services.mcp.FleetUpdateNotification
import uk.co.mrsheep.halive.services.mcp.McpInputSchema
import uk.co.mrsheep.halive.services.mcp.McpProperty
import uk.co.mrsheep.halive.services.mcp.McpTool
import uk.co.mrsheep.halive.services.mcp.MultiBridgeMcpManager
import uk.co.mrsheep.halive.services.mcp.ToolCallResult
import uk.co.mrsheep.halive.services.mcp.ToolContent

/**
 * Unit tests for Issue #60 simultaneous multi-bridge support:
 * - Legacy single-bridge config migration
 * - MultiBridgeMcpManager parallel connect & partial-offline resilience
 * - Tool deduplication & bridge parameter injection
 * - Parallel fan-out (list_agents, list_sessions, check_status) & deterministic routing
 * - Dynamic hot-attach/detach & merged serverInstructions
 */
class MultiBridgeMcpManagerTest {

    private val json = Json { ignoreUnknownKeys = true }

    @After
    fun tearDown() {
        FleetConfig.setPrefsForTesting(null)
    }

    private class FakeEndpoint(
        override val bridgeId: String,
        override val bridgeName: String,
        override val currentSessionId: String,
        override val serverInstructions: String? = null,
        private val shouldFailConnect: Boolean = false,
        private val tools: List<McpTool> = defaultTools(),
        private val handler: (String, Map<String, JsonElement>) -> ToolCallResult
    ) : BridgeMcpEndpoint {
        override var isConnected: Boolean = false
            private set
        var shutdownCalled = false
        val receivedCalls = mutableListOf<Pair<String, Map<String, JsonElement>>>()

        override suspend fun connect(): Boolean {
            if (shouldFailConnect) throw IllegalStateException("Connection refused")
            isConnected = true
            return true
        }

        override fun shutdown() {
            isConnected = false
            shutdownCalled = true
        }

        override suspend fun getTools(): List<McpTool> = tools

        override suspend fun callTool(name: String, arguments: Map<String, JsonElement>): ToolCallResult {
            receivedCalls.add(name to arguments)
            return handler(name, arguments)
        }
    }

    private fun bridge(id: String, name: String, url: String) = FleetConfig.PairedBridge(
        bridgeId = id,
        name = name,
        url = url,
        bridgePubkey = "pubkey_$id",
        pairedAt = 1700000000L,
        enabled = true
    )

    @Test
    fun legacySingleBridgeConfigMigratesCleanlyIntoMultiBridgeRegistry() {
        val ctx = mock(Context::class.java)
        val prefs = InMemorySharedPreferences()
        prefs.edit()
            .putString(FleetConfig.KEY_BASE_URL, "https://legacy-host.example.ts.net:8765")
            .putString(FleetConfig.KEY_BEARER_TOKEN, "legacy-secret-tok")
            .putString(FleetConfig.KEY_LOCAL_URL, FleetConfig.LOCAL_LOOPBACK_URL)
            .apply()
        FleetConfig.setPrefsForTesting(prefs)

        val migrated = FleetConfig.getPairedBridges(ctx)
        assertEquals(2, migrated.size)
        assertTrue(migrated.all { it.enabled })
        assertTrue(migrated.any { it.url == "https://legacy-host.example.ts.net:8765" && it.bearerToken == "legacy-secret-tok" })
        val localMigrated = migrated.firstOrNull { it.url == FleetConfig.LOCAL_LOOPBACK_URL }
        assertNotNull(localMigrated)
        assertEquals(FleetConfig.LEGACY_LOCAL_BRIDGE_ID, localMigrated!!.bridgeId)
        assertEquals("Local Bridge", localMigrated.name)
    }

    @Test
    fun legacyPersistedTermuxJsonDeserializesAndManualLoopbackUsesGenericName() {
        val ctx = mock(Context::class.java)
        val prefs = InMemorySharedPreferences()
        val legacyJson = """
            [
              {
                "bridgeId": "local_termux",
                "name": "Local Termux",
                "url": "http://127.0.0.1:8765",
                "bridgePubkey": "",
                "pairedAt": 1700000000,
                "enabled": true,
                "legacyUnknownPreset": "termux"
              }
            ]
        """.trimIndent()
        prefs.edit()
            .putBoolean("fleet_multi_bridge_migrated_v1", true)
            .putString("fleet_paired_bridges_json", legacyJson)
            .apply()
        FleetConfig.setPrefsForTesting(prefs)

        val loaded = FleetConfig.getPairedBridges(ctx)
        assertEquals(1, loaded.size)
        assertEquals("local_termux", loaded.first().bridgeId)
        assertEquals("http://127.0.0.1:8765", loaded.first().url)

        // Fresh manual loopback entry uses generic Local Bridge naming instead of Local Termux
        FleetConfig.clearConfig(ctx)
        val added = FleetConfig.addManualBridge(ctx, "", FleetConfig.LOCAL_LOOPBACK_URL, null)
        assertEquals(FleetConfig.LOCAL_LOOPBACK_BRIDGE_ID, added.bridgeId)
        assertEquals("Local Bridge", added.name)
        assertEquals(FleetConfig.LOCAL_LOOPBACK_URL, added.url)
    }

    @Test
    fun connectAllSucceedsWithPartialOfflineAndDeduplicatesTools() = runBlocking {
        val b1 = bridge("brg_mac", "Studio Mac", "https://mac.example")
        val b2 = bridge("brg_linux", "Linux Box", "https://linux.example")
        val b3 = bridge("brg_offline", "Offline Box", "https://off.example")

        val endpoints = mapOf(
            "brg_mac" to FakeEndpoint("brg_mac", "Studio Mac", "sess_mac", "Mac instructions") { name, _ ->
                if (name == "list_agents") ok("""{"agents":[{"name":"mac-coder","aliases":["mac"]}]}""")
                else ok("""{"ok":true}""")
            },
            "brg_linux" to FakeEndpoint("brg_linux", "Linux Box", "sess_linux", "Linux instructions") { name, _ ->
                if (name == "list_agents") ok("""{"agents":[{"name":"linux-ops","aliases":["ops"]}]}""")
                else ok("""{"ok":true}""")
            },
            "brg_offline" to FakeEndpoint("brg_offline", "Offline Box", "sess_off", shouldFailConnect = true) { _, _ ->
                ok("""{}""")
            }
        )

        val manager = MultiBridgeMcpManager { endpoints.getValue(it.bridgeId) }
        val states = manager.connectAll(listOf(b1, b2, b3))

        assertEquals(2, states.count { it.state == BridgeConnectionState.CONNECTED })
        assertEquals(1, states.count { it.state == BridgeConnectionState.OFFLINE })
        assertEquals(2, manager.connectedSessionTargets().size)

        val tools = manager.getTools()
        assertEquals(tools.size, tools.map { it.name }.distinct().size)
        val dispatchTool = tools.first { it.name == "dispatch_task" }
        assertTrue(dispatchTool.inputSchema.properties?.containsKey("bridge") == true)

        val mergedInstructions = manager.mergedServerInstructions().orEmpty()
        assertTrue(mergedInstructions.contains("Studio Mac"))
        assertTrue(mergedInstructions.contains("Linux Box"))
        assertTrue(mergedInstructions.contains("Mac instructions"))
        assertTrue(mergedInstructions.contains("Linux instructions"))
    }

    @Test
    fun fanOutListAgentsAndDeterministicDispatchRouting() = runBlocking {
        val b1 = bridge("brg_mac", "Studio Mac", "https://mac.example")
        val b2 = bridge("brg_linux", "Linux Box", "https://linux.example")

        val ep1 = FakeEndpoint("brg_mac", "Studio Mac", "sess_mac") { name, args ->
            when (name) {
                "list_agents" -> ok("""{"agents":[{"name":"agy","aliases":[]},{"name":"mac-only","aliases":["m"]}]}""")
                "dispatch_task" -> ok("""{"job_id":"job_mac_1","handle":"S1","agent":"${args["agent"]?.jsonPrimitive?.content}"}""")
                else -> ok("""{"ok":true}""")
            }
        }
        val ep2 = FakeEndpoint("brg_linux", "Linux Box", "sess_linux") { name, args ->
            when (name) {
                "list_agents" -> ok("""{"agents":[{"name":"agy","aliases":[]},{"name":"linux-only","aliases":["l"]}]}""")
                "dispatch_task" -> ok("""{"job_id":"job_lin_1","handle":"S1","agent":"${args["agent"]?.jsonPrimitive?.content}"}""")
                else -> ok("""{"ok":true}""")
            }
        }

        val manager = MultiBridgeMcpManager { if (it.bridgeId == "brg_mac") ep1 else ep2 }
        manager.connectAll(listOf(b1, b2))

        // 1. list_agents fans out and attributes bridge_id & bridge_name
        val agentsRes = manager.callTool("list_agents", emptyMap())
        assertFalse(agentsRes.isError == true)
        val agentsArr = json.parseToJsonElement(agentsRes.content.first().text!!).jsonObject["agents"]!!.jsonArray
        assertEquals(4, agentsArr.size)
        assertTrue(agentsArr.any { it.jsonObject["name"]?.jsonPrimitive?.content == "mac-only" && it.jsonObject["bridge_name"]?.jsonPrimitive?.content == "Studio Mac" })
        assertTrue(agentsArr.any { it.jsonObject["name"]?.jsonPrimitive?.content == "linux-only" && it.jsonObject["bridge_name"]?.jsonPrimitive?.content == "Linux Box" })

        // 2. Unique agent routes deterministically without needing 'bridge' param
        val uniqueRes = manager.callTool("dispatch_task", mapOf("agent" to JsonPrimitive("linux-only"), "task" to JsonPrimitive("check logs")))
        assertFalse(uniqueRes.isError == true)
        assertEquals(1, ep2.receivedCalls.count { it.first == "dispatch_task" })
        assertEquals(0, ep1.receivedCalls.count { it.first == "dispatch_task" })

        // 3. Ambiguous agent ('agy' on both bridges) returns clear disambiguation error
        val ambiguousRes = manager.callTool("dispatch_task", mapOf("agent" to JsonPrimitive("agy"), "task" to JsonPrimitive("build")))
        assertTrue(ambiguousRes.isError == true)
        assertTrue(ambiguousRes.content.first().text!!.contains("multiple connected bridges"))

        // 4. Explicit 'bridge' param routes directly and strips 'bridge' before forwarding
        val targetedRes = manager.callTool(
            "dispatch_task",
            mapOf("agent" to JsonPrimitive("agy"), "task" to JsonPrimitive("build"), "bridge" to JsonPrimitive("Studio Mac"))
        )
        assertFalse(targetedRes.isError == true)
        val forwarded = ep1.receivedCalls.last { it.first == "dispatch_task" }
        assertFalse(forwarded.second.containsKey("bridge"))
    }

    @Test
    fun collidingShortHandlesDisambiguateAndSyncBridgesHotAttachesAndDetaches() = runBlocking {
        val b1 = bridge("brg_mac", "Studio Mac", "https://mac.example")
        val b2 = bridge("brg_linux", "Linux Box", "https://linux.example")

        val ep1 = FakeEndpoint("brg_mac", "Studio Mac", "sess_mac") { name, _ ->
            when (name) {
                "list_sessions" -> ok("""{"sessions":[{"job_id":"j1","handle":"S1","status":"running"}]}""")
                "check_status" -> ok("""{"job_id":"j1","handle":"S1","status":"running","owner":"mac"}""")
                else -> ok("""{"ok":true}""")
            }
        }
        val ep2 = FakeEndpoint("brg_linux", "Linux Box", "sess_linux") { name, _ ->
            when (name) {
                "list_sessions" -> ok("""{"sessions":[{"job_id":"j2","handle":"S1","status":"completed"}]}""")
                "check_status" -> ok("""{"job_id":"j2","handle":"S1","status":"completed","owner":"linux"}""")
                else -> ok("""{"ok":true}""")
            }
        }

        val manager = MultiBridgeMcpManager { if (it.bridgeId == "brg_mac") ep1 else ep2 }
        manager.connectAll(listOf(b1))
        assertEquals(1, manager.connectedBridgeInfos().size)

        // Hot-attach b2 mid-session
        manager.syncBridges(listOf(b1, b2))
        assertEquals(2, manager.connectedBridgeInfos().size)

        // Colliding handle S1 produces qualified_handle on both entries
        val sessionsRes = manager.callTool("list_sessions", emptyMap())
        val sessionsArr = json.parseToJsonElement(sessionsRes.content.first().text!!).jsonObject["sessions"]!!.jsonArray
        assertEquals(2, sessionsArr.size)
        assertTrue(sessionsArr.any { it.jsonObject["qualified_handle"]?.jsonPrimitive?.content == "Studio Mac:S1" })
        assertTrue(sessionsArr.any { it.jsonObject["qualified_handle"]?.jsonPrimitive?.content == "Linux Box:S1" })

        // check_status with job_id routes directly to Linux Box
        val statusRes = manager.callTool("check_status", mapOf("job_id" to JsonPrimitive("j2")))
        assertTrue(statusRes.content.first().text!!.contains("\"owner\":\"linux\""))

        // Hot-detach b1 mid-session
        manager.syncBridges(listOf(b2))
        assertTrue(ep1.shutdownCalled)
        assertEquals(listOf("brg_linux"), manager.connectedBridgeInfos().map { it.bridgeId })

        // FleetUpdateNotification includes bridgeName in voice formatting
        val notif = FleetUpdateNotification(
            jobId = "j2",
            handle = "S1",
            agent = "agy",
            status = "completed",
            title = "Build",
            branch = "main",
            conversationId = null,
            summary = "Build green",
            bridgeId = "brg_linux",
            bridgeName = "Linux Box"
        )
        assertTrue(notif.formatForVoice().startsWith("[Fleet update | Linux Box | S1 | agy | completed]:"))
    }

    @Test
    fun browserStatusFansOutAndBrowserToolsAutoRouteToConnectedBrowserBridge() = runBlocking {
        val b1 = bridge("brg_headless", "Headless Box", "https://headless.example")
        val b2 = bridge("brg_laptop", "Laptop", "https://laptop.example")

        val browserTools = defaultTools() + listOf(
            McpTool("browser_status", "Browser status", McpInputSchema("object", emptyMap())),
            McpTool("browser_inspect", "Browser inspect", McpInputSchema("object", mapOf("tab_id" to McpProperty("integer", "Tab")))),
            McpTool("browser_command", "Browser command", McpInputSchema("object", mapOf("method" to McpProperty("string", "Method"))))
        )

        val epHeadless = FakeEndpoint("brg_headless", "Headless Box", "sess_h", tools = browserTools) { name, _ ->
            when (name) {
                "browser_status" -> ok("""{"connected":false,"clients":[]}""")
                "browser_inspect", "browser_command" -> ToolCallResult(
                    isError = true,
                    content = listOf(ToolContent(type = "text", text = """{"error":"No browser extension connected","code":"NO_EXTENSION"}"""))
                )
                else -> ok("""{"ok":true}""")
            }
        }
        val epLaptop = FakeEndpoint("brg_laptop", "Laptop", "sess_l", tools = browserTools) { name, _ ->
            when (name) {
                "browser_status" -> ok(
                    """{"connected":true,"clients":[{"clientId":"pax-ext-1","sessionId":"s1"}],"tabs":{"tabs":[{"id":42,"title":"RayNeo","url":"https://rayneo.com","active":true}]}}"""
                )
                "browser_inspect" -> ok("""{"title":"RayNeo","url":"https://rayneo.com","text":"Smart glasses"}""")
                "browser_command" -> ok("""{"ok":true,"method":"tabs.list","result":{"tabs":[]}}""")
                else -> ok("""{"ok":true}""")
            }
        }

        val manager = MultiBridgeMcpManager { if (it.bridgeId == "brg_headless") epHeadless else epLaptop }
        manager.connectAll(listOf(b1, b2))

        // 1. browser_inspect gets optional `bridge` param injected
        val tools = manager.getTools()
        assertTrue(tools.first { it.name == "browser_inspect" }.inputSchema.properties?.containsKey("bridge") == true)

        // 2. browser_inspect auto-discovers and routes to Laptop even before browser_status is called
        val inspectRes = manager.callTool("browser_inspect", emptyMap())
        assertFalse(inspectRes.isError == true)
        val inspectJson = json.parseToJsonElement(inspectRes.content.first().text!!).jsonObject
        assertEquals("RayNeo", inspectJson["title"]?.jsonPrimitive?.content)
        assertEquals("Laptop", inspectJson["bridge_name"]?.jsonPrimitive?.content)
        assertEquals(0, epHeadless.receivedCalls.count { it.first == "browser_inspect" })
        assertEquals(1, epLaptop.receivedCalls.count { it.first == "browser_inspect" })

        // 3. browser_status fans out across both bridges and reports connected=true with bridge attribution
        val statusRes = manager.callTool("browser_status", emptyMap())
        assertFalse(statusRes.isError == true)
        val statusJson = json.parseToJsonElement(statusRes.content.first().text!!).jsonObject
        assertEquals("true", statusJson["connected"]?.jsonPrimitive?.content)
        val clients = statusJson["clients"]!!.jsonArray
        assertEquals(1, clients.size)
        assertEquals("pax-ext-1", clients[0].jsonObject["clientId"]?.jsonPrimitive?.content)
        assertEquals("Laptop", clients[0].jsonObject["bridge_name"]?.jsonPrimitive?.content)
        val tabs = statusJson["tabs"]!!.jsonArray
        assertEquals(1, tabs.size)
        assertEquals("Laptop", tabs[0].jsonObject["bridge_name"]?.jsonPrimitive?.content)

        // 4. browser_command routes cleanly to Laptop without explicit bridge
        val cmdRes = manager.callTool("browser_command", mapOf("method" to JsonPrimitive("tabs.list")))
        assertFalse(cmdRes.isError == true)
        assertEquals(1, epLaptop.receivedCalls.count { it.first == "browser_command" })
        assertEquals(0, epHeadless.receivedCalls.count { it.first == "browser_command" })
    }

    @Test
    fun browserToolsDisambiguateWhenMultipleBridgesHaveConnectedBrowsers() = runBlocking {
        val b1 = bridge("brg_a", "Machine A", "https://a.example")
        val b2 = bridge("brg_b", "Machine B", "https://b.example")

        val epA = FakeEndpoint("brg_a", "Machine A", "sess_a") { name, _ ->
            when (name) {
                "browser_status" -> ok("""{"connected":true,"clients":[{"clientId":"ext-a"}]}""")
                "browser_inspect" -> ok("""{"title":"Tab A","url":"https://a.example"}""")
                else -> ok("""{"ok":true}""")
            }
        }
        val epB = FakeEndpoint("brg_b", "Machine B", "sess_b") { name, _ ->
            when (name) {
                "browser_status" -> ok("""{"connected":true,"clients":[{"clientId":"ext-b"}]}""")
                "browser_inspect" -> ok("""{"title":"Tab B","url":"https://b.example"}""")
                else -> ok("""{"ok":true}""")
            }
        }

        val manager = MultiBridgeMcpManager { if (it.bridgeId == "brg_a") epA else epB }
        manager.connectAll(listOf(b1, b2))

        // Ambiguous without bridge or client_id
        val ambig = manager.callTool("browser_inspect", emptyMap())
        assertTrue(ambig.isError == true)
        assertTrue(ambig.content.first().text!!.contains("Multiple connected bridges"))

        // Disambiguated by client_id
        val byClient = manager.callTool("browser_inspect", mapOf("client_id" to JsonPrimitive("ext-b")))
        assertFalse(byClient.isError == true)
        assertTrue(byClient.content.first().text!!.contains("Tab B"))

        // Disambiguated by explicit bridge parameter
        val byBridge = manager.callTool("browser_inspect", mapOf("bridge" to JsonPrimitive("Machine A")))
        assertFalse(byBridge.isError == true)
        assertTrue(byBridge.content.first().text!!.contains("Tab A"))
    }

    @Test
    fun bridgeConfigToolsInjectBridgeParamAndRouteToTargetedBridge() = runBlocking {
        val b1 = bridge("brg_mac", "Studio Mac", "https://mac.example")
        val b2 = bridge("brg_linux", "Linux Box", "https://linux.example")

        val configTools = defaultTools() + listOf(
            McpTool("get_bridge_config", "Get config", McpInputSchema("object", emptyMap())),
            McpTool(
                "update_bridge_config",
                "Update config",
                McpInputSchema("object", mapOf("updates" to McpProperty("object", "Updates")))
            ),
            McpTool("reset_bridge_config", "Reset config", McpInputSchema("object", emptyMap())),
            McpTool(
                "manage_fleet_agents",
                "Manage agents",
                McpInputSchema("object", mapOf("action" to McpProperty("string", "Action")))
            )
        )

        val epMac = FakeEndpoint("brg_mac", "Studio Mac", "sess_mac", tools = configTools) { name, _ ->
            when (name) {
                "get_bridge_config" -> ok("""{"effective":{"agy_timeout_sec":600},"overrides":{}}""")
                "update_bridge_config" -> ok("""{"applied":true,"apply_mode":"hot_apply","effective":{"agy_timeout_sec":1800}}""")
                "reset_bridge_config" -> ok("""{"applied":true,"reset_keys":["agy_timeout_sec"]}""")
                else -> ok("""{"ok":true}""")
            }
        }
        val epLinux = FakeEndpoint("brg_linux", "Linux Box", "sess_linux", tools = configTools) { name, _ ->
            when (name) {
                "get_bridge_config" -> ok("""{"effective":{"agy_timeout_sec":1800},"overrides":{"agy_timeout_sec":1800}}""")
                "update_bridge_config" -> ok("""{"applied":true,"apply_mode":"hot_apply","effective":{"agy_timeout_sec":1800}}""")
                "reset_bridge_config" -> ok("""{"applied":true,"reset_keys":["agy_timeout_sec"]}""")
                else -> ok("""{"ok":true}""")
            }
        }

        val manager = MultiBridgeMcpManager { if (it.bridgeId == "brg_mac") epMac else epLinux }
        manager.connectAll(listOf(b1, b2))

        val tools = manager.getTools().associateBy { it.name }
        for (toolName in listOf("get_bridge_config", "update_bridge_config", "reset_bridge_config", "manage_fleet_agents")) {
            assertTrue(
                "$toolName should declare optional bridge parameter",
                tools[toolName]?.inputSchema?.properties?.containsKey("bridge") == true
            )
        }

        // Targeted update_bridge_config routes only to Linux Box and strips 'bridge' before forwarding
        val updRes = manager.callTool(
            "update_bridge_config",
            mapOf(
                "bridge" to JsonPrimitive("Linux Box"),
                "updates" to json.parseToJsonElement("""{"agy_timeout_sec":1800}""")
            )
        )
        assertFalse(updRes.isError == true)
        val updJson = json.parseToJsonElement(updRes.content.first().text!!).jsonObject
        assertEquals("brg_linux", updJson["bridge_id"]?.jsonPrimitive?.content)
        assertEquals("Linux Box", updJson["bridge_name"]?.jsonPrimitive?.content)
        assertEquals(0, epMac.receivedCalls.count { it.first == "update_bridge_config" })
        val forwarded = epLinux.receivedCalls.single { it.first == "update_bridge_config" }
        assertFalse(forwarded.second.containsKey("bridge"))
        assertTrue(forwarded.second.containsKey("updates"))

        // Targeted get_bridge_config routes only to Studio Mac
        val getRes = manager.callTool(
            "get_bridge_config",
            mapOf("bridge" to JsonPrimitive("brg_mac"))
        )
        assertFalse(getRes.isError == true)
        val getJson = json.parseToJsonElement(getRes.content.first().text!!).jsonObject
        assertEquals("Studio Mac", getJson["bridge_name"]?.jsonPrimitive?.content)
        assertEquals(1, epMac.receivedCalls.count { it.first == "get_bridge_config" })
        assertEquals(0, epLinux.receivedCalls.count { it.first == "get_bridge_config" })
    }

    @Test
    fun checkBridgeUpdatesFansOutAndUpdateBridgeRoutesSpecificOrAllOutdatedSequentially() = runBlocking {
        val b1 = bridge("brg_mac", "Studio Mac", "https://mac.example")
        val b2 = bridge("brg_linux", "Linux Box", "https://linux.example")
        val b3 = bridge("brg_pi", "Pi Box", "https://pi.example")

        val updateTools = defaultTools() + listOf(
            McpTool("check_bridge_updates", "Check updates", McpInputSchema("object", emptyMap())),
            McpTool(
                "update_bridge",
                "Apply update",
                McpInputSchema("object", mapOf("confirmed" to McpProperty("boolean", "Confirmed")))
            )
        )

        val updateOrder = mutableListOf<String>()

        val epMac = FakeEndpoint("brg_mac", "Studio Mac", "sess_mac", tools = updateTools) { name, _ ->
            when (name) {
                "check_bridge_updates" -> ok(
                    """{"current_version":"0.4.0","latest_version":"0.4.0","update_available":false,"commits_behind":0}"""
                )
                "update_bridge" -> {
                    updateOrder.add("mac")
                    ok("""{"applied":false,"status":"up_to_date"}""")
                }
                else -> ok("""{"ok":true}""")
            }
        }
        val epLinux = FakeEndpoint("brg_linux", "Linux Box", "sess_linux", tools = updateTools) { name, _ ->
            when (name) {
                "check_bridge_updates" -> ok(
                    """{"current_version":"0.4.0","latest_version":"0.4.1","update_available":true,"commits_behind":2}"""
                )
                "update_bridge" -> {
                    updateOrder.add("linux")
                    ok("""{"applied":true,"status":"restarting","from_version":"0.4.0","to_version":"0.4.1"}""")
                }
                else -> ok("""{"ok":true}""")
            }
        }
        val epPi = FakeEndpoint("brg_pi", "Pi Box", "sess_pi", tools = updateTools) { name, _ ->
            when (name) {
                "check_bridge_updates" -> ok(
                    """{"current_version":"0.3.9","latest_version":"0.4.1","update_available":true,"commits_behind":5}"""
                )
                "update_bridge" -> {
                    updateOrder.add("pi")
                    ok("""{"applied":true,"status":"restarting","from_version":"0.3.9","to_version":"0.4.1"}""")
                }
                else -> ok("""{"ok":true}""")
            }
        }

        val manager = MultiBridgeMcpManager {
            when (it.bridgeId) {
                "brg_mac" -> epMac
                "brg_linux" -> epLinux
                else -> epPi
            }
        }
        manager.connectAll(listOf(b1, b2, b3))

        // 1. Both update tools get optional `bridge` parameter injected
        val tools = manager.getTools()
        assertTrue(tools.first { it.name == "check_bridge_updates" }.inputSchema.properties?.containsKey("bridge") == true)
        assertTrue(tools.first { it.name == "update_bridge" }.inputSchema.properties?.containsKey("bridge") == true)

        // 2. check_bridge_updates fans out across all 3 bridges with attribution
        val chkRes = manager.callTool("check_bridge_updates", mapOf("refresh" to JsonPrimitive(true)))
        assertFalse(chkRes.isError == true)
        val chkJson = json.parseToJsonElement(chkRes.content.first().text!!).jsonObject
        assertEquals("3", chkJson["bridge_count"]?.jsonPrimitive?.content)
        assertEquals("2", chkJson["outdated_count"]?.jsonPrimitive?.content)
        assertEquals("true", chkJson["any_update_available"]?.jsonPrimitive?.content)
        val bridgesArr = chkJson["bridges"]!!.jsonArray
        assertEquals(3, bridgesArr.size)
        assertTrue(bridgesArr.any { it.jsonObject["bridge_id"]?.jsonPrimitive?.content == "brg_linux" && it.jsonObject["bridge_name"]?.jsonPrimitive?.content == "Linux Box" })

        // 3. update_bridge without `bridge` requires disambiguation when multiple bridges are connected
        val ambig = manager.callTool("update_bridge", mapOf("confirmed" to JsonPrimitive(true)))
        assertTrue(ambig.isError == true)
        assertTrue(ambig.content.first().text!!.contains("Specify the 'bridge' parameter"))

        // 4. update_bridge targeting a specific bridge forwards only to that bridge and strips `bridge`
        val singleRes = manager.callTool(
            "update_bridge",
            mapOf("bridge" to JsonPrimitive("Linux Box"), "confirmed" to JsonPrimitive(true))
        )
        assertFalse(singleRes.isError == true)
        assertEquals(listOf("linux"), updateOrder)
        val linuxCall = epLinux.receivedCalls.last { it.first == "update_bridge" }
        assertFalse(linuxCall.second.containsKey("bridge"))

        // 5. update_bridge with bridge="all" and confirmed=false gates confirmation without updating
        updateOrder.clear()
        val gateAll = manager.callTool(
            "update_bridge",
            mapOf("bridge" to JsonPrimitive("all"), "confirmed" to JsonPrimitive(false))
        )
        assertFalse(gateAll.isError == true)
        val gateJson = json.parseToJsonElement(gateAll.content.first().text!!).jsonObject
        assertEquals("true", gateJson["confirmation_required"]?.jsonPrimitive?.content)
        assertEquals(2, gateJson["target_bridges"]!!.jsonArray.size)
        assertEquals(1, gateJson["skipped"]!!.jsonArray.size)
        assertTrue(updateOrder.isEmpty())

        // 6. update_bridge with bridge="all" and confirmed=true updates only outdated bridges sequentially
        val applyAll = manager.callTool(
            "update_bridge",
            mapOf("bridge" to JsonPrimitive("all"), "confirmed" to JsonPrimitive(true))
        )
        assertFalse(applyAll.isError == true)
        val applyJson = json.parseToJsonElement(applyAll.content.first().text!!).jsonObject
        assertEquals("2", applyJson["updated_count"]?.jsonPrimitive?.content)
        assertEquals(2, applyJson["results"]!!.jsonArray.size)
        assertEquals(1, applyJson["skipped"]!!.jsonArray.size)
        assertEquals(setOf("linux", "pi"), updateOrder.toSet())
        assertEquals(0, epMac.receivedCalls.count { it.first == "update_bridge" })
    }

    companion object {
        private fun ok(text: String) = ToolCallResult(
            isError = false,
            content = listOf(ToolContent(type = "text", text = text))
        )

        private fun defaultTools(): List<McpTool> = listOf(
            McpTool("list_agents", "List agents", McpInputSchema("object", emptyMap())),
            McpTool("list_sessions", "List sessions", McpInputSchema("object", emptyMap())),
            McpTool(
                "dispatch_task",
                "Dispatch task",
                McpInputSchema("object", mapOf("agent" to McpProperty("string", "Agent"), "task" to McpProperty("string", "Task")))
            ),
            McpTool("check_status", "Check status", McpInputSchema("object", mapOf("job_id" to McpProperty("string", "Job"))))
        )
    }

    private class InMemorySharedPreferences : SharedPreferences {
        private val data = LinkedHashMap<String, Any?>()
        override fun getAll(): MutableMap<String, *> = LinkedHashMap(data)
        override fun getString(key: String?, defValue: String?): String? = (data[key] as? String) ?: defValue
        @Suppress("UNCHECKED_CAST")
        override fun getStringSet(key: String?, defValues: MutableSet<String>?): MutableSet<String>? =
            (data[key] as? Set<String>)?.toMutableSet() ?: defValues
        override fun getInt(key: String?, defValue: Int): Int = (data[key] as? Int) ?: defValue
        override fun getLong(key: String?, defValue: Long): Long = (data[key] as? Long) ?: defValue
        override fun getFloat(key: String?, defValue: Float): Float = (data[key] as? Float) ?: defValue
        override fun getBoolean(key: String?, defValue: Boolean): Boolean = (data[key] as? Boolean) ?: defValue
        override fun contains(key: String?): Boolean = data.containsKey(key)
        override fun registerOnSharedPreferenceChangeListener(listener: SharedPreferences.OnSharedPreferenceChangeListener?) {}
        override fun unregisterOnSharedPreferenceChangeListener(listener: SharedPreferences.OnSharedPreferenceChangeListener?) {}
        override fun edit(): SharedPreferences.Editor = object : SharedPreferences.Editor {
            private val pending = LinkedHashMap<String, Any?>()
            private var clearAll = false
            override fun putString(key: String?, value: String?): SharedPreferences.Editor { if (key != null) pending[key] = value; return this }
            override fun putStringSet(key: String?, values: MutableSet<String>?): SharedPreferences.Editor { if (key != null) pending[key] = values?.toSet(); return this }
            override fun putInt(key: String?, value: Int): SharedPreferences.Editor { if (key != null) pending[key] = value; return this }
            override fun putLong(key: String?, value: Long): SharedPreferences.Editor { if (key != null) pending[key] = value; return this }
            override fun putFloat(key: String?, value: Float): SharedPreferences.Editor { if (key != null) pending[key] = value; return this }
            override fun putBoolean(key: String?, value: Boolean): SharedPreferences.Editor { if (key != null) pending[key] = value; return this }
            override fun remove(key: String?): SharedPreferences.Editor { if (key != null) pending[key] = null; return this }
            override fun clear(): SharedPreferences.Editor { clearAll = true; return this }
            override fun commit(): Boolean { apply(); return true }
            override fun apply() {
                if (clearAll) data.clear()
                for ((k, v) in pending) { if (v == null) data.remove(k) else data[k] = v }
            }
        }
    }
}
