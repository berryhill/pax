package uk.co.mrsheep.halive

import org.json.JSONObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import uk.co.mrsheep.halive.services.bridge.PaxAuthProtocol
import java.io.File
import java.nio.charset.StandardCharsets

/**
 * Cross-language golden test vector verification for Pax QR Onboarding Protocol v1.
 *
 * Reads the shared canonical vectors at docs/test-vectors/qr-onboarding-v1.json and verifies
 * byte-for-byte parity with the Python Fleet MCP Bridge implementation.
 */
class QrOnboardingProtocolVectorsTest {

    private fun loadVectors(): JSONObject {
        val candidates = listOf(
            File("../../../docs/test-vectors/qr-onboarding-v1.json"),
            File("../../docs/test-vectors/qr-onboarding-v1.json"),
            File("docs/test-vectors/qr-onboarding-v1.json")
        )
        val file = candidates.firstOrNull { it.exists() }
            ?: error(
                "Could not locate docs/test-vectors/qr-onboarding-v1.json from working dir: ${
                    File(".").absolutePath
                }"
            )
        return JSONObject(file.readText(StandardCharsets.UTF_8))
    }

    private fun hexToBytes(hex: String): ByteArray {
        require(hex.length % 2 == 0) { "Odd-length hex string" }
        return ByteArray(hex.length / 2) { i ->
            hex.substring(i * 2, i * 2 + 2).toInt(16).toByte()
        }
    }

    private fun bytesToHex(bytes: ByteArray): String {
        val sb = StringBuilder(bytes.size * 2)
        for (b in bytes) {
            sb.append(String.format("%02x", b.toInt() and 0xff))
        }
        return sb.toString()
    }

    @Test
    fun keypairAndIdDerivationMatchGoldenVectors() {
        val vectors = loadVectors()
        assertEquals(
            vectors.getJSONObject("constants").getString("empty_body_sha256_hex"),
            PaxAuthProtocol.EMPTY_BODY_SHA256
        )

        val keys = vectors.getJSONObject("keys")
        for (role in listOf("bridge", "device", "other")) {
            val entry = keys.getJSONObject(role)
            val seed = hexToBytes(entry.getString("seed_hex"))
            val kp = PaxAuthProtocol.ed25519KeyPairFromSeed(seed)

            assertArrayEquals(seed, kp.seed)
            assertEquals(entry.getString("pubkey_hex"), bytesToHex(kp.publicKey))
            assertEquals(entry.getString("pubkey_b64url"), PaxAuthProtocol.b64UrlEncode(kp.publicKey))
            assertArrayEquals(kp.publicKey, PaxAuthProtocol.b64UrlDecode(entry.getString("pubkey_b64url")))

            if (entry.has("bridge_id")) {
                assertEquals(entry.getString("bridge_id"), PaxAuthProtocol.deriveBridgeId(kp.publicKey))
            }
            if (entry.has("device_id")) {
                assertEquals(entry.getString("device_id"), PaxAuthProtocol.deriveDeviceId(kp.publicKey))
            }
        }
    }

    @Test
    fun qrPairingMinimalAndBootstrapVectorsMatch() {
        val vectors = loadVectors()
        val qr = vectors.getJSONObject("qr_pairing")
        val minimal = qr.getJSONObject("minimal_no_gemini_key")
        val p = minimal.getJSONObject("payload")

        assertFalse(p.has("bootstrap"))
        assertEquals(qr.getString("token_sha256_hex"), PaxAuthProtocol.tokenSha256Hex(p.getString("token")))

        val expectedMinimal = PaxAuthProtocol.PairingPayload(
            v = p.getInt("v"),
            bridgeId = p.getString("bridge_id"),
            name = p.getString("name"),
            url = p.getString("url"),
            pubkey = p.getString("pubkey"),
            token = p.getString("token"),
            exp = p.getLong("exp"),
            bootstrap = null
        )

        val decodedUri = PaxAuthProtocol.decodePairingUri(minimal.getString("uri"))
        assertEquals(expectedMinimal, decodedUri)
        assertNull(decodedUri.bootstrap)

        // Raw compact JSON fallback also decodes identically
        val decodedRaw = PaxAuthProtocol.decodePairingUri(minimal.getString("compact_json"))
        assertEquals(expectedMinimal, decodedRaw)

        // Re-encoding round-trips cleanly through decode
        val reencodedUri = PaxAuthProtocol.encodePairingUri(expectedMinimal)
        assertEquals(expectedMinimal, PaxAuthProtocol.decodePairingUri(reencodedUri))

        // Forward-compatibility: unknown top-level fields are ignored
        val extended = JSONObject(minimal.getString("compact_json"))
        extended.put("future_capability", "browser_extension_ws")
        assertEquals(expectedMinimal, PaxAuthProtocol.decodePairingUri(extended.toString()))

        // Optional initial-bootstrap variant
        val boot = qr.getJSONObject("optional_initial_bootstrap")
        val bp = boot.getJSONObject("payload")
        val expectedBoot = PaxAuthProtocol.PairingPayload(
            v = bp.getInt("v"),
            bridgeId = bp.getString("bridge_id"),
            name = bp.getString("name"),
            url = bp.getString("url"),
            pubkey = bp.getString("pubkey"),
            token = bp.getString("token"),
            exp = bp.getLong("exp"),
            bootstrap = mapOf("gemini_api_key" to bp.getJSONObject("bootstrap").getString("gemini_api_key"))
        )
        assertEquals(expectedBoot, PaxAuthProtocol.decodePairingUri(boot.getString("uri")))
    }

    @Test
    fun qrPairingNegativeValidationEnforcesErrorCodes() {
        val vectors = loadVectors()
        val baseJson = vectors.getJSONObject("qr_pairing")
            .getJSONObject("minimal_no_gemini_key")
            .getString("compact_json")

        // Unsupported version
        val badVer = JSONObject(baseJson).put("v", 2)
        try {
            PaxAuthProtocol.decodePairingUri(badVer.toString())
            fail("Expected UNSUPPORTED_VERSION")
        } catch (e: PaxAuthProtocol.ProtocolException) {
            assertEquals(PaxAuthProtocol.ErrorCode.UNSUPPORTED_VERSION, e.code)
        }

        // Mismatched bridge_id
        val otherBridgeId = vectors.getJSONObject("keys").getJSONObject("other").getString("bridge_id")
        val badId = JSONObject(baseJson).put("bridge_id", otherBridgeId)
        try {
            PaxAuthProtocol.decodePairingUri(badId.toString())
            fail("Expected BRIDGE_IDENTITY_MISMATCH")
        } catch (e: PaxAuthProtocol.ProtocolException) {
            assertEquals(PaxAuthProtocol.ErrorCode.BRIDGE_IDENTITY_MISMATCH, e.code)
        }

        // Trailing slash in URL
        val badUrl = JSONObject(baseJson)
        badUrl.put("url", badUrl.getString("url") + "/")
        try {
            PaxAuthProtocol.decodePairingUri(badUrl.toString())
            fail("Expected MALFORMED_PAYLOAD")
        } catch (e: PaxAuthProtocol.ProtocolException) {
            assertEquals(PaxAuthProtocol.ErrorCode.MALFORMED_PAYLOAD, e.code)
        }

        // CR/LF injection
        val badName = JSONObject(baseJson).put("name", "workstation\ninjected")
        try {
            PaxAuthProtocol.decodePairingUri(badName.toString())
            fail("Expected MALFORMED_PAYLOAD")
        } catch (e: PaxAuthProtocol.ProtocolException) {
            assertEquals(PaxAuthProtocol.ErrorCode.MALFORMED_PAYLOAD, e.code)
        }
    }

    @Test
    fun pairCompleteHandshakeSignaturesMatchGoldenVectors() {
        val vectors = loadVectors()
        val keys = vectors.getJSONObject("keys")
        val bridgeSeed = hexToBytes(keys.getJSONObject("bridge").getString("seed_hex"))
        val bridgePub = hexToBytes(keys.getJSONObject("bridge").getString("pubkey_hex"))
        val deviceSeed = hexToBytes(keys.getJSONObject("device").getString("seed_hex"))
        val devicePub = hexToBytes(keys.getJSONObject("device").getString("pubkey_hex"))
        val otherPub = hexToBytes(keys.getJSONObject("other").getString("pubkey_hex"))

        val handshake = vectors.getJSONObject("pair_complete_handshake")
        val req = handshake.getJSONObject("request")
        val reqCanonical = PaxAuthProtocol.canonicalPairRequest(
            deviceId = req.getString("device_id"),
            deviceName = req.getString("device_name"),
            pubkey = req.getString("pubkey"),
            token = req.getString("token"),
            timestamp = req.getLong("timestamp"),
            nonce = req.getString("nonce")
        )
        assertEquals(req.getString("canonical_string"), reqCanonical)

        val reqSig = PaxAuthProtocol.ed25519Sign(deviceSeed, reqCanonical.toByteArray(StandardCharsets.UTF_8))
        assertEquals(req.getString("signature_b64url"), reqSig)
        assertTrue(PaxAuthProtocol.ed25519Verify(devicePub, reqCanonical.toByteArray(StandardCharsets.UTF_8), reqSig))
        assertFalse(PaxAuthProtocol.ed25519Verify(otherPub, reqCanonical.toByteArray(StandardCharsets.UTF_8), reqSig))
        assertFalse(
            PaxAuthProtocol.ed25519Verify(devicePub, (reqCanonical + "x").toByteArray(StandardCharsets.UTF_8), reqSig)
        )

        val resp = handshake.getJSONObject("response")
        val runtimesArr = resp.getJSONArray("runtimes")
        val runtimes = List(runtimesArr.length()) { i -> runtimesArr.getString(i) }
        val respCanonical = PaxAuthProtocol.canonicalPairResponse(
            bridgeId = resp.getString("bridge_id"),
            deviceId = resp.getString("device_id"),
            pairedAt = resp.getLong("paired_at"),
            bridgeName = resp.getString("bridge_name"),
            bridgeVersion = resp.getString("bridge_version"),
            runtimes = runtimes
        )
        assertEquals(resp.getString("canonical_string"), respCanonical)

        val respSig = PaxAuthProtocol.ed25519Sign(bridgeSeed, respCanonical.toByteArray(StandardCharsets.UTF_8))
        assertEquals(resp.getString("signature_b64url"), respSig)
        assertTrue(PaxAuthProtocol.ed25519Verify(bridgePub, respCanonical.toByteArray(StandardCharsets.UTF_8), respSig))
        // MITM protection: wrong bridge pubkey must fail verification
        assertFalse(PaxAuthProtocol.ed25519Verify(otherPub, respCanonical.toByteArray(StandardCharsets.UTF_8), respSig))
    }

    @Test
    fun httpAndMcpRequestSigningMatchGoldenVectors() {
        val vectors = loadVectors()
        val keys = vectors.getJSONObject("keys")
        val deviceSeed = hexToBytes(keys.getJSONObject("device").getString("seed_hex"))
        val devicePub = hexToBytes(keys.getJSONObject("device").getString("pubkey_hex"))
        val otherPub = hexToBytes(keys.getJSONObject("other").getString("pubkey_hex"))

        val httpCases = vectors.getJSONArray("http_requests")
        assertTrue(httpCases.length() >= 4)

        for (i in 0 until httpCases.length()) {
            val caseObj = httpCases.getJSONObject(i)
            val id = caseObj.getString("id")
            val headers = caseObj.getJSONObject("headers")

            val query = caseObj.getString("query").ifEmpty { null }
            val pathAndQuery = PaxAuthProtocol.normalizePathAndQuery(caseObj.getString("path"), query)
            assertEquals(id, caseObj.getString("normalized_path_and_query"), pathAndQuery)

            val bodyHash = PaxAuthProtocol.bodySha256Hex(
                caseObj.getString("body_utf8").toByteArray(StandardCharsets.UTF_8)
            )
            assertEquals(id, caseObj.getString("body_sha256_hex"), bodyHash)

            val canonical = PaxAuthProtocol.canonicalHttpRequest(
                method = caseObj.getString("method"),
                pathAndQuery = pathAndQuery,
                deviceId = headers.getString(PaxAuthProtocol.HEADER_DEVICE_ID),
                timestamp = headers.getString(PaxAuthProtocol.HEADER_TIMESTAMP),
                nonce = headers.getString(PaxAuthProtocol.HEADER_NONCE),
                bodySha256 = bodyHash
            )
            assertEquals(id, caseObj.getString("canonical_string"), canonical)

            val sig = PaxAuthProtocol.ed25519Sign(deviceSeed, canonical.toByteArray(StandardCharsets.UTF_8))
            assertEquals(id, caseObj.getString("signature_b64url"), sig)
            assertEquals(id, headers.getString(PaxAuthProtocol.HEADER_SIGNATURE), sig)
            assertTrue(id, PaxAuthProtocol.ed25519Verify(devicePub, canonical.toByteArray(StandardCharsets.UTF_8), sig))
            assertFalse(id, PaxAuthProtocol.ed25519Verify(otherPub, canonical.toByteArray(StandardCharsets.UTF_8), sig))

            // Tampered path must fail verification
            val tampered = PaxAuthProtocol.canonicalHttpRequest(
                method = caseObj.getString("method"),
                pathAndQuery = pathAndQuery + "_tampered",
                deviceId = headers.getString(PaxAuthProtocol.HEADER_DEVICE_ID),
                timestamp = headers.getString(PaxAuthProtocol.HEADER_TIMESTAMP),
                nonce = headers.getString(PaxAuthProtocol.HEADER_NONCE),
                bodySha256 = bodyHash
            )
            assertFalse(
                id,
                PaxAuthProtocol.ed25519Verify(devicePub, tampered.toByteArray(StandardCharsets.UTF_8), sig)
            )
        }
    }
}
