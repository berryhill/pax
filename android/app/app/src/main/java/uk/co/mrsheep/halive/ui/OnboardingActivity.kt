package uk.co.mrsheep.halive.ui

import android.content.Intent
import android.os.Bundle
import android.view.View
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.google.android.material.button.MaterialButton
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.ui.pairing.PairingUiFormatter
import uk.co.mrsheep.halive.ui.pairing.QrScannerActivity

class OnboardingActivity : AppCompatActivity() {

    private val viewModel: OnboardingViewModel by viewModels()

    // QR-first onboarding views
    private lateinit var pairedBridgeSummaryText: TextView
    private lateinit var scanQrButton: MaterialButton
    private lateinit var pasteUriButton: MaterialButton
    private lateinit var geminiConfiguredStatusText: TextView
    private lateinit var geminiApiKeyLayout: TextInputLayout
    private lateinit var geminiApiKeyInput: TextInputEditText
    private lateinit var finishOnboardingButton: MaterialButton

    // Collapsible manual / Local Termux views
    private lateinit var toggleManualSetupButton: MaterialButton
    private lateinit var manualSetupContainer: LinearLayout
    private lateinit var fleetUrlLayout: TextInputLayout
    private lateinit var fleetUrlInput: TextInputEditText
    private lateinit var fleetTokenInput: TextInputEditText
    private lateinit var termuxPresetButton: Button
    private lateinit var remotePresetButton: Button
    private lateinit var progressBar: ProgressBar
    private lateinit var statusText: TextView
    private lateinit var connectButton: Button
    private lateinit var saveOfflineButton: Button

    private var lastBootstrapKeySaved: Boolean = false

    private val qrScannerLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == RESULT_OK) {
            val data = result.data
            lastBootstrapKeySaved = data?.getBooleanExtra(
                QrScannerActivity.RESULT_BOOTSTRAP_KEY_SAVED,
                false
            ) ?: false

            val bridgeName = data?.getStringExtra(QrScannerActivity.RESULT_BRIDGE_NAME).orEmpty()
            val bridgeUrl = data?.getStringExtra(QrScannerActivity.RESULT_BRIDGE_URL).orEmpty()
            val runtimes = data?.getStringArrayListExtra(QrScannerActivity.RESULT_RUNTIMES)
                ?: ArrayList(FleetConfig.DEFAULT_RUNTIMES)
            val profiles = data?.getStringArrayListExtra(QrScannerActivity.RESULT_PROFILES)
                ?: arrayListOf()

            if (bridgeUrl.isNotBlank()) {
                pairedBridgeSummaryText.text = PairingUiFormatter.formatPairingConfirmation(
                    bridgeName = bridgeName,
                    bridgeUrl = bridgeUrl,
                    runtimes = runtimes,
                    discoveredProfiles = profiles,
                    bootstrapGeminiKeySaved = lastBootstrapKeySaved
                )
                pairedBridgeSummaryText.visibility = View.VISIBLE
            }

            refreshStepUi()

            val needsGeminiKey = PairingUiFormatter.shouldPromptForGeminiKeyAfterPairing(
                isInitialOnboarding = true,
                hasGeminiKeyConfigured = GeminiConfig.isConfigured(this),
                bootstrapGeminiKeySaved = lastBootstrapKeySaved
            )
            if (needsGeminiKey) {
                geminiApiKeyInput.requestFocus()
                statusText.visibility = View.VISIBLE
                statusText.text = "Bridge paired! Enter your Gemini API key once below to finish setup."
            } else {
                statusText.visibility = View.VISIBLE
                statusText.text = "Bridge paired and Gemini API key ready. Tap 'Continue to Pax' to start."
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_onboarding)

        initViews()
        observeState()
        prefillExistingValues()
        refreshStepUi()
    }

    private fun initViews() {
        pairedBridgeSummaryText = findViewById(R.id.pairedBridgeSummaryText)
        scanQrButton = findViewById(R.id.scanQrButton)
        pasteUriButton = findViewById(R.id.pasteUriButton)
        geminiConfiguredStatusText = findViewById(R.id.geminiConfiguredStatusText)
        geminiApiKeyLayout = findViewById(R.id.geminiApiKeyLayout)
        geminiApiKeyInput = findViewById(R.id.geminiApiKeyInput)
        finishOnboardingButton = findViewById(R.id.finishOnboardingButton)

        toggleManualSetupButton = findViewById(R.id.toggleManualSetupButton)
        manualSetupContainer = findViewById(R.id.manualSetupContainer)
        fleetUrlLayout = findViewById(R.id.fleetUrlLayout)
        fleetUrlInput = findViewById(R.id.fleetUrlInput)
        fleetTokenInput = findViewById(R.id.fleetTokenInput)
        termuxPresetButton = findViewById(R.id.termuxPresetButton)
        remotePresetButton = findViewById(R.id.remotePresetButton)
        progressBar = findViewById(R.id.progressBar)
        statusText = findViewById(R.id.statusText)
        connectButton = findViewById(R.id.connectButton)
        saveOfflineButton = findViewById(R.id.saveOfflineButton)

        scanQrButton.setOnClickListener {
            qrScannerLauncher.launch(
                QrScannerActivity.createIntent(
                    context = this,
                    title = "Scan Bridge QR Code",
                    subtitle = "Run 'pax-bridge pair' on your workstation and scan the QR code, or paste the pairing URI below.",
                    setActive = true,
                    focusPaste = false
                )
            )
        }

        pasteUriButton.setOnClickListener {
            qrScannerLauncher.launch(
                QrScannerActivity.createIntent(
                    context = this,
                    title = "Paste Bridge Pairing URI",
                    subtitle = "Paste the pax://pair?d=... URI printed by 'pax-bridge pair' on your workstation.",
                    setActive = true,
                    focusPaste = true
                )
            )
        }

        finishOnboardingButton.setOnClickListener {
            geminiApiKeyLayout.error = null
            val apiKey = geminiApiKeyInput.text?.toString()?.trim().orEmpty()
            viewModel.completeQrOnboarding(apiKey)
        }

        toggleManualSetupButton.setOnClickListener {
            val showing = manualSetupContainer.visibility == View.VISIBLE
            manualSetupContainer.visibility = if (showing) View.GONE else View.VISIBLE
            toggleManualSetupButton.text = if (showing) {
                "Manual / Local Termux Setup (Advanced) ▾"
            } else {
                "Manual / Local Termux Setup (Advanced) ▴"
            }
        }

        termuxPresetButton.setOnClickListener {
            val saved = FleetConfig.getPairedBridge(this, FleetConfig.LOCAL_TERMUX_BRIDGE_ID)
            fleetUrlInput.setText(saved?.url?.ifBlank { FleetConfig.LOCAL_TERMUX_URL } ?: FleetConfig.LOCAL_TERMUX_URL)
            fleetTokenInput.setText(saved?.bearerToken.orEmpty())
            fleetUrlLayout.error = null
            statusText.visibility = View.VISIBLE
            statusText.text = "Selected Local Termux preset (${FleetConfig.LOCAL_TERMUX_URL}). Paste your Bearer token from bridge/.env."
        }

        remotePresetButton.setOnClickListener {
            val saved = FleetConfig.getPairedBridges(this).firstOrNull { !FleetConfig.isLoopbackUrl(it.url) }
            fleetUrlInput.setText(saved?.url.orEmpty())
            fleetTokenInput.setText(saved?.bearerToken.orEmpty())
            fleetUrlLayout.error = null
            fleetUrlInput.requestFocus()
            statusText.visibility = View.VISIBLE
            statusText.text = "Enter your remote Tailscale or LAN Fleet MCP URL and Bearer token."
        }

        connectButton.setOnClickListener {
            submitManual(testConnection = true)
        }

        saveOfflineButton.setOnClickListener {
            submitManual(testConnection = false)
        }
    }

    private fun prefillExistingValues() {
        GeminiConfig.getLocalApiKey(this)?.let { geminiApiKeyInput.setText(it) }
        val existingUrl = FleetConfig.getBaseUrl(this)
        if (existingUrl != null) {
            fleetUrlInput.setText(existingUrl)
        } else {
            fleetUrlInput.setText(FleetConfig.LOCAL_TERMUX_URL)
        }
        FleetConfig.getBearerToken(this)?.let { fleetTokenInput.setText(it) }
    }

    private fun refreshStepUi() {
        val firstBridge = FleetConfig.getEnabledBridges(this).firstOrNull()
            ?: FleetConfig.getPairedBridges(this).firstOrNull()
        val hasBridge = FleetConfig.isConfigured(this)
        val hasGeminiKey = GeminiConfig.isConfigured(this)

        if (firstBridge != null && pairedBridgeSummaryText.visibility != View.VISIBLE) {
            pairedBridgeSummaryText.text = PairingUiFormatter.formatPairingConfirmation(
                bridgeName = firstBridge.name,
                bridgeUrl = firstBridge.url,
                runtimes = firstBridge.enabledRuntimes.ifEmpty { firstBridge.runtimes },
                discoveredProfiles = firstBridge.discoveredProfiles,
                bootstrapGeminiKeySaved = lastBootstrapKeySaved
            )
            pairedBridgeSummaryText.visibility = View.VISIBLE
        }

        if (hasBridge) {
            scanQrButton.text = "Scan Another QR"
        } else {
            scanQrButton.text = "Scan QR Code"
        }

        if (hasGeminiKey) {
            geminiConfiguredStatusText.visibility = View.VISIBLE
            geminiApiKeyLayout.visibility = View.GONE
        } else {
            geminiConfiguredStatusText.visibility = View.GONE
            geminiApiKeyLayout.visibility = View.VISIBLE
        }

        val step = PairingUiFormatter.resolveOnboardingStep(
            hasBridgeConfigured = hasBridge,
            hasGeminiKeyConfigured = hasGeminiKey
        )
        finishOnboardingButton.isEnabled = hasBridge
        finishOnboardingButton.text = when (step) {
            PairingUiFormatter.OnboardingStep.PAIR_BRIDGE -> "Pair a Bridge First"
            PairingUiFormatter.OnboardingStep.ENTER_GEMINI_KEY -> "Save Key & Continue"
            PairingUiFormatter.OnboardingStep.READY -> "Continue to Pax"
        }
    }

    private fun submitManual(testConnection: Boolean) {
        geminiApiKeyLayout.error = null
        fleetUrlLayout.error = null

        val apiKey = geminiApiKeyInput.text?.toString()?.trim().orEmpty()
        val fleetUrl = fleetUrlInput.text?.toString()?.trim().orEmpty()
        val bearerToken = fleetTokenInput.text?.toString()?.trim().orEmpty()

        viewModel.saveAndConnect(
            apiKey = apiKey,
            fleetUrl = fleetUrl,
            bearerToken = bearerToken,
            testConnection = testConnection
        )
    }

    private fun observeState() {
        lifecycleScope.launch {
            viewModel.onboardingState.collect { state ->
                when (state) {
                    OnboardingState.Idle -> {
                        setLoading(false)
                    }
                    OnboardingState.Testing -> {
                        setLoading(true)
                        statusText.visibility = View.VISIBLE
                        statusText.text = "Saving configuration..."
                    }
                    is OnboardingState.ValidationError -> {
                        setLoading(false)
                        state.geminiError?.let {
                            geminiApiKeyLayout.visibility = View.VISIBLE
                            geminiApiKeyLayout.error = it
                        }
                        state.urlError?.let { fleetUrlLayout.error = it }
                    }
                    is OnboardingState.ConnectionError -> {
                        setLoading(false)
                        statusText.visibility = View.VISIBLE
                        val currentUrl = fleetUrlInput.text?.toString()?.trim().orEmpty()
                        statusText.text = if (manualSetupContainer.visibility == View.VISIBLE && FleetConfig.isLoopbackUrl(currentUrl)) {
                            "Termux bridge stopped (open Termux and run sv up pax-bridge)\n\nDetails: ${state.error}"
                        } else {
                            state.error
                        }
                    }
                    is OnboardingState.Finished -> {
                        val intent = Intent(this@OnboardingActivity, MainActivity::class.java)
                        intent.flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK
                        startActivity(intent)
                        finish()
                    }
                }
            }
        }
    }

    private fun setLoading(loading: Boolean) {
        progressBar.visibility = if (loading) View.VISIBLE else View.GONE
        scanQrButton.isEnabled = !loading
        pasteUriButton.isEnabled = !loading
        finishOnboardingButton.isEnabled = !loading && FleetConfig.isConfigured(this)
        connectButton.isEnabled = !loading
        saveOfflineButton.isEnabled = !loading
        connectButton.text = if (loading) "Connecting..." else "Test & Save"
    }
}

sealed class OnboardingState {
    object Idle : OnboardingState()
    object Testing : OnboardingState()
    data class ValidationError(val geminiError: String? = null, val urlError: String? = null) : OnboardingState()
    data class ConnectionError(val error: String) : OnboardingState()
    data class Finished(val toolCount: Int = 0) : OnboardingState()
}
