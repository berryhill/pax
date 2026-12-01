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
            bridgeId = "local_termux",
            bridgeName = "Local Termux"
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
        assertEquals("local_termux", snap.bridgeId)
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
}
