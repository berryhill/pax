package uk.co.mrsheep.halive

import android.content.Context
import android.content.SharedPreferences
import com.google.zxing.BarcodeFormat
import com.google.zxing.qrcode.QRCodeWriter
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.mockito.Mockito.mock
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.services.bridge.PaxAuthProtocol
import uk.co.mrsheep.halive.ui.pairing.PairingUiFormatter
import uk.co.mrsheep.halive.ui.pairing.QrCodeDecoder

class QrScannerAndPairedMachinesUiTest {

    private lateinit var mockContext: Context
    private lateinit var fleetPrefs: InMemorySharedPreferences

    @Before
    fun setUp() {
        mockContext = mock(Context::class.java)
        fleetPrefs = InMemorySharedPreferences()
        FleetConfig.setPrefsForTesting(fleetPrefs)
    }

    @After
    fun tearDown() {
        FleetConfig.setPrefsForTesting(null)
    }

    // ---- QrCodeDecoder tests ----

    @Test
    fun qrCodeDecoder_decodesGeneratedPaxPairingUri() {
        val uri = "pax://pair?d=eyJ2IjoxLCJicmlkZ2VfaWQiOiJicmlkZ2VfMTIzNCIsIm5hbWUiOiJ3b3Jrc3RhdGlvbiIsInVybCI6Imh0dHBzOi8vYnJpZGdlLmV4YW1wbGUuY29tIiwidG9rZW4iOiJ0b2tfYWJjIn0"
        val size = 240
        val luminance = renderQrToLuminance(uri, size, invert = false)

        val decoded = QrCodeDecoder().decodeLuminance(luminance, size, size)
        assertEquals(uri, decoded)
    }

    @Test
    fun qrCodeDecoder_decodesInvertedTerminalQrCode() {
        val uri = "pax://pair?d=eyJ2IjoxLCJicmlkZ2VfaWQiOiJicmlkZ2VfaW52In0"
        val size = 240
        val invertedLuminance = renderQrToLuminance(uri, size, invert = true)

        val decoded = QrCodeDecoder().decodeLuminance(invertedLuminance, size, size)
        assertEquals(uri, decoded)
    }

    @Test
    fun qrCodeDecoder_decodesYPlaneWithRowStridePadding() {
        val uri = "pax://pair?d=eyJ2IjoxLCJicmlkZ2VfaWQiOiJicmlkZ2Vfc3RyaWRlIn0"
        val width = 240
        val height = 240
        val rowStride = 256 // 16 bytes padding per row (common on Android CameraX)
        val packed = renderQrToLuminance(uri, width, invert = false)
        val padded = ByteArray(rowStride * height)
        for (row in 0 until height) {
            System.arraycopy(packed, row * width, padded, row * rowStride, width)
        }

        val decoded = QrCodeDecoder().decodeYPlane(padded, width, height, rowStride)
        assertEquals(uri, decoded)
    }

    @Test
    fun qrCodeDecoder_returnsNullForBlankOrInvalidBuffer() {
        val decoder = QrCodeDecoder()
        assertNull(decoder.decodeLuminance(ByteArray(64 * 64) { 0x7F }, 64, 64))
        assertNull(decoder.decodeLuminance(ByteArray(10), 64, 64))
        assertNull(decoder.decodeYPlane(ByteArray(10), 64, 64, 64))
    }

    // ---- PairingUiFormatter onboarding & confirmation tests ----

    @Test
    fun onboardingStep_progressesFromPairBridgeToGeminiKeyToReady() {
        assertEquals(
            PairingUiFormatter.OnboardingStep.PAIR_BRIDGE,
            PairingUiFormatter.resolveOnboardingStep(
                hasBridgeConfigured = false,
                hasGeminiKeyConfigured = false
            )
        )
        assertEquals(
            PairingUiFormatter.OnboardingStep.ENTER_GEMINI_KEY,
            PairingUiFormatter.resolveOnboardingStep(
                hasBridgeConfigured = true,
                hasGeminiKeyConfigured = false
            )
        )
        assertEquals(
            PairingUiFormatter.OnboardingStep.READY,
            PairingUiFormatter.resolveOnboardingStep(
                hasBridgeConfigured = true,
                hasGeminiKeyConfigured = true
            )
        )
    }

    @Test
    fun shouldPromptForGeminiKey_promptsOnceOnInitialSetupAndNeverOnSubsequentMachines() {
        // Fresh install without key and QR has no bootstrap key -> prompt once
        assertTrue(
            PairingUiFormatter.shouldPromptForGeminiKeyAfterPairing(
                isInitialOnboarding = true,
                hasGeminiKeyConfigured = false,
                bootstrapGeminiKeySaved = false
            )
        )
        // Fresh install where optional bootstrap key was saved -> do not prompt
        assertFalse(
            PairingUiFormatter.shouldPromptForGeminiKeyAfterPairing(
                isInitialOnboarding = true,
                hasGeminiKeyConfigured = false,
                bootstrapGeminiKeySaved = true
            )
        )
        // Subsequent machine added from Settings -> NEVER prompt again
        assertFalse(
            PairingUiFormatter.shouldPromptForGeminiKeyAfterPairing(
                isInitialOnboarding = false,
                hasGeminiKeyConfigured = true,
                bootstrapGeminiKeySaved = false
            )
        )
        assertFalse(
            PairingUiFormatter.shouldPromptForGeminiKeyAfterPairing(
                isInitialOnboarding = false,
                hasGeminiKeyConfigured = false,
                bootstrapGeminiKeySaved = false
            )
        )
    }

    @Test
    fun formatPairingConfirmation_surfacesAgyHermesRuntimesAndDiscoveredProfiles() {
        val summary = PairingUiFormatter.formatPairingConfirmation(
            bridgeName = "Dev Workstation",
            bridgeUrl = "https://workstation.example.ts.net:8765",
            runtimes = listOf("agy", "hermes"),
            discoveredProfiles = listOf("coder", "researcher", "ops"),
            bootstrapGeminiKeySaved = false
        )
        assertTrue(summary.contains("Dev Workstation"))
        assertTrue(summary.contains("Mutual Ed25519 verified"))
        assertTrue(summary.contains("AGY, Hermes"))
        assertTrue(summary.contains("Discovered profiles (3): coder, researcher, ops"))
        assertFalse(summary.contains("Provisioned"))
    }

    @Test
    fun formatMachineSubtitle_showsEnabledStatusAuthAndRuntimes() {
        val enabledBridge = FleetConfig.PairedBridge(
            bridgeId = "bridge_1",
            name = "Home Lab",
            url = "https://lab.example.ts.net:8765",
            bridgePubkey = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            pairedAt = 1700000000L,
            enabled = true,
            runtimes = listOf("agy", "hermes"),
            enabledRuntimes = listOf("agy", "hermes"),
            discoveredProfiles = listOf("coder", "ops")
        )
        val enabledSubtitle = PairingUiFormatter.formatMachineSubtitle(enabledBridge)
        assertTrue(enabledSubtitle.startsWith("Enabled · Ed25519 · AGY, Hermes · 2 profiles"))
        assertTrue(enabledSubtitle.contains("https://lab.example.ts.net:8765"))

        val disabledSubtitle = PairingUiFormatter.formatMachineSubtitle(enabledBridge.copy(enabled = false))
        assertTrue(disabledSubtitle.startsWith("Disabled · Ed25519 · AGY, Hermes · 2 profiles"))
    }

    @Test
    fun formatPairingError_mapsProtocolErrorCodesToActionableMessages() {
        val expired = PairingUiFormatter.formatPairingError(
            PaxAuthProtocol.ProtocolException(PaxAuthProtocol.ErrorCode.PAIRING_TOKEN_EXPIRED, "expired")
        )
        assertTrue(expired.contains("expired", ignoreCase = true))
        assertTrue(expired.contains("pax-bridge pair"))

        val mismatch = PairingUiFormatter.formatPairingError(
            PaxAuthProtocol.ProtocolException(PaxAuthProtocol.ErrorCode.BRIDGE_IDENTITY_MISMATCH, "mismatch")
        )
        assertTrue(mismatch.contains("signature", ignoreCase = true))
        assertTrue(mismatch.contains("aborted", ignoreCase = true))

        val malformed = PairingUiFormatter.formatPairingError(
            PaxAuthProtocol.ProtocolException(PaxAuthProtocol.ErrorCode.MALFORMED_PAYLOAD, "bad")
        )
        assertTrue(malformed.contains("pax://pair"))
    }

    @Test
    fun formatHeaderBridgeSummary_reflectsSimultaneousMultiBridgeState() {
        val b1 = FleetConfig.PairedBridge("b1", "Studio Mac", "https://a.example", "pk1", 1L, enabled = true)
        val b2 = FleetConfig.PairedBridge("b2", "Linux Box", "https://b.example", "pk2", 2L, enabled = true)
        assertEquals("No bridges", PairingUiFormatter.formatHeaderBridgeSummary(emptyList()))
        assertEquals("Studio Mac", PairingUiFormatter.formatHeaderBridgeSummary(listOf(b1), isSessionActive = false))
        assertEquals("2 bridges", PairingUiFormatter.formatHeaderBridgeSummary(listOf(b1, b2), isSessionActive = false))
        assertEquals(
            "2/2 bridges",
            PairingUiFormatter.formatHeaderBridgeSummary(listOf(b1, b2), listOf("Studio Mac", "Linux Box"), isSessionActive = true)
        )
        assertEquals(
            "1/2 bridges",
            PairingUiFormatter.formatHeaderBridgeSummary(listOf(b1, b2), listOf("Studio Mac"), isSessionActive = true)
        )
    }

    @Test
    fun formatAddedMachineToast_indicatesImmediateSimultaneousConnection() {
        val toast = PairingUiFormatter.formatAddedMachineToast(
            bridgeName = "Workstation B",
            runtimes = listOf("agy", "hermes")
        )
        assertEquals("Added Workstation B (AGY, Hermes) — connected", toast)
    }

    // ---- FleetConfig.renamePairedBridge tests ----

    @Test
    fun fleetConfig_renamePairedBridge_updatesNamePreservingOtherFields() {
        val bridge = FleetConfig.PairedBridge(
            bridgeId = "bridge_rename_1",
            name = "Old Name",
            url = "https://box.example.ts.net:8765",
            bridgePubkey = "pubkey_abc",
            pairedAt = 1700000000L,
            runtimes = listOf("agy", "hermes"),
            discoveredProfiles = listOf("coder")
        )
        FleetConfig.upsertPairedBridge(mockContext, bridge)

        val updated = FleetConfig.renamePairedBridge(mockContext, "bridge_rename_1", "  Studio Mac  ")
        assertNotNull(updated)
        assertEquals("Studio Mac", updated?.name)
        assertEquals("https://box.example.ts.net:8765", updated?.url)
        assertEquals("Studio Mac", FleetConfig.getPairedBridge(mockContext, "bridge_rename_1")?.name)

        // Blank name and unknown ID rejected without mutation
        assertNull(FleetConfig.renamePairedBridge(mockContext, "bridge_rename_1", "   "))
        assertNull(FleetConfig.renamePairedBridge(mockContext, "missing_id", "New Name"))
        assertEquals("Studio Mac", FleetConfig.getPairedBridge(mockContext, "bridge_rename_1")?.name)
    }

    // ---- Helpers ----

    private fun renderQrToLuminance(content: String, size: Int, invert: Boolean): ByteArray {
        val matrix = QRCodeWriter().encode(content, BarcodeFormat.QR_CODE, size, size)
        val out = ByteArray(size * size)
        val dark: Byte = if (invert) 0xFF.toByte() else 0x00.toByte()
        val light: Byte = if (invert) 0x00.toByte() else 0xFF.toByte()
        for (y in 0 until size) {
            val rowOffset = y * size
            for (x in 0 until size) {
                out[rowOffset + x] = if (matrix.get(x, y)) dark else light
            }
        }
        return out
    }

    private class InMemorySharedPreferences : SharedPreferences {
        private val data = LinkedHashMap<String, Any?>()

        override fun getAll(): MutableMap<String, *> = LinkedHashMap(data)
        override fun getString(key: String?, defValue: String?): String? =
            (data[key] as? String) ?: defValue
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

            override fun putString(key: String?, value: String?): SharedPreferences.Editor {
                if (key != null) pending[key] = value
                return this
            }
            override fun putStringSet(key: String?, values: MutableSet<String>?): SharedPreferences.Editor {
                if (key != null) pending[key] = values?.toSet()
                return this
            }
            override fun putInt(key: String?, value: Int): SharedPreferences.Editor {
                if (key != null) pending[key] = value
                return this
            }
            override fun putLong(key: String?, value: Long): SharedPreferences.Editor {
                if (key != null) pending[key] = value
                return this
            }
            override fun putFloat(key: String?, value: Float): SharedPreferences.Editor {
                if (key != null) pending[key] = value
                return this
            }
            override fun putBoolean(key: String?, value: Boolean): SharedPreferences.Editor {
                if (key != null) pending[key] = value
                return this
            }
            override fun remove(key: String?): SharedPreferences.Editor {
                if (key != null) pending[key] = REMOVED
                return this
            }
            override fun clear(): SharedPreferences.Editor {
                clearAll = true
                return this
            }
            override fun commit(): Boolean {
                apply()
                return true
            }
            override fun apply() {
                if (clearAll) data.clear()
                for ((k, v) in pending) {
                    if (v === REMOVED || v == null) data.remove(k) else data[k] = v
                }
            }
        }

        private companion object {
            val REMOVED = Any()
        }
    }
}
