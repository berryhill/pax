package uk.co.mrsheep.halive

import android.content.Context
import android.content.SharedPreferences
import kotlinx.coroutines.runBlocking
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import org.mockito.Mockito
import uk.co.mrsheep.halive.core.DeviceIdentityStore
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.services.bridge.BridgeAgent
import uk.co.mrsheep.halive.services.bridge.BridgePairingClient
import uk.co.mrsheep.halive.services.bridge.PaxAuthProtocol
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import uk.co.mrsheep.halive.services.mcp.verifiedFleetRequest
import uk.co.mrsheep.halive.ui.pairing.PairingUiFormatter
import java.io.File
import java.io.IOException
import java.nio.charset.StandardCharsets

class AndroidOnboardingKeypairAndSigningTest {

    private class InMemorySharedPreferences : SharedPreferences {
        private val map = LinkedHashMap<String, Any?>()

        override fun getAll(): MutableMap<String, *> = LinkedHashMap(map)
        override fun getString(key: String?, defValue: String?): String? =
            (map[key] as? String) ?: defValue
        @Suppress("UNCHECKED_CAST")
        override fun getStringSet(key: String?, defValues: MutableSet<String>?): MutableSet<String>? =
            (map[key] as? Set<String>)?.toMutableSet() ?: defValues
        override fun getInt(key: String?, defValue: Int): Int = (map[key] as? Int) ?: defValue
        override fun getLong(key: String?, defValue: Long): Long = (map[key] as? Long) ?: defValue
        override fun getFloat(key: String?, defValue: Float): Float = (map[key] as? Float) ?: defValue
        override fun getBoolean(key: String?, defValue: Boolean): Boolean =
            (map[key] as? Boolean) ?: defValue
        override fun contains(key: String?): Boolean = map.containsKey(key)
        override fun edit(): SharedPreferences.Editor = object : SharedPreferences.Editor {
            private val pending = LinkedHashMap<String, Any?>()
            private val removed = LinkedHashSet<String>()
            private var clearAll = false

            override fun putString(key: String?, value: String?) = apply {
                if (key != null) {
                    removed.remove(key)
                    pending[key] = value
                }
            }
            override fun putStringSet(key: String?, values: MutableSet<String>?) = apply {
                if (key != null) {
                    removed.remove(key)
                    pending[key] = values?.toSet()
                }
            }
            override fun putInt(key: String?, value: Int) = apply {
                if (key != null) {
                    removed.remove(key)
                    pending[key] = value
                }
            }
            override fun putLong(key: String?, value: Long) = apply {
                if (key != null) {
                    removed.remove(key)
                    pending[key] = value
                }
            }
            override fun putFloat(key: String?, value: Float) = apply {
                if (key != null) {
                    removed.remove(key)
                    pending[key] = value
                }
            }
            override fun putBoolean(key: String?, value: Boolean) = apply {
                if (key != null) {
                    removed.remove(key)
                    pending[key] = value
                }
            }
            override fun remove(key: String?) = apply {
                if (key != null) {
                    pending.remove(key)
                    removed.add(key)
                }
            }
            override fun clear() = apply {
                clearAll = true
                pending.clear()
                removed.clear()
            }
            override fun commit(): Boolean {
                apply()
                return true
            }
            override fun apply() {
                if (clearAll) map.clear()
                for (k in removed) map.remove(k)
                for ((k, v) in pending) {
                    if (v == null) map.remove(k) else map[k] = v
                }
            }
        }
        override fun registerOnSharedPreferenceChangeListener(listener: SharedPreferences.OnSharedPreferenceChangeListener?) {}
        override fun unregisterOnSharedPreferenceChangeListener(listener: SharedPreferences.OnSharedPreferenceChangeListener?) {}
    }

    private fun mockContext(): Context = Mockito.mock(Context::class.java)

    private fun loadVectors(): JSONObject {
        val candidates = listOf(
            File("../../../docs/test-vectors/qr-onboarding-v1.json"),
            File("../../docs/test-vectors/qr-onboarding-v1.json"),
            File("docs/test-vectors/qr-onboarding-v1.json")
        )
        val file = candidates.firstOrNull { it.exists() }
            ?: error("Could not locate docs/test-vectors/qr-onboarding-v1.json")
        return JSONObject(file.readText(StandardCharsets.UTF_8))
    }

    private fun hexToBytes(hex: String): ByteArray =
        ByteArray(hex.length / 2) { i -> hex.substring(i * 2, i * 2 + 2).toInt(16).toByte() }

    @After
    fun tearDown() {
        DeviceIdentityStore.setPrefsForTesting(null)
        FleetConfig.setPrefsForTesting(null)
        GeminiConfig.setPrefsForTesting(null)
    }

    // ---- 1. Persistent Ed25519 Device Identity ----

    @Test
    fun deviceIdentityGeneratesPersistsAndReloadsDeterministically() {
        val prefs = InMemorySharedPreferences()
        DeviceIdentityStore.setPrefsForTesting(prefs)

        val first = DeviceIdentityStore.getOrCreate(prefs) { "Pixel 9 Pro" }
        assertEquals(32, first.seedBytes.size)
        assertEquals(32, first.publicKeyBytes.size)
        assertEquals(43, first.publicKeyB64Url.length)
        assertEquals(PaxAuthProtocol.deriveDeviceId(first.publicKeyBytes), first.deviceId)
        assertEquals("Pixel 9 Pro", first.deviceName)
        assertFalse(first.toString().contains(PaxAuthProtocol.b64UrlEncode(first.seedBytes)))

        // Simulate app restart by clearing in-memory cache while keeping encrypted prefs
        DeviceIdentityStore.setPrefsForTesting(prefs)
        val reloaded = DeviceIdentityStore.getOrCreate(prefs) { "Different Model" }
        assertEquals(first.deviceId, reloaded.deviceId)
        assertEquals(first.publicKeyB64Url, reloaded.publicKeyB64Url)
        assertArrayEquals(first.seedBytes, reloaded.seedBytes)
        assertEquals("Pixel 9 Pro", reloaded.deviceName)

        // Editable device name sanitizes CR/LF and enforces 64-char limit
        val updatedName = DeviceIdentityStore.setDeviceName(prefs, "  Pixel\nPhone\rPro  ")
        assertEquals("Pixel Phone Pro", updatedName)
        DeviceIdentityStore.setPrefsForTesting(prefs)
        assertEquals("Pixel Phone Pro", DeviceIdentityStore.getOrCreate(prefs).deviceName)

        try {
            DeviceIdentityStore.setDeviceName(prefs, "   \n\r  ")
            fail("Expected IllegalArgumentException for blank device name")
        } catch (_: IllegalArgumentException) {
            // Expected
        }
    }

    // ---- 2. Decoupled One-Time Gemini API Key ----

    @Test
    fun geminiKeyIsStoredOnceIndependentlyAndNeverSilentlyOverwrittenByBootstrap() {
        val ctx = mockContext()
        val geminiPrefs = InMemorySharedPreferences()
        val fleetPrefs = InMemorySharedPreferences()
        GeminiConfig.setPrefsForTesting(geminiPrefs)
        FleetConfig.setPrefsForTesting(fleetPrefs)

        assertFalse(GeminiConfig.isConfigured(ctx))
        assertFalse(GeminiConfig.hasLocalApiKey(ctx))

        // First bootstrap populates the key when unset
        assertTrue(GeminiConfig.saveBootstrapApiKeyIfUnset(ctx, "test-gemini-bootstrap-key-0001"))
        assertEquals("test-gemini-bootstrap-key-0001", GeminiConfig.getApiKey(ctx))
        assertTrue(GeminiConfig.isConfigured(ctx))

        // Subsequent QR scan with a different bootstrap key must NOT silently overwrite
        assertFalse(GeminiConfig.saveBootstrapApiKeyIfUnset(ctx, "test-gemini-other-machine-0002"))
        assertEquals("test-gemini-bootstrap-key-0001", GeminiConfig.getApiKey(ctx))

        // Explicit key rotation in Settings updates the shared key
        GeminiConfig.saveApiKey(ctx, "test-gemini-rotated-key-000003")
        assertEquals("test-gemini-rotated-key-000003", GeminiConfig.getApiKey(ctx))

        // Clearing or switching bridges in FleetConfig does not touch GeminiConfig
        FleetConfig.clearConfig(ctx)
        assertEquals("test-gemini-rotated-key-000003", GeminiConfig.getApiKey(ctx))
    }

    // ---- 3. Encrypted Multi-Bridge Registry ----

    @Test
    fun fleetConfigPersistsMultipleBridgesWithIndependentEnabledToggles() {
        val ctx = mockContext()
        val prefs = InMemorySharedPreferences()
        FleetConfig.setPrefsForTesting(prefs)

        val bridge1 = FleetConfig.PairedBridge(
            bridgeId = "brg_1111111111111111",
            name = "workstation-1",
            url = "https://ws1.example.ts.net:8765/",
            bridgePubkey = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            pairedAt = 1764600001L,
            runtimes = listOf("agy", "hermes"),
            discoveredProfiles = listOf("agy", "hermes", "hermes_doer")
        )
        val bridge2 = FleetConfig.PairedBridge(
            bridgeId = "brg_2222222222222222",
            name = "workstation-2",
            url = "https://ws2.example.ts.net:8765",
            bridgePubkey = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB",
            pairedAt = 1764600500L,
            runtimes = listOf("agy", "hermes")
        )

        FleetConfig.upsertPairedBridge(ctx, bridge1)
        assertEquals(1, FleetConfig.getPairedBridges(ctx).size)
        assertEquals(1, FleetConfig.getEnabledBridges(ctx).size)
        assertEquals("https://ws1.example.ts.net:8765", FleetConfig.getBaseUrl(ctx))

        FleetConfig.upsertPairedBridge(ctx, bridge2)
        assertEquals(2, FleetConfig.getPairedBridges(ctx).size)
        assertEquals(2, FleetConfig.getEnabledBridges(ctx).size)

        // Disabling bridge1 keeps bridge2 enabled without removing bridge1
        val disabled = FleetConfig.setBridgeEnabled(ctx, bridge1.bridgeId, false)
        assertNotNull(disabled)
        assertFalse(disabled!!.enabled)
        assertEquals(2, FleetConfig.getPairedBridges(ctx).size)
        assertEquals(listOf(bridge2.bridgeId), FleetConfig.getEnabledBridges(ctx).map { it.bridgeId })

        // Re-enabling bridge1 restores both simultaneously
        FleetConfig.setBridgeEnabled(ctx, bridge1.bridgeId, true)
        assertEquals(2, FleetConfig.getEnabledBridges(ctx).size)

        // Removing bridge1 leaves bridge2 enabled
        assertTrue(FleetConfig.removePairedBridge(ctx, bridge1.bridgeId))
        assertEquals(1, FleetConfig.getPairedBridges(ctx).size)
        assertEquals("https://ws2.example.ts.net:8765", FleetConfig.getBaseUrl(ctx))
    }

    // ---- 4. Mutual Pairing Client & Default AGY/Hermes Onboarding ----

    @Test
    fun mutualPairingSucceedsWithoutGeminiKeyAndOnboardsAgyAndHermes() = runBlocking {
        val vectors = loadVectors()
        val keys = vectors.getJSONObject("keys")
        val bridgeSeed = hexToBytes(keys.getJSONObject("bridge").getString("seed_hex"))
        val bridgePub = hexToBytes(keys.getJSONObject("bridge").getString("pubkey_hex"))
        val deviceSeed = hexToBytes(keys.getJSONObject("device").getString("seed_hex"))
        val devicePub = hexToBytes(keys.getJSONObject("device").getString("pubkey_hex"))

        val deviceIdentity = uk.co.mrsheep.halive.core.DeviceIdentity(
            deviceId = PaxAuthProtocol.deriveDeviceId(devicePub),
            deviceName = "Pixel 9 Pro",
            publicKeyB64Url = PaxAuthProtocol.b64UrlEncode(devicePub),
            publicKeyBytes = devicePub,
            seedBytes = deviceSeed
        )

        val qrPayload = PaxAuthProtocol.PairingPayload(
            v = 1,
            bridgeId = PaxAuthProtocol.deriveBridgeId(bridgePub),
            name = "workstation-1",
            url = "https://workstation.example.ts.net:8765",
            pubkey = PaxAuthProtocol.b64UrlEncode(bridgePub),
            token = "tok_single_use_test_1234567890",
            exp = 1764600300L,
            bootstrap = null
        )
        val qrUri = PaxAuthProtocol.encodePairingUri(qrPayload)

        var receivedPath: String? = null
        var hadAuthHeaders = false
        val mockHttpClient = OkHttpClient.Builder()
            .addInterceptor(Interceptor { chain ->
                val req = chain.request()
                receivedPath = req.url.encodedPath
                hadAuthHeaders = req.header(PaxAuthProtocol.HEADER_SIGNATURE) != null ||
                    req.header("Authorization") != null

                val buf = Buffer()
                req.body!!.writeTo(buf)
                val reqJson = JSONObject(buf.readUtf8())

                // Bridge verifies device's Ed25519 signature over canonical pair request
                val canonicalReq = PaxAuthProtocol.canonicalPairRequest(
                    deviceId = reqJson.getString("device_id"),
                    deviceName = reqJson.getString("device_name"),
                    pubkey = reqJson.getString("pubkey"),
                    token = reqJson.getString("token"),
                    timestamp = reqJson.getLong("timestamp"),
                    nonce = reqJson.getString("nonce")
                )
                assertTrue(
                    PaxAuthProtocol.ed25519Verify(
                        devicePub,
                        canonicalReq.toByteArray(StandardCharsets.UTF_8),
                        reqJson.getString("signature")
                    )
                )

                // Bridge signs confirmation response
                val runtimes = listOf("agy", "hermes")
                val canonicalResp = PaxAuthProtocol.canonicalPairResponse(
                    bridgeId = qrPayload.bridgeId,
                    deviceId = deviceIdentity.deviceId,
                    pairedAt = 1764600001L,
                    bridgeName = "workstation-1",
                    bridgeVersion = "0.2.0",
                    runtimes = runtimes
                )
                val bridgeSig = PaxAuthProtocol.ed25519Sign(
                    bridgeSeed,
                    canonicalResp.toByteArray(StandardCharsets.UTF_8)
                )
                val respJson = JSONObject()
                    .put("v", 1)
                    .put("bridge_id", qrPayload.bridgeId)
                    .put("device_id", deviceIdentity.deviceId)
                    .put("paired_at", 1764600001L)
                    .put("bridge_name", "workstation-1")
                    .put("bridge_version", "0.2.0")
                    .put("runtimes", JSONArray(runtimes))
                    .put("signature", bridgeSig)
                    .toString()

                Response.Builder()
                    .request(req)
                    .protocol(Protocol.HTTP_1_1)
                    .code(200)
                    .message("OK")
                    .body(respJson.toResponseBody("application/json".toMediaType()))
                    .build()
            })
            .build()

        val pairingClient = BridgePairingClient(
            sharedHttpClient = mockHttpClient,
            clockEpochSeconds = { 1764600000L },
            nonceGenerator = { "FixedNonce1234567890ab" }
        )

        val savedBridges = mutableListOf<FleetConfig.PairedBridge>()
        val result = pairingClient.pair(
            rawPayload = qrUri,
            identity = deviceIdentity,
            saveBridge = { bridge ->
                savedBridges.add(bridge)
                bridge
            },
            saveBootstrapGeminiKey = { false },
            discoverAgents = { _, _ ->
                listOf(
                    BridgeAgent(name = "agy", kind = "agy", profile = "default"),
                    BridgeAgent(name = "hermes", kind = "hermes", profile = "hermes_doer")
                )
            }
        )

        assertTrue("Expected pairing success, got ${result.exceptionOrNull()}", result.isSuccess)
        assertEquals("/pair/complete", receivedPath)
        assertFalse("POST /pair/complete must not send X-Pax-* or Bearer headers", hadAuthHeaders)

        val pairing = result.getOrThrow()
        assertEquals(1, savedBridges.size)
        assertEquals(listOf("agy", "hermes"), pairing.bridge.runtimes)
        assertEquals(listOf("agy", "hermes"), pairing.bridge.enabledRuntimes)
        assertTrue(pairing.bridge.discoveredProfiles.contains("agy"))
        assertTrue(pairing.bridge.discoveredProfiles.contains("hermes"))
        assertTrue(pairing.bridge.discoveredProfiles.contains("hermes_doer"))
        assertFalse(pairing.bootstrapGeminiKeySaved)
    }

    @Test
    fun mutualPairingRejectsExpiredQrAndForgedBridgeSignatureWithoutPersisting() = runBlocking {
        val vectors = loadVectors()
        val keys = vectors.getJSONObject("keys")
        val bridgePub = hexToBytes(keys.getJSONObject("bridge").getString("pubkey_hex"))
        val otherSeed = hexToBytes(keys.getJSONObject("other").getString("seed_hex"))
        val deviceSeed = hexToBytes(keys.getJSONObject("device").getString("seed_hex"))
        val devicePub = hexToBytes(keys.getJSONObject("device").getString("pubkey_hex"))

        val deviceIdentity = uk.co.mrsheep.halive.core.DeviceIdentity(
            deviceId = PaxAuthProtocol.deriveDeviceId(devicePub),
            deviceName = "Pixel 9 Pro",
            publicKeyB64Url = PaxAuthProtocol.b64UrlEncode(devicePub),
            publicKeyBytes = devicePub,
            seedBytes = deviceSeed
        )

        val payload = PaxAuthProtocol.PairingPayload(
            v = 1,
            bridgeId = PaxAuthProtocol.deriveBridgeId(bridgePub),
            name = "workstation-1",
            url = "https://workstation.example.ts.net:8765",
            pubkey = PaxAuthProtocol.b64UrlEncode(bridgePub),
            token = "tok_test_forged_1234567890",
            exp = 1764600300L
        )
        val qrUri = PaxAuthProtocol.encodePairingUri(payload)

        // Case A: Expired QR rejected locally before any network call
        var networkCalled = false
        val neverCallClient = OkHttpClient.Builder()
            .addInterceptor(Interceptor {
                networkCalled = true
                throw AssertionError("Network should not be called for expired QR")
            })
            .build()
        val expiredClient = BridgePairingClient(
            sharedHttpClient = neverCallClient,
            clockEpochSeconds = { 1764600300L } // exp <= now
        )
        var persistedCount = 0
        val expiredResult = expiredClient.pair(
            rawPayload = qrUri,
            identity = deviceIdentity,
            saveBridge = { b -> persistedCount++; b },
            saveBootstrapGeminiKey = { false }
        )
        assertTrue(expiredResult.isFailure)
        val expiredErr = expiredResult.exceptionOrNull() as? PaxAuthProtocol.ProtocolException
        assertNotNull(expiredErr)
        assertEquals(PaxAuthProtocol.ErrorCode.PAIRING_TOKEN_EXPIRED, expiredErr?.code)
        assertFalse(networkCalled)
        assertEquals(0, persistedCount)

        // Case B: MITM bridge signs confirmation with wrong Ed25519 key -> rejected & not persisted
        val mitmClient = OkHttpClient.Builder()
            .addInterceptor(Interceptor { chain ->
                val canonicalResp = PaxAuthProtocol.canonicalPairResponse(
                    bridgeId = payload.bridgeId,
                    deviceId = deviceIdentity.deviceId,
                    pairedAt = 1764600001L,
                    bridgeName = "workstation-1",
                    bridgeVersion = "0.2.0",
                    runtimes = listOf("agy", "hermes")
                )
                // Forged with otherSeed instead of bridgeSeed!
                val forgedSig = PaxAuthProtocol.ed25519Sign(
                    otherSeed,
                    canonicalResp.toByteArray(StandardCharsets.UTF_8)
                )
                val respJson = JSONObject()
                    .put("v", 1)
                    .put("bridge_id", payload.bridgeId)
                    .put("device_id", deviceIdentity.deviceId)
                    .put("paired_at", 1764600001L)
                    .put("bridge_name", "workstation-1")
                    .put("bridge_version", "0.2.0")
                    .put("runtimes", JSONArray(listOf("agy", "hermes")))
                    .put("signature", forgedSig)
                    .toString()

                Response.Builder()
                    .request(chain.request())
                    .protocol(Protocol.HTTP_1_1)
                    .code(200)
                    .message("OK")
                    .body(respJson.toResponseBody("application/json".toMediaType()))
                    .build()
            })
            .build()

        val pairingClient = BridgePairingClient(
            sharedHttpClient = mitmClient,
            clockEpochSeconds = { 1764600000L }
        )
        val mitmResult = pairingClient.pair(
            rawPayload = qrUri,
            identity = deviceIdentity,
            saveBridge = { b -> persistedCount++; b },
            saveBootstrapGeminiKey = { false }
        )
        assertTrue(mitmResult.isFailure)
        val mitmErr = mitmResult.exceptionOrNull() as? PaxAuthProtocol.ProtocolException
        assertNotNull(mitmErr)
        assertEquals(PaxAuthProtocol.ErrorCode.BRIDGE_IDENTITY_MISMATCH, mitmErr?.code)
        assertEquals(0, persistedCount)
    }

    @Test
    fun mutualPairingRejectsMismatchedBridgePubkeyAndTamperedConfirmationWithoutPersisting() = runBlocking {
        val vectors = loadVectors()
        val keys = vectors.getJSONObject("keys")
        val bridgeSeed = hexToBytes(keys.getJSONObject("bridge").getString("seed_hex"))
        val bridgePub = hexToBytes(keys.getJSONObject("bridge").getString("pubkey_hex"))
        val otherSeed = hexToBytes(keys.getJSONObject("other").getString("seed_hex"))
        val otherPub = hexToBytes(keys.getJSONObject("other").getString("pubkey_hex"))
        val deviceSeed = hexToBytes(keys.getJSONObject("device").getString("seed_hex"))
        val devicePub = hexToBytes(keys.getJSONObject("device").getString("pubkey_hex"))

        val deviceIdentity = uk.co.mrsheep.halive.core.DeviceIdentity(
            deviceId = PaxAuthProtocol.deriveDeviceId(devicePub),
            deviceName = "Pixel 9 Pro",
            publicKeyB64Url = PaxAuthProtocol.b64UrlEncode(devicePub),
            publicKeyBytes = devicePub,
            seedBytes = deviceSeed
        )

        // Case 1: QR payload with bridge_id derived from bridgePub but carrying otherPub (MITM QR)
        var networkCalled = false
        val noNetworkClient = OkHttpClient.Builder()
            .addInterceptor(Interceptor {
                networkCalled = true
                throw AssertionError("Network must not be called when QR bridge_id != deriveBridgeId(pubkey)")
            })
            .build()
        val spoofedQrJson = JSONObject()
            .put("v", 1)
            .put("bridge_id", PaxAuthProtocol.deriveBridgeId(bridgePub))
            .put("name", "spoofed-workstation")
            .put("url", "https://workstation.example.ts.net:8765")
            .put("pubkey", PaxAuthProtocol.b64UrlEncode(otherPub))
            .put("token", "tok_spoofed_qr_1234567890")
            .put("exp", 1764600300L)
            .toString()

        var persistedCount = 0
        val spoofedQrResult = BridgePairingClient(
            sharedHttpClient = noNetworkClient,
            clockEpochSeconds = { 1764600000L }
        ).pair(
            rawPayload = spoofedQrJson,
            identity = deviceIdentity,
            saveBridge = { b -> persistedCount++; b },
            saveBootstrapGeminiKey = { false }
        )
        assertTrue(spoofedQrResult.isFailure)
        assertEquals(
            PaxAuthProtocol.ErrorCode.BRIDGE_IDENTITY_MISMATCH,
            (spoofedQrResult.exceptionOrNull() as? PaxAuthProtocol.ProtocolException)?.code
        )
        assertFalse(networkCalled)
        assertEquals(0, persistedCount)

        val validQr = PaxAuthProtocol.PairingPayload(
            v = 1,
            bridgeId = PaxAuthProtocol.deriveBridgeId(bridgePub),
            name = "workstation-1",
            url = "https://workstation.example.ts.net:8765",
            pubkey = PaxAuthProtocol.b64UrlEncode(bridgePub),
            token = "tok_mitm_checks_1234567890",
            exp = 1764600300L
        )
        val validQrUri = PaxAuthProtocol.encodePairingUri(validQr)

        // Case 2: Confirmation claims a different bridge_id signed by attacker's key
        val wrongBridgeId = PaxAuthProtocol.deriveBridgeId(otherPub)
        val wrongIdClient = OkHttpClient.Builder()
            .addInterceptor(Interceptor { chain ->
                val canonicalResp = PaxAuthProtocol.canonicalPairResponse(
                    bridgeId = wrongBridgeId,
                    deviceId = deviceIdentity.deviceId,
                    pairedAt = 1764600001L,
                    bridgeName = "workstation-1",
                    bridgeVersion = "0.3.1",
                    runtimes = listOf("agy", "hermes")
                )
                val sig = PaxAuthProtocol.ed25519Sign(otherSeed, canonicalResp.toByteArray(StandardCharsets.UTF_8))
                val respJson = JSONObject()
                    .put("v", 1)
                    .put("bridge_id", wrongBridgeId)
                    .put("device_id", deviceIdentity.deviceId)
                    .put("paired_at", 1764600001L)
                    .put("bridge_name", "workstation-1")
                    .put("bridge_version", "0.3.1")
                    .put("runtimes", JSONArray(listOf("agy", "hermes")))
                    .put("signature", sig)
                    .toString()
                Response.Builder()
                    .request(chain.request())
                    .protocol(Protocol.HTTP_1_1)
                    .code(200)
                    .message("OK")
                    .body(respJson.toResponseBody("application/json".toMediaType()))
                    .build()
            })
            .build()
        val wrongIdResult = BridgePairingClient(
            sharedHttpClient = wrongIdClient,
            clockEpochSeconds = { 1764600000L }
        ).pair(
            rawPayload = validQrUri,
            identity = deviceIdentity,
            saveBridge = { b -> persistedCount++; b },
            saveBootstrapGeminiKey = { false }
        )
        assertTrue(wrongIdResult.isFailure)
        assertEquals(
            PaxAuthProtocol.ErrorCode.BRIDGE_IDENTITY_MISMATCH,
            (wrongIdResult.exceptionOrNull() as? PaxAuthProtocol.ProtocolException)?.code
        )
        assertEquals(0, persistedCount)

        // Case 3: Valid bridge signature over ["agy","hermes"], but MITM tampers runtimes in transit
        val tamperedRespClient = OkHttpClient.Builder()
            .addInterceptor(Interceptor { chain ->
                val canonicalResp = PaxAuthProtocol.canonicalPairResponse(
                    bridgeId = validQr.bridgeId,
                    deviceId = deviceIdentity.deviceId,
                    pairedAt = 1764600001L,
                    bridgeName = "workstation-1",
                    bridgeVersion = "0.3.1",
                    runtimes = listOf("agy", "hermes")
                )
                val genuineSig = PaxAuthProtocol.ed25519Sign(bridgeSeed, canonicalResp.toByteArray(StandardCharsets.UTF_8))
                val tamperedJson = JSONObject()
                    .put("v", 1)
                    .put("bridge_id", validQr.bridgeId)
                    .put("device_id", deviceIdentity.deviceId)
                    .put("paired_at", 1764600001L)
                    .put("bridge_name", "workstation-1")
                    .put("bridge_version", "0.3.1")
                    .put("runtimes", JSONArray(listOf("agy", "hermes", "tampered")))
                    .put("signature", genuineSig)
                    .toString()
                Response.Builder()
                    .request(chain.request())
                    .protocol(Protocol.HTTP_1_1)
                    .code(200)
                    .message("OK")
                    .body(tamperedJson.toResponseBody("application/json".toMediaType()))
                    .build()
            })
            .build()
        val tamperedRespResult = BridgePairingClient(
            sharedHttpClient = tamperedRespClient,
            clockEpochSeconds = { 1764600000L }
        ).pair(
            rawPayload = validQrUri,
            identity = deviceIdentity,
            saveBridge = { b -> persistedCount++; b },
            saveBootstrapGeminiKey = { false }
        )
        assertTrue(tamperedRespResult.isFailure)
        assertEquals(
            PaxAuthProtocol.ErrorCode.BRIDGE_IDENTITY_MISMATCH,
            (tamperedRespResult.exceptionOrNull() as? PaxAuthProtocol.ProtocolException)?.code
        )
        assertEquals(0, persistedCount)
    }

    @Test
    fun multiMachineOnboardingBootstrapsWithoutGeminiKeyStoresKeyOnceAndJoinsSecondWorkstation() = runBlocking {
        val ctx = mockContext()
        val devicePrefs = InMemorySharedPreferences()
        val fleetPrefs = InMemorySharedPreferences()
        val geminiPrefs = InMemorySharedPreferences()
        DeviceIdentityStore.setPrefsForTesting(devicePrefs)
        FleetConfig.setPrefsForTesting(fleetPrefs)
        GeminiConfig.setPrefsForTesting(geminiPrefs)

        val vectors = loadVectors()
        val keys = vectors.getJSONObject("keys")
        val ws1Seed = hexToBytes(keys.getJSONObject("bridge").getString("seed_hex"))
        val ws1Pub = hexToBytes(keys.getJSONObject("bridge").getString("pubkey_hex"))
        val ws2Seed = hexToBytes(keys.getJSONObject("other").getString("seed_hex"))
        val ws2Pub = hexToBytes(keys.getJSONObject("other").getString("pubkey_hex"))

        val ws1Id = PaxAuthProtocol.deriveBridgeId(ws1Pub)
        val ws2Id = PaxAuthProtocol.deriveBridgeId(ws2Pub)
        val ws1Url = "https://workstation-1.example.ts.net:8765"
        val ws2Url = "https://workstation-2.example.ts.net:8765"

        // 1. Fresh install: no Gemini key and no paired bridges
        assertFalse(GeminiConfig.isConfigured(ctx))
        assertTrue(FleetConfig.getPairedBridges(ctx).isEmpty())
        assertEquals(
            PairingUiFormatter.OnboardingStep.PAIR_BRIDGE,
            PairingUiFormatter.resolveOnboardingStep(
                hasBridgeConfigured = FleetConfig.isConfigured(ctx),
                hasGeminiKeyConfigured = GeminiConfig.isConfigured(ctx)
            )
        )

        val deviceIdentity = DeviceIdentityStore.getOrCreate(devicePrefs) { "Pixel 9 Pro" }

        // Mock HTTP layer serving two independent workstations with distinct Ed25519 keys
        val mockHttpClient = OkHttpClient.Builder()
            .addInterceptor(Interceptor { chain ->
                val req = chain.request()
                val buf = Buffer()
                req.body!!.writeTo(buf)
                val reqJson = JSONObject(buf.readUtf8())

                val canonicalReq = PaxAuthProtocol.canonicalPairRequest(
                    deviceId = reqJson.getString("device_id"),
                    deviceName = reqJson.getString("device_name"),
                    pubkey = reqJson.getString("pubkey"),
                    token = reqJson.getString("token"),
                    timestamp = reqJson.getLong("timestamp"),
                    nonce = reqJson.getString("nonce")
                )
                assertTrue(
                    PaxAuthProtocol.ed25519Verify(
                        deviceIdentity.publicKeyBytes,
                        canonicalReq.toByteArray(StandardCharsets.UTF_8),
                        reqJson.getString("signature")
                    )
                )

                val isWs1 = req.url.host.startsWith("workstation-1")
                val bSeed = if (isWs1) ws1Seed else ws2Seed
                val bId = if (isWs1) ws1Id else ws2Id
                val bName = if (isWs1) "workstation-1" else "workstation-2"
                val runtimes = listOf("agy", "hermes")
                val canonicalResp = PaxAuthProtocol.canonicalPairResponse(
                    bridgeId = bId,
                    deviceId = deviceIdentity.deviceId,
                    pairedAt = if (isWs1) 1764600001L else 1764600100L,
                    bridgeName = bName,
                    bridgeVersion = "0.3.1",
                    runtimes = runtimes
                )
                val sig = PaxAuthProtocol.ed25519Sign(bSeed, canonicalResp.toByteArray(StandardCharsets.UTF_8))
                val respJson = JSONObject()
                    .put("v", 1)
                    .put("bridge_id", bId)
                    .put("device_id", deviceIdentity.deviceId)
                    .put("paired_at", if (isWs1) 1764600001L else 1764600100L)
                    .put("bridge_name", bName)
                    .put("bridge_version", "0.3.1")
                    .put("runtimes", JSONArray(runtimes))
                    .put("signature", sig)
                    .toString()

                Response.Builder()
                    .request(req)
                    .protocol(Protocol.HTTP_1_1)
                    .code(200)
                    .message("OK")
                    .body(respJson.toResponseBody("application/json".toMediaType()))
                    .build()
            })
            .build()

        val pairingClient = BridgePairingClient(
            sharedHttpClient = mockHttpClient,
            clockEpochSeconds = { 1764600000L }
        )

        // 2. Initial QR onboarding of Workstation 1 WITHOUT any Gemini API key in QR or phone storage
        val qr1 = PaxAuthProtocol.encodePairingUri(
            PaxAuthProtocol.PairingPayload(
                v = 1,
                bridgeId = ws1Id,
                name = "workstation-1",
                url = ws1Url,
                pubkey = PaxAuthProtocol.b64UrlEncode(ws1Pub),
                token = "tok_ws1_single_use_1234567890",
                exp = 1764600300L,
                bootstrap = null
            )
        )
        val res1 = pairingClient.pair(
            rawPayload = qr1,
            identity = deviceIdentity,
            saveBridge = { b -> FleetConfig.upsertPairedBridge(ctx, b.copy(enabled = true)) },
            saveBootstrapGeminiKey = { key -> GeminiConfig.saveBootstrapApiKeyIfUnset(ctx, key) },
            discoverAgents = { _, _ ->
                listOf(
                    BridgeAgent(name = "agy", kind = "agy", profile = "default"),
                    BridgeAgent(name = "hermes", kind = "hermes", profile = "voice-router"),
                    BridgeAgent(name = "hermes_doer", kind = "hermes", profile = "doer")
                )
            }
        )
        assertTrue("Workstation 1 pairing should succeed: ${res1.exceptionOrNull()}", res1.isSuccess)
        val paired1 = res1.getOrThrow()
        assertFalse(paired1.bootstrapGeminiKeySaved)
        assertEquals(listOf("agy", "hermes"), paired1.bridge.runtimes)
        assertEquals(listOf("agy", "hermes"), paired1.bridge.enabledRuntimes)
        assertTrue(paired1.bridge.discoveredProfiles.containsAll(listOf("agy", "hermes", "doer")))
        assertEquals(1, FleetConfig.getPairedBridges(ctx).size)

        // App now prompts ONCE for the Gemini API key
        assertEquals(
            PairingUiFormatter.OnboardingStep.ENTER_GEMINI_KEY,
            PairingUiFormatter.resolveOnboardingStep(
                hasBridgeConfigured = FleetConfig.isConfigured(ctx),
                hasGeminiKeyConfigured = GeminiConfig.isConfigured(ctx)
            )
        )
        assertTrue(
            PairingUiFormatter.shouldPromptForGeminiKeyAfterPairing(
                isInitialOnboarding = true,
                hasGeminiKeyConfigured = GeminiConfig.isConfigured(ctx),
                bootstrapGeminiKeySaved = paired1.bootstrapGeminiKeySaved
            )
        )

        // 3. One-time encrypted Gemini API key entry
        val storedKey = "test-one-time-gemini-key-0001"
        GeminiConfig.saveApiKey(ctx, storedKey)
        assertEquals(storedKey, GeminiConfig.getApiKey(ctx))
        assertEquals(
            PairingUiFormatter.OnboardingStep.READY,
            PairingUiFormatter.resolveOnboardingStep(
                hasBridgeConfigured = FleetConfig.isConfigured(ctx),
                hasGeminiKeyConfigured = GeminiConfig.isConfigured(ctx)
            )
        )

        // 4. Join Workstation 2 via QR code WITHOUT re-entering Gemini key (and bootstrap cannot overwrite)
        val qr2 = PaxAuthProtocol.encodePairingUri(
            PaxAuthProtocol.PairingPayload(
                v = 1,
                bridgeId = ws2Id,
                name = "workstation-2",
                url = ws2Url,
                pubkey = PaxAuthProtocol.b64UrlEncode(ws2Pub),
                token = "tok_ws2_single_use_0987654321",
                exp = 1764600300L,
                bootstrap = mapOf("gemini_api_key" to "must-not-overwrite-existing-key")
            )
        )
        val res2 = pairingClient.pair(
            rawPayload = qr2,
            identity = deviceIdentity,
            saveBridge = { b -> FleetConfig.upsertPairedBridge(ctx, b.copy(enabled = true)) },
            saveBootstrapGeminiKey = { key -> GeminiConfig.saveBootstrapApiKeyIfUnset(ctx, key) },
            discoverAgents = { _, _ ->
                listOf(
                    BridgeAgent(name = "agy", kind = "agy", profile = "default"),
                    BridgeAgent(name = "hermes", kind = "hermes", profile = "ops-specialist")
                )
            }
        )
        assertTrue("Workstation 2 pairing should succeed: ${res2.exceptionOrNull()}", res2.isSuccess)
        val paired2 = res2.getOrThrow()
        assertFalse(paired2.bootstrapGeminiKeySaved)
        assertEquals(storedKey, GeminiConfig.getApiKey(ctx))
        assertFalse(
            PairingUiFormatter.shouldPromptForGeminiKeyAfterPairing(
                isInitialOnboarding = false,
                hasGeminiKeyConfigured = GeminiConfig.isConfigured(ctx),
                bootstrapGeminiKeySaved = paired2.bootstrapGeminiKeySaved
            )
        )
        assertEquals(listOf("agy", "hermes"), paired2.bridge.runtimes)
        assertEquals(listOf("agy", "hermes"), paired2.bridge.enabledRuntimes)
        assertTrue(paired2.bridge.discoveredProfiles.containsAll(listOf("agy", "hermes", "ops-specialist")))

        // Both workstations persisted and simultaneously enabled with independent identities
        val allBridges = FleetConfig.getPairedBridges(ctx)
        assertEquals(2, allBridges.size)
        assertEquals(2, FleetConfig.getEnabledBridges(ctx).size)
        assertEquals(setOf(ws1Id, ws2Id), allBridges.map { it.bridgeId }.toSet())

        // 5. Same persistent Ed25519 device identity signs requests cleanly for both workstations
        val signer = PaxRequestSigner(
            deviceId = deviceIdentity.deviceId,
            seedBytes = deviceIdentity.seedBytes,
            clockEpochSeconds = { 1764600200L },
            nonceGenerator = { "MultiMachineNonce12345" }
        )
        for (url in listOf(ws1Url, ws2Url)) {
            val signed = verifiedFleetRequest(
                request = Request.Builder().url("$url/api/v1/agents").get().build(),
                origin = url.toHttpUrl(),
                token = null,
                privateMode = false,
                requestSigner = signer
            )
            assertNull(signed.header("Authorization"))
            assertEquals(deviceIdentity.deviceId, signed.header(PaxAuthProtocol.HEADER_DEVICE_ID))
            assertNotNull(signed.header(PaxAuthProtocol.HEADER_SIGNATURE))
        }
    }

    // ---- 5. Ed25519 Request Signing Interceptor & Golden Vector Parity ----

    @Test
    fun okHttpRequestSignerAndVerifiedFleetRequestMatchAllGoldenVectors() {
        val vectors = loadVectors()
        val keys = vectors.getJSONObject("keys")
        val deviceSeed = hexToBytes(keys.getJSONObject("device").getString("seed_hex"))
        val devicePub = hexToBytes(keys.getJSONObject("device").getString("pubkey_hex"))
        val origin = "https://workstation.example.ts.net:8765".toHttpUrl()

        val httpCases = vectors.getJSONArray("http_requests")
        assertTrue(httpCases.length() >= 4)

        for (i in 0 until httpCases.length()) {
            val caseObj = httpCases.getJSONObject(i)
            val id = caseObj.getString("id")
            val method = caseObj.getString("method")
            val path = caseObj.getString("path")
            val query = caseObj.getString("query")
            val bodyUtf8 = caseObj.getString("body_utf8")
            val expectedHeaders = caseObj.getJSONObject("headers")

            val fullUrl = buildString {
                append("https://workstation.example.ts.net:8765")
                append(path)
                if (query.isNotEmpty()) {
                    append("?")
                    append(query)
                }
            }

            val reqBuilder = Request.Builder().url(fullUrl)
            if (method == "GET") {
                reqBuilder.get()
            } else {
                reqBuilder.method(
                    method,
                    bodyUtf8.toByteArray(StandardCharsets.UTF_8)
                        .toRequestBody("application/json; charset=utf-8".toMediaType())
                )
            }

            val signer = PaxRequestSigner(
                deviceId = expectedHeaders.getString(PaxAuthProtocol.HEADER_DEVICE_ID),
                seedBytes = deviceSeed,
                clockEpochSeconds = { expectedHeaders.getString(PaxAuthProtocol.HEADER_TIMESTAMP).toLong() },
                nonceGenerator = { expectedHeaders.getString(PaxAuthProtocol.HEADER_NONCE) }
            )

            val signed = verifiedFleetRequest(
                request = reqBuilder.build(),
                origin = origin,
                token = "stale-legacy-token-should-be-stripped",
                privateMode = true,
                requestSigner = signer
            )

            assertNull(id, signed.header("Authorization"))
            assertEquals(id, "1", signed.header("X-Fleet-Incognito"))
            assertEquals(
                id,
                expectedHeaders.getString(PaxAuthProtocol.HEADER_DEVICE_ID),
                signed.header(PaxAuthProtocol.HEADER_DEVICE_ID)
            )
            assertEquals(
                id,
                expectedHeaders.getString(PaxAuthProtocol.HEADER_TIMESTAMP),
                signed.header(PaxAuthProtocol.HEADER_TIMESTAMP)
            )
            assertEquals(
                id,
                expectedHeaders.getString(PaxAuthProtocol.HEADER_NONCE),
                signed.header(PaxAuthProtocol.HEADER_NONCE)
            )
            assertEquals(
                id,
                expectedHeaders.getString(PaxAuthProtocol.HEADER_SIGNATURE),
                signed.header(PaxAuthProtocol.HEADER_SIGNATURE)
            )

            // Verify body bytes were preserved intact after hashing
            if (method != "GET") {
                val outBuf = Buffer()
                signed.body!!.writeTo(outBuf)
                assertEquals(id, bodyUtf8, outBuf.readUtf8())
            }

            // Double-check Ed25519 verification with public key
            assertTrue(
                id,
                PaxAuthProtocol.ed25519Verify(
                    devicePub,
                    caseObj.getString("canonical_string").toByteArray(StandardCharsets.UTF_8),
                    signed.header(PaxAuthProtocol.HEADER_SIGNATURE)!!
                )
            )
        }

        // Same-origin pinning must still reject foreign URLs even with a valid signer
        val signer = PaxRequestSigner(
            deviceId = PaxAuthProtocol.deriveDeviceId(devicePub),
            seedBytes = deviceSeed
        )
        val foreignReq = Request.Builder().url("https://evil.example/api/v1/jobs").build()
        try {
            verifiedFleetRequest(foreignReq, origin, token = null, privateMode = false, requestSigner = signer)
            fail("Expected IOException for foreign origin")
        } catch (_: IOException) {
            // Expected
        }
    }
}
