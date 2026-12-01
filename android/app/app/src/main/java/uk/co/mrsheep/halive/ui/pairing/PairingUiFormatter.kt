package uk.co.mrsheep.halive.ui.pairing

import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.services.bridge.PairingResult
import uk.co.mrsheep.halive.services.bridge.PaxAuthProtocol

/**
 * Pure-JVM formatting and state-decision helpers for QR onboarding and Paired Machines UI.
 */
object PairingUiFormatter {

    enum class OnboardingStep {
        /** Fresh install or no bridge paired yet: scan QR / paste URI (or manual setup). */
        PAIR_BRIDGE,
        /** Bridge is paired, but no local/shared Gemini API key is saved yet: enter key once. */
        ENTER_GEMINI_KEY,
        /** Both a bridge and a Gemini API key are configured: ready to launch Pax. */
        READY
    }

    /**
     * Determines the current initial-onboarding step so fresh installs can pair a bridge via QR
     * without any pre-installed Gemini key, then enter the Gemini key once (or skip if bootstrapped).
     */
    fun resolveOnboardingStep(
        hasBridgeConfigured: Boolean,
        hasGeminiKeyConfigured: Boolean
    ): OnboardingStep = when {
        !hasBridgeConfigured -> OnboardingStep.PAIR_BRIDGE
        !hasGeminiKeyConfigured -> OnboardingStep.ENTER_GEMINI_KEY
        else -> OnboardingStep.READY
    }

    /**
     * Returns true when the onboarding flow should prompt the user for a Gemini API key
     * after completing QR pairing. Subsequent machine additions from Settings always pass
     * [isInitialOnboarding] = false and never prompt for the Gemini key again.
     */
    fun shouldPromptForGeminiKeyAfterPairing(
        isInitialOnboarding: Boolean,
        hasGeminiKeyConfigured: Boolean,
        bootstrapGeminiKeySaved: Boolean
    ): Boolean {
        if (!isInitialOnboarding) return false
        return !hasGeminiKeyConfigured && !bootstrapGeminiKeySaved
    }

    /**
     * Formats runtime identifiers (e.g., ["agy", "hermes"]) into user-facing display names.
     */
    fun formatRuntimes(runtimes: List<String>): String {
        val normalized = runtimes
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .distinct()
            .ifEmpty { FleetConfig.DEFAULT_RUNTIMES }
        return normalized.joinToString(", ") { runtime ->
            when (runtime.lowercase()) {
                "agy" -> "AGY"
                "hermes" -> "Hermes"
                else -> runtime.replaceFirstChar { it.uppercase() }
            }
        }
    }

    /**
     * Formats a concise, user-facing confirmation message after successful mutual Ed25519 pairing,
     * surfacing automatically onboarded AGY & Hermes runtimes and discovered profiles.
     */
    fun formatPairingConfirmation(result: PairingResult): String {
        return formatPairingConfirmation(
            bridgeName = result.bridge.name,
            bridgeUrl = result.bridge.url,
            runtimes = result.bridge.enabledRuntimes.ifEmpty { result.bridge.runtimes },
            discoveredProfiles = result.bridge.discoveredProfiles,
            bootstrapGeminiKeySaved = result.bootstrapGeminiKeySaved
        )
    }

    fun formatPairingConfirmation(
        bridgeName: String,
        bridgeUrl: String,
        runtimes: List<String>,
        discoveredProfiles: List<String>,
        bootstrapGeminiKeySaved: Boolean
    ): String {
        val sb = StringBuilder()
        sb.append("Paired with ").append(bridgeName.ifBlank { bridgeUrl })
        sb.append("\nURL: ").append(bridgeUrl)
        sb.append("\nAuth: Mutual Ed25519 verified")
        sb.append("\nOnboarded runtimes: ").append(formatRuntimes(runtimes))
        if (discoveredProfiles.isNotEmpty()) {
            val preview = discoveredProfiles.take(5).joinToString(", ")
            val suffix = if (discoveredProfiles.size > 5) " (+${discoveredProfiles.size - 5} more)" else ""
            sb.append("\nDiscovered profiles (${discoveredProfiles.size}): ").append(preview).append(suffix)
        } else {
            sb.append("\nProfiles: Default profiles ready")
        }
        if (bootstrapGeminiKeySaved) {
            sb.append("\nGemini API key: Provisioned and stored encrypted on-device")
        }
        return sb.toString()
    }

    /**
     * Returns whether a newly paired machine should become the active bridge immediately.
     *
     * Pairing is allowed during an active voice call, but we keep the current call's bridge active
     * until the call ends (the newly paired machine is saved in standby).
     */
    fun shouldSetPairedMachineActive(isCallActive: Boolean): Boolean = !isCallActive

    /**
     * Formats the confirmation toast shown after adding a machine from Settings.
     */
    fun formatAddedMachineToast(
        bridgeName: String,
        runtimes: List<String>,
        activatedImmediately: Boolean
    ): String {
        val label = bridgeName.ifBlank { "Machine" }
        val runtimeSummary = formatRuntimes(runtimes)
        return if (activatedImmediately) {
            "Added $label ($runtimeSummary)"
        } else {
            "Added $label ($runtimeSummary) — tap Switch after call to activate"
        }
    }

    /**
     * Formats the subtitle metadata shown for each machine in the Paired Machines list.
     */
    fun formatMachineSubtitle(bridge: FleetConfig.PairedBridge, isActive: Boolean): String {
        val status = if (isActive) "Active" else "Standby"
        val auth = if (bridge.bridgePubkey.isNotBlank()) "Ed25519" else "Bearer"
        val runtimes = formatRuntimes(bridge.enabledRuntimes.ifEmpty { bridge.runtimes })
        val profilesPart = if (bridge.discoveredProfiles.isNotEmpty()) {
            " · ${bridge.discoveredProfiles.size} profiles"
        } else {
            ""
        }
        return "$status · $auth · $runtimes$profilesPart\n${bridge.url}"
    }

    /**
     * Converts pairing exceptions into clear, actionable error messages for the scanner/onboarding UI.
     */
    fun formatPairingError(error: Throwable): String {
        if (error is PaxAuthProtocol.ProtocolException) {
            return when (error.code) {
                PaxAuthProtocol.ErrorCode.PAIRING_TOKEN_EXPIRED ->
                    "This QR code has expired. Run 'pax-bridge pair' on your workstation to generate a fresh code."
                PaxAuthProtocol.ErrorCode.PAIRING_TOKEN_UNKNOWN,
                PaxAuthProtocol.ErrorCode.PAIRING_TOKEN_USED ->
                    "Invalid or already-used pairing token. Generate a fresh QR code with 'pax-bridge pair'."
                PaxAuthProtocol.ErrorCode.BRIDGE_IDENTITY_MISMATCH ->
                    "Security check failed: the bridge's cryptographic signature did not match the scanned QR code. Pairing aborted."
                PaxAuthProtocol.ErrorCode.MALFORMED_PAYLOAD ->
                    "Not a valid Pax pairing QR code or URI. Expected a pax://pair?d=... URI."
                PaxAuthProtocol.ErrorCode.UNSUPPORTED_VERSION ->
                    "Unsupported pairing protocol version. Update Pax or your bridge and try again."
                else -> error.message ?: "Pairing error (${error.code})"
            }
        }
        val msg = error.message?.trim().orEmpty()
        return if (msg.isNotEmpty()) {
            "Could not complete pairing: $msg"
        } else {
            "Could not reach the bridge. Check that it is running and reachable over Tailscale or LAN."
        }
    }
}
