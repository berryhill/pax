package uk.co.mrsheep.halive

import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient

class FleetBridgeClientTest {

    private var lastMethod: String? = null
    private var lastPath: String? = null
    private var lastQuery: String? = null
    private var lastBody: String? = null
    private var nextStatus: Int = 200
    private var nextResponseBody: String = "{}"

    private fun newClient(): FleetBridgeClient {
        val httpClient = OkHttpClient.Builder()
            .addInterceptor { chain ->
                val req = chain.request()
                lastMethod = req.method
                lastPath = req.url.encodedPath
                lastQuery = req.url.encodedQuery
                lastBody = req.body?.let { body ->
                    val buf = Buffer()
                    body.writeTo(buf)
                    buf.readUtf8()
                }
                Response.Builder()
                    .request(req)
                    .protocol(Protocol.HTTP_1_1)
                    .code(nextStatus)
                    .message(if (nextStatus in 200..299) "OK" else "Error")
                    .body(nextResponseBody.toResponseBody("application/json; charset=utf-8".toMediaType()))
                    .build()
            }
            .build()

        return FleetBridgeClient(
            sharedHttpClient = httpClient,
            baseUrlProvider = { "http://127.0.0.1:8765" },
            bearerTokenProvider = { null },
            bridgeId = "brg_workstation",
            bridgeName = "Workstation"
        )
    }

    @Test
    fun getBridgeConfigParsesEffectiveDefaultsOverridesAndSchema() = runBlocking {
        nextStatus = 200
        nextResponseBody = """
            {
              "effective": {"agy_timeout_sec": 1800, "agy_effort": "high", "agy_skip_permissions": false},
              "defaults": {"agy_timeout_sec": 600, "agy_effort": "medium", "agy_skip_permissions": false},
              "overrides": {"agy_timeout_sec": 1800, "agy_effort": "high"},
              "schema": {
                "agy_timeout_sec": {"type": "int", "tier": 1, "requires_confirmation": false, "min": 60, "max": 7200, "description": "Timeout"},
                "agy_effort": {"type": "enum", "tier": 1, "requires_confirmation": false, "choices": ["low", "medium", "high"], "description": "Effort"},
                "agy_skip_permissions": {"type": "bool", "tier": 2, "requires_confirmation": true, "description": "Privileged"}
              }
            }
        """.trimIndent()

        val res = newClient().getBridgeConfig(listOf("agy_timeout_sec", "agy_effort"))
        assertTrue(res.isSuccess)
        assertEquals("GET", lastMethod)
        assertEquals("/api/v1/config", lastPath)
        assertEquals("keys=agy_timeout_sec%2Cagy_effort", lastQuery)

        val snap = res.getOrThrow()
        assertEquals(1800, snap.effective["agy_timeout_sec"]!!.jsonPrimitive.int)
        assertEquals(600, snap.defaults["agy_timeout_sec"]!!.jsonPrimitive.int)
        assertEquals(2, snap.overrides.size)
        assertEquals(1, snap.schema["agy_timeout_sec"]!!.tier)
        assertEquals(60.0, snap.schema["agy_timeout_sec"]!!.min!!, 0.01)
        assertEquals(listOf("low", "medium", "high"), snap.schema["agy_effort"]!!.choices)
        assertTrue(snap.schema["agy_skip_permissions"]!!.requiresConfirmation)
        assertEquals("brg_workstation", snap.bridgeId)
    }

    @Test
    fun updateBridgeConfigHandlesHotApplyAndTier2ConfirmationGate() = runBlocking {
        val client = newClient()

        // Tier-1 hot apply
        nextStatus = 200
        nextResponseBody = """
            {
              "applied": true,
              "apply_mode": "hot_apply",
              "changes": {"agy_timeout_sec": {"old": 600, "new": 1800}},
              "effective": {"agy_timeout_sec": 1800},
              "overrides": {"agy_timeout_sec": 1800}
            }
        """.trimIndent()

        val appliedRes = client.updateBridgeConfig(mapOf("agy_timeout_sec" to JsonPrimitive(1800)))
        assertTrue(appliedRes.isSuccess)
        assertEquals("PATCH", lastMethod)
        assertEquals("/api/v1/config", lastPath)
        assertTrue(lastBody!!.contains("\"agy_timeout_sec\":1800"))
        assertTrue(lastBody!!.contains("\"confirmed\":false"))

        val applied = appliedRes.getOrThrow()
        assertTrue(applied.applied)
        assertFalse(applied.confirmationRequired)
        assertEquals(600, applied.changes["agy_timeout_sec"]!!.oldValue!!.jsonPrimitive.int)
        assertEquals(1800, applied.changes["agy_timeout_sec"]!!.newValue!!.jsonPrimitive.int)

        // Tier-2 unconfirmed gate
        nextStatus = 200
        nextResponseBody = """
            {
              "applied": false,
              "confirmation_required": true,
              "tier2_keys": ["agy_skip_permissions"],
              "message": "Requires confirmation"
            }
        """.trimIndent()

        val gatedRes = client.updateBridgeConfig(mapOf("agy_skip_permissions" to JsonPrimitive(true)), confirmed = false)
        assertTrue(gatedRes.isSuccess)
        val gated = gatedRes.getOrThrow()
        assertFalse(gated.applied)
        assertTrue(gated.confirmationRequired)
        assertEquals(listOf("agy_skip_permissions"), gated.tier2Keys)
        assertEquals("Requires confirmation", gated.message)
    }

    @Test
    fun resetBridgeConfigPostsKeysAndParsesResponse() = runBlocking {
        nextStatus = 200
        nextResponseBody = """
            {
              "reset_keys": ["agy_timeout_sec"],
              "changes": {"agy_timeout_sec": {"old": 1800, "new": 600}},
              "effective": {"agy_timeout_sec": 600},
              "overrides": {}
            }
        """.trimIndent()

        val res = newClient().resetBridgeConfig(listOf("agy_timeout_sec"))
        assertTrue(res.isSuccess)
        assertEquals("POST", lastMethod)
        assertEquals("/api/v1/config/reset", lastPath)
        assertTrue(lastBody!!.contains("\"keys\":[\"agy_timeout_sec\"]"))

        val reset = res.getOrThrow()
        assertEquals(listOf("agy_timeout_sec"), reset.resetKeys)
        assertEquals(600, reset.effective["agy_timeout_sec"]!!.jsonPrimitive.int)
        assertTrue(reset.overrides.isEmpty())
    }

    @Test
    fun getBridgeConfigPropagatesHttp422ForProtectedKeys() = runBlocking {
        nextStatus = 422
        nextResponseBody = """{"detail": "Setting 'bearer_token' is a protected Tier-0 secret."}"""

        val res = newClient().getBridgeConfig(listOf("bearer_token"))
        assertTrue(res.isFailure)
        assertTrue(res.exceptionOrNull()!!.message!!.contains("422"))
    }

    @Test
    fun testHealthParsesVersionGitMetadataAndBrowserExtensions() = runBlocking {
        nextStatus = 200
        nextResponseBody = """
            {
              "status": "ok",
              "server": {"name": "pax-fleet-bridge", "version": "0.4.0"},
              "git_sha": "5c653f6",
              "git_branch": "main",
              "git_dirty": false,
              "update_channel": "main",
              "install_mode": "git",
              "supervisor": "systemd",
              "browser_extensions": [
                {"clientId": "pax-ext-1", "extensionVersion": "0.4.0"}
              ],
              "bridge_id": "brg_workstation",
              "bridge_name": "Workstation",
              "active_jobs": 1,
              "skills_indexed": 7,
              "agents": [{"name": "agy"}]
            }
        """.trimIndent()

        val res = newClient().testHealth()
        assertTrue(res.isSuccess)
        val health = res.getOrThrow()
        assertTrue(health.ok)
        assertEquals("0.4.0", health.serverVersion)
        assertEquals("5c653f6", health.gitSha)
        assertEquals("main", health.gitBranch)
        assertFalse(health.gitDirty)
        assertEquals("main", health.updateChannel)
        assertEquals("git", health.installMode)
        assertEquals("systemd", health.supervisor)
        assertEquals(1, health.browserExtensions.size)
        assertEquals("pax-ext-1", health.browserExtensions[0].clientId)
        assertEquals("0.4.0", health.browserExtensions[0].extensionVersion)
    }

    @Test
    fun getBridgeUpdateStatusAndApplyBridgeUpdateParseResponses() = runBlocking {
        val client = newClient()

        nextStatus = 200
        nextResponseBody = """
            {
              "update_channel": "main",
              "install_mode": "git",
              "supervisor": "systemd",
              "current_version": "0.4.0",
              "current_sha": "5c653f6",
              "git_branch": "main",
              "git_dirty": false,
              "latest_version": "0.4.1",
              "latest_sha": "abc1234",
              "target_ref": "origin/main",
              "commits_behind": 2,
              "update_available": true,
              "summary": "2 commits behind origin/main",
              "recent_commits": ["abc1234 feat: new tool"],
              "can_update": true,
              "blocking_reasons": [],
              "active_jobs": 0,
              "active_rooms": 0,
              "repo_extension_version": "0.4.0",
              "browser_extensions": [
                {"clientId": "ext-1", "extensionVersion": "0.3.9", "repoVersion": "0.4.0", "stale": true}
              ],
              "extensions_stale": true,
              "cached": false
            }
        """.trimIndent()

        val statusRes = client.getBridgeUpdateStatus(refresh = true)
        assertTrue(statusRes.isSuccess)
        assertEquals("GET", lastMethod)
        assertEquals("/api/v1/update/status", lastPath)
        assertEquals("refresh=1", lastQuery)

        val status = statusRes.getOrThrow()
        assertTrue(status.updateAvailable)
        assertEquals("0.4.0", status.currentVersion)
        assertEquals("0.4.1", status.latestVersion)
        assertEquals(2, status.commitsBehind)
        assertTrue(status.extensionsStale)
        assertEquals(1, status.browserExtensions.size)
        assertTrue(status.browserExtensions[0].stale)

        // Apply with confirmed=true -> 202 restarting
        nextStatus = 202
        nextResponseBody = """
            {
              "applied": true,
              "status": "restarting",
              "from_version": "0.4.0",
              "to_version": "0.4.1",
              "from_sha": "5c653f6",
              "to_sha": "abc1234",
              "target_ref": "origin/main",
              "extensions_reloaded": [{"clientId": "ext-1", "ok": true}],
              "restarting": true
            }
        """.trimIndent()

        val applyRes = client.applyBridgeUpdate(
            target = "main",
            force = false,
            reloadExtensions = true,
            confirmed = true
        )
        assertTrue(applyRes.isSuccess)
        assertEquals("POST", lastMethod)
        assertEquals("/api/v1/update/apply", lastPath)
        assertTrue(lastBody!!.contains("\"confirmed\":true"))
        assertTrue(lastBody!!.contains("\"reload_extensions\":true"))

        val applied = applyRes.getOrThrow()
        assertTrue(applied.applied)
        assertTrue(applied.restarting)
        assertEquals("0.4.1", applied.toVersion)
        assertEquals("abc1234", applied.toSha)
        assertEquals(1, applied.extensionsReloadedCount)

        // Rollback 500 with structured JSON is parsed cleanly
        nextStatus = 500
        nextResponseBody = """
            {
              "applied": false,
              "status": "rolled_back",
              "rolled_back": true,
              "from_sha": "5c653f6",
              "error": "Smoke test failed; rolled back"
            }
        """.trimIndent()

        val rbRes = client.applyBridgeUpdate(confirmed = true)
        assertTrue(rbRes.isSuccess)
        val rb = rbRes.getOrThrow()
        assertFalse(rb.applied)
        assertTrue(rb.rolledBack)
        assertEquals("rolled_back", rb.status)
    }
}
