package uk.co.mrsheep.halive

import com.meta.wearable.dat.core.types.DeviceIdentifier
import com.meta.wearable.dat.core.types.LinkState
import com.meta.wearable.dat.core.types.RegistrationState
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureErrorCode
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureResult
import uk.co.mrsheep.halive.services.glasses.GlassesEnvironmentChecker
import uk.co.mrsheep.halive.services.glasses.MetaCameraAccessSdkBridge
import uk.co.mrsheep.halive.services.glasses.MetaGlassesCameraProvider
import uk.co.mrsheep.halive.services.glasses.PairedGlassesDevice
import uk.co.mrsheep.halive.ui.settings.MetaGlassesDeviceSummary
import uk.co.mrsheep.halive.ui.settings.MetaGlassesUiFormatter

class MetaGlassesRegistrationUiTest {

    @Test
    fun `registration states format status, button labels, and action eligibility`() {
        assertEquals("Register Meta Glasses", MetaGlassesUiFormatter.primaryActionLabel(RegistrationState.AVAILABLE))
        assertEquals("Register Meta Glasses", MetaGlassesUiFormatter.primaryActionLabel(RegistrationState.UNAVAILABLE))
        assertEquals("Registering...", MetaGlassesUiFormatter.primaryActionLabel(RegistrationState.REGISTERING))
        assertEquals("Unregister Meta Glasses", MetaGlassesUiFormatter.primaryActionLabel(RegistrationState.REGISTERED))
        assertEquals("Unregistering...", MetaGlassesUiFormatter.primaryActionLabel(RegistrationState.UNREGISTERING))

        assertTrue(MetaGlassesUiFormatter.isPrimaryActionEnabled(RegistrationState.AVAILABLE))
        assertTrue(MetaGlassesUiFormatter.isPrimaryActionEnabled(RegistrationState.UNAVAILABLE))
        assertTrue(MetaGlassesUiFormatter.isPrimaryActionEnabled(RegistrationState.REGISTERED))
        assertFalse(MetaGlassesUiFormatter.isPrimaryActionEnabled(RegistrationState.REGISTERING))
        assertFalse(MetaGlassesUiFormatter.isPrimaryActionEnabled(RegistrationState.UNREGISTERING))

        assertTrue(MetaGlassesUiFormatter.shouldTriggerRegistration(RegistrationState.AVAILABLE))
        assertTrue(MetaGlassesUiFormatter.shouldTriggerRegistration(RegistrationState.UNAVAILABLE))
        assertFalse(MetaGlassesUiFormatter.shouldTriggerRegistration(RegistrationState.REGISTERED))

        val statusWithError = MetaGlassesUiFormatter.formatRegistrationStatus(
            RegistrationState.AVAILABLE,
            "Meta AI app not installed"
        )
        assertTrue(statusWithError.contains("Not registered"))
        assertTrue(statusWithError.contains("Meta AI app not installed"))
    }

    @Test
    fun `discovered devices format connection dots, battery, and empty state copy`() {
        val connected = MetaGlassesDeviceSummary(
            id = "dev-1",
            name = "Ray-Ban Meta Wayfarer",
            linkState = LinkState.CONNECTED,
            batteryLevel = 84
        )
        val disconnected = MetaGlassesDeviceSummary(
            id = "dev-2",
            name = "Ray-Ban Meta Headliner",
            linkState = LinkState.DISCONNECTED,
            batteryLevel = null
        )

        assertEquals("● Ray-Ban Meta Wayfarer · Connected · 84%", MetaGlassesUiFormatter.formatDeviceLine(connected))
        assertEquals("○ Ray-Ban Meta Headliner · Disconnected", MetaGlassesUiFormatter.formatDeviceLine(disconnected))

        val listSummary = MetaGlassesUiFormatter.formatDevicesSummary(
            RegistrationState.REGISTERED,
            listOf(connected, disconnected)
        )
        assertTrue(listSummary.contains("Ray-Ban Meta Wayfarer"))
        assertTrue(listSummary.contains("Ray-Ban Meta Headliner"))

        val emptyUnregistered = MetaGlassesUiFormatter.formatDevicesSummary(RegistrationState.AVAILABLE, emptyList())
        assertTrue(emptyUnregistered.contains("Register Meta Glasses"))

        val emptyRegistered = MetaGlassesUiFormatter.formatDevicesSummary(RegistrationState.REGISTERED, emptyList())
        assertTrue(emptyRegistered.contains("No Meta glasses currently detected"))

        val fallback = MetaGlassesUiFormatter.fromSdkDevice(DeviceIdentifier("abcdef1234567890"), null)
        assertEquals("Meta Glasses (abcdef12)", fallback.name)
        assertEquals(LinkState.DISCONNECTED, fallback.linkState)
    }

    @Test
    fun `unregistered SDK error produces actionable Settings registration recovery instruction`() = runBlocking {
        val checker = object : GlassesEnvironmentChecker {
            override fun hasBluetoothPermission() = true
            override fun hasCameraPermission() = true
            override fun findMetaGlassesDevice() = PairedGlassesDevice("Ray-Ban Meta", "AA:BB:CC:DD", isConnected = true)
        }
        val unregisteredBridge = object : MetaCameraAccessSdkBridge {
            override fun isSdkPresent() = true
            override suspend fun captureSingleStill(device: PairedGlassesDevice): ByteArray? {
                throw IllegalStateException("Failed to create Meta Wearables session: unregistered device")
            }
        }

        val provider = MetaGlassesCameraProvider(checker, unregisteredBridge)
        val result = provider.captureStill()

        assertTrue(result is GlassesCaptureResult.Failure)
        val failure = result as GlassesCaptureResult.Failure
        assertEquals(GlassesCaptureErrorCode.CAPTURE_FAILED, failure.code)
        assertTrue(failure.recoveryInstruction.contains("Register Meta Glasses"))
        assertTrue(failure.recoveryInstruction.contains("Meta AI app"))
    }

    @Test
    fun `bridge delivery status formats paired HTTP(S) targets and pending outbox count`() {
        val unconfigured = MetaGlassesUiFormatter.formatBridgeDeliveryStatus(emptyList(), pendingOutboxCount = 0)
        assertTrue(unconfigured.contains("Not configured"))
        assertTrue(unconfigured.contains("Ed25519 HTTP(S)"))

        val ready = MetaGlassesUiFormatter.formatBridgeDeliveryStatus(listOf("Workstation", "Laptop"), pendingOutboxCount = 2)
        assertTrue(ready.contains("Ed25519 HTTP(S) ready via Workstation, Laptop"))
        assertTrue(ready.contains("2 pending in outbox"))
    }
}
