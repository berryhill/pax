package uk.co.mrsheep.halive.ui

import android.content.Intent
import android.os.Bundle
import android.view.View
import android.widget.Button
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.viewModels
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig

class OnboardingActivity : AppCompatActivity() {

    private val viewModel: OnboardingViewModel by viewModels()

    private lateinit var geminiApiKeyLayout: TextInputLayout
    private lateinit var geminiApiKeyInput: TextInputEditText
    private lateinit var fleetUrlLayout: TextInputLayout
    private lateinit var fleetUrlInput: TextInputEditText
    private lateinit var fleetTokenInput: TextInputEditText
    private lateinit var progressBar: ProgressBar
    private lateinit var statusText: TextView
    private lateinit var connectButton: Button
    private lateinit var saveOfflineButton: Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_onboarding)

        initViews()
        observeState()
        prefillExistingValues()
    }

    private fun initViews() {
        geminiApiKeyLayout = findViewById(R.id.geminiApiKeyLayout)
        geminiApiKeyInput = findViewById(R.id.geminiApiKeyInput)
        fleetUrlLayout = findViewById(R.id.fleetUrlLayout)
        fleetUrlInput = findViewById(R.id.fleetUrlInput)
        fleetTokenInput = findViewById(R.id.fleetTokenInput)
        progressBar = findViewById(R.id.progressBar)
        statusText = findViewById(R.id.statusText)
        connectButton = findViewById(R.id.connectButton)
        saveOfflineButton = findViewById(R.id.saveOfflineButton)

        connectButton.setOnClickListener {
            submit(testConnection = true)
        }

        saveOfflineButton.setOnClickListener {
            submit(testConnection = false)
        }
    }

    private fun prefillExistingValues() {
        GeminiConfig.getLocalApiKey(this)?.let { geminiApiKeyInput.setText(it) }
        FleetConfig.getBaseUrl(this)?.let { fleetUrlInput.setText(it) }
        FleetConfig.getBearerToken(this)?.let { fleetTokenInput.setText(it) }
    }

    private fun submit(testConnection: Boolean) {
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
                        statusText.visibility = View.GONE
                    }
                    OnboardingState.Testing -> {
                        setLoading(true)
                        statusText.visibility = View.VISIBLE
                        statusText.text = "Connecting to Fleet MCP bridge..."
                    }
                    is OnboardingState.ValidationError -> {
                        setLoading(false)
                        state.geminiError?.let { geminiApiKeyLayout.error = it }
                        state.urlError?.let { fleetUrlLayout.error = it }
                        statusText.visibility = View.GONE
                    }
                    is OnboardingState.ConnectionError -> {
                        setLoading(false)
                        statusText.visibility = View.VISIBLE
                        statusText.text = "Connection failed: ${state.error}\n\nCheck that the bridge is running and reachable over Tailscale/LAN, or tap 'Save Without Testing'."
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
