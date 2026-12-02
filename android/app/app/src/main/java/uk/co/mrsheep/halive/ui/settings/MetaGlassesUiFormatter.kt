package uk.co.mrsheep.halive.ui.settings

import com.meta.wearable.dat.core.types.Device
import com.meta.wearable.dat.core.types.DeviceIdentifier
import com.meta.wearable.dat.core.types.DeviceType
import com.meta.wearable.dat.core.types.LinkState
import com.meta.wearable.dat.core.types.RegistrationState

/**
 * Pure-JVM summary of a Meta Wearables device for Settings UI rendering and unit testing.
 */
data class MetaGlassesDeviceSummary(
    val id: String,
    val name: String,
    val linkState: LinkState,
    val deviceTypeLabel: String? = null,
    val batteryLevel: Int? = null
)

/**
 * Pure-JVM formatting and state helpers for Meta Glasses registration and device status in Settings.
 */
object MetaGlassesUiFormatter {

    fun fromSdkDevice(identifier: DeviceIdentifier, device: Device?): MetaGlassesDeviceSummary {
        val rawName = device?.name?.trim().orEmpty()
        val typeLabel = device?.deviceType
            ?.takeIf { it != DeviceType.UNKNOWN }
            ?.description
            ?.takeIf { it.isNotBlank() }
        val resolvedName = rawName.ifBlank { typeLabel ?: "Meta Glasses (${identifier.identifier.take(8)})" }
        val battery = device?.batteryLevel?.takeIf { it in 0..100 }
        return MetaGlassesDeviceSummary(
            id = identifier.identifier,
            name = resolvedName,
            linkState = device?.linkState ?: LinkState.DISCONNECTED,
            deviceTypeLabel = typeLabel,
            batteryLevel = battery
        )
    }

    fun formatRegistrationStatus(
        state: RegistrationState,
        lastError: String? = null
    ): String {
        val base = when (state) {
            RegistrationState.REGISTERED -> "Status: Registered with Meta AI"
            RegistrationState.REGISTERING -> "Status: Registering in Meta AI app..."
            RegistrationState.UNREGISTERING -> "Status: Unregistering..."
            RegistrationState.AVAILABLE -> "Status: Not registered — tap Register Meta Glasses"
            RegistrationState.UNAVAILABLE -> "Status: Unavailable — install Meta AI app and pair glasses"
        }
        val err = lastError?.trim().orEmpty()
        return if (err.isNotEmpty()) "$base\nLast error: $err" else base
    }

    fun primaryActionLabel(state: RegistrationState): String = when (state) {
        RegistrationState.REGISTERED -> "Unregister Meta Glasses"
        RegistrationState.REGISTERING -> "Registering..."
        RegistrationState.UNREGISTERING -> "Unregistering..."
        RegistrationState.AVAILABLE,
        RegistrationState.UNAVAILABLE -> "Register Meta Glasses"
    }

    fun isPrimaryActionEnabled(state: RegistrationState): Boolean =
        state != RegistrationState.REGISTERING && state != RegistrationState.UNREGISTERING

    fun shouldTriggerRegistration(state: RegistrationState): Boolean =
        state != RegistrationState.REGISTERED

    fun formatDeviceLine(device: MetaGlassesDeviceSummary): String {
        val dot = when (device.linkState) {
            LinkState.CONNECTED -> "●"
            LinkState.CONNECTING -> "◐"
            LinkState.DISCONNECTED -> "○"
        }
        val linkLabel = when (device.linkState) {
            LinkState.CONNECTED -> "Connected"
            LinkState.CONNECTING -> "Connecting"
            LinkState.DISCONNECTED -> "Disconnected"
        }
        val parts = mutableListOf(device.name, linkLabel)
        device.batteryLevel?.let { parts.add("$it%") }
        return "$dot ${parts.joinToString(" · ")}"
    }

    fun formatDevicesSummary(
        state: RegistrationState,
        devices: List<MetaGlassesDeviceSummary>
    ): String {
        if (devices.isNotEmpty()) {
            return devices.joinToString("\n") { formatDeviceLine(it) }
        }
        return when (state) {
            RegistrationState.REGISTERED ->
                "No Meta glasses currently detected. Make sure your glasses are powered on and nearby."
            RegistrationState.REGISTERING ->
                "Complete registration in the Meta AI app to see your glasses here."
            RegistrationState.UNREGISTERING ->
                "Unregistering Meta glasses..."
            RegistrationState.AVAILABLE,
            RegistrationState.UNAVAILABLE ->
                "No registered Meta glasses yet. Tap 'Register Meta Glasses' to link via the Meta AI app."
        }
    }

    fun formatBridgeDeliveryStatus(
        enabledBridgeNames: List<String>,
        pendingOutboxCount: Int = 0
    ): String {
        val cleanNames = enabledBridgeNames.map { it.trim() }.filter { it.isNotEmpty() }
        val base = if (cleanNames.isEmpty()) {
            "Bridge delivery: Not configured — pair a bridge to upload captures over Ed25519 HTTP(S)"
        } else {
            "Bridge delivery: Ed25519 HTTP(S) ready via ${cleanNames.joinToString(", ")}"
        }
        return if (pendingOutboxCount > 0) {
            "$base ($pendingOutboxCount pending in outbox)"
        } else {
            base
        }
    }

    fun isUnregisteredErrorMessage(message: String?): Boolean {
        val lower = message?.lowercase().orEmpty()
        return lower.contains("unregistered") ||
            lower.contains("not registered") ||
            lower.contains("not_registered") ||
            lower.contains("registration")
    }

    fun recoveryInstructionForCaptureError(message: String?): String {
        val lower = message?.lowercase().orEmpty()
        return when {
            isUnregisteredErrorMessage(message) ->
                "No photo was taken. Your Meta glasses are not registered yet. Open Pax Settings and tap 'Register Meta Glasses' to link them in the Meta AI app, then try again."
            lower.contains("permission") || lower.contains("capability_denied") || lower.contains("unauthorized") ->
                "No photo was taken. Meta glasses camera permission is not granted. Open Pax Settings and tap 'Grant Camera Permission' in the Meta Glasses section, then try again."
            lower.contains("hinge_closed") || lower.contains("hinge") ->
                "No photo was taken. Your Meta glasses appear folded or closed. Open and put on your glasses, then try again."
            lower.contains("update_required") || lower.contains("insufficient_sdk_version") || lower.contains("out_of_stu_range") ->
                "No photo was taken. Your Meta AI app or glasses firmware needs an update before Pax can connect."
            lower.contains("battery_critical") || lower.contains("battery_low") ->
                "No photo was taken. Your Meta glasses battery is too low to capture a photo."
            lower.contains("thermal") || lower.contains("peak_power") ->
                "No photo was taken. Your Meta glasses are too warm or power-limited right now. Let them cool down and try again."
            lower.contains("session_already_exists") ->
                "No photo was taken. A previous Meta glasses session was still closing. Wait a moment and try again."
            lower.contains("no_eligible_device") || lower.contains("device_disconnected") || lower.contains("dwa_unavailable") ->
                "No photo was taken. Your Meta glasses are not currently reachable via the Meta AI app. Check that they are powered on, unfolded, and connected in Meta AI, then try again."
            else ->
                "No photo was taken. Check your Meta glasses connection and try again."
        }
    }
}
