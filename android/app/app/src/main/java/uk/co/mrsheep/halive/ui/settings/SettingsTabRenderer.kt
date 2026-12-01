package uk.co.mrsheep.halive.ui.settings

import android.content.Context
import android.content.Intent
import android.text.InputType
import android.view.Gravity
import android.widget.ArrayAdapter
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.fragment.app.FragmentManager
import com.google.android.material.button.MaterialButton
import com.google.android.material.card.MaterialCardView
import com.google.android.material.switchmaterial.SwitchMaterial
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.BuildConfig
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.CameraConfig
import uk.co.mrsheep.halive.core.CameraFrameRate
import uk.co.mrsheep.halive.core.CameraResolution
import uk.co.mrsheep.halive.core.DebugConfig
import uk.co.mrsheep.halive.core.DummyToolsConfig
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.HAConfig
import uk.co.mrsheep.halive.core.LiveSessionConfig
import uk.co.mrsheep.halive.core.LiveSessionSettings
import uk.co.mrsheep.halive.core.PerformanceMode
import uk.co.mrsheep.halive.core.QuickMessage
import uk.co.mrsheep.halive.core.QuickMessageConfig
import uk.co.mrsheep.halive.core.ThemeConfig
import uk.co.mrsheep.halive.core.WakeWordConfig
import uk.co.mrsheep.halive.core.WakeWordRuntime
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient
import uk.co.mrsheep.halive.ui.DebugLogsBottomSheet
import uk.co.mrsheep.halive.ui.MemoryBottomSheet
import uk.co.mrsheep.halive.ui.SettingsActivity
import uk.co.mrsheep.halive.ui.pairing.PairingUiFormatter
import uk.co.mrsheep.halive.ui.skills.SkillsInspectorBottomSheet
import java.util.UUID

/**
 * Modular Pax v3 Settings tab renderer (#17, #39):
 * - Active-call read-only lock banner with quick "End Call" unlock
 * - Paired Machines list (Add Machine via QR / Paste URI, Switch, Test, Rename, Remove)
 * - Fleet MCP Bridge manual presets (Termux Local / Tailscale Host), masked Bearer token, Test & Save
 * - Gemini Live API status + Edit/Rotate Key (KeyStore + WSS/PCM/AEC/WakeLock/resumption)
 * - Wake Word settings (gated by BuildConfig.HAS_WAKE_WORD)
 * - Camera resolution/FPS settings
 * - Quick Messages Manager (Add, Edit, Toggle, Delete)
 * - Always-On Memory, Debug Logs, Diagnostics & Home Assistant parity
 */
class SettingsTabRenderer(
    private val context: Context,
    private val scope: CoroutineScope,
    private val fragmentManager: FragmentManager,
    private val isCallActiveProvider: () -> Boolean,
    private val onEndCall: () -> Unit,
    private val onRefreshHeader: () -> Unit,
    private val onRefreshQuickMessages: () -> Unit,
    private val onShowCrashLogs: () -> Unit,
    private val onAddMachine: (focusPaste: Boolean) -> Unit
) {

    fun render(container: LinearLayout) {
        container.removeAllViews()
        val app = context.applicationContext as HAGeminiApp
        val locked = isCallActiveProvider()

        container.addView(TextView(context).apply {
            text = "Pax Settings"
            textSize = 18f
            setPadding(4, 4, 4, 10)
        })

        // 1. Active-call read-only lock banner with quick End Call unlock
        if (locked) {
            val banner = makeCard()
            val row = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            row.addView(TextView(context).apply {
                text = "Active call in progress — endpoint/key edits locked"
                textSize = 12f
                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            })
            row.addView(MaterialButton(context).apply {
                text = "End Call"
                isAllCaps = false
                textSize = 12f
                setOnClickListener {
                    onEndCall()
                    render(container)
                }
            })
            banner.addView(row)
            container.addView(banner)
        }

        // 1b. Paired Machines Management (QR Onboarding & Multi-Bridge Switcher)
        renderPairedMachinesCard(container, app, locked)

        // 2. Fleet MCP Bridge section (Termux Local / Tailscale Host presets)
        val bridgeCard = makeCard()
        val bridgeCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        bridgeCol.addView(sectionTitle("Fleet MCP Bridge"))

        var selectedProfile = FleetConfig.getActiveProfile(context)
        val initialEndpoint = FleetConfig.getProfileEndpoint(context, selectedProfile)

        val urlInput = EditText(context).apply {
            hint = "http://127.0.0.1:8765 or Tailscale host URL"
            setText(FleetConfig.getBaseUrl(context) ?: initialEndpoint.url)
            setSingleLine(true)
            isEnabled = !locked
        }
        val tokenInput = EditText(context).apply {
            hint = "Bearer Token (masked)"
            setText(FleetConfig.getBearerToken(context) ?: initialEndpoint.bearerToken)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            setSingleLine(true)
            isEnabled = !locked
        }

        val presetRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        presetRow.addView(smallBtn("Termux Local") {
            if (locked) return@smallBtn
            selectedProfile = FleetConfig.EndpointProfile.LOCAL_TERMUX
            val ep = FleetConfig.getProfileEndpoint(context, selectedProfile)
            urlInput.setText(ep.url.ifBlank { FleetConfig.LOCAL_TERMUX_URL })
            tokenInput.setText(ep.bearerToken)
        })
        presetRow.addView(smallBtn("Tailscale Host") {
            if (locked) return@smallBtn
            selectedProfile = FleetConfig.EndpointProfile.REMOTE_HOST
            val ep = FleetConfig.getProfileEndpoint(context, selectedProfile)
            urlInput.setText(ep.url)
            tokenInput.setText(ep.bearerToken)
        })
        bridgeCol.addView(presetRow)
        bridgeCol.addView(urlInput)
        bridgeCol.addView(tokenInput)

        val bridgeStatusText = TextView(context).apply {
            text = "Active profile: ${selectedProfile.name} · Bearer auth: ${if (FleetConfig.hasBearerToken(context)) "Configured" else "Unset"}"
            textSize = 11f
            setPadding(0, 4, 0, 6)
        }
        bridgeCol.addView(bridgeStatusText)

        val bridgeActions = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        bridgeActions.addView(smallBtn("Test Connection") {
            bridgeStatusText.text = "Testing /health..."
            scope.launch {
                FleetBridgeClient.fromContext(context).testHealth().onSuccess { h ->
                    bridgeStatusText.text = "OK (${h.latencyMs}ms) · skills=${h.skillsIndexed} · jobs=${h.activeJobs} · rooms=${h.activeRooms}"
                }.onFailure { err ->
                    bridgeStatusText.text = "Health check failed: ${err.message}"
                }
            }
        })
        bridgeActions.addView(MaterialButton(context).apply {
            text = "Save"
            isAllCaps = false
            textSize = 12f
            isEnabled = !locked
            setOnClickListener {
                val u = urlInput.text?.toString()?.trim().orEmpty()
                val t = tokenInput.text?.toString()?.trim().orEmpty()
                if (!FleetConfig.isValidUrl(u)) {
                    Toast.makeText(context, "Enter a valid http:// or https:// bridge URL", Toast.LENGTH_SHORT).show()
                    return@setOnClickListener
                }
                FleetConfig.saveProfileConfig(context, selectedProfile, u, t)
                app.reloadFleetConfig()
                onRefreshHeader()
                bridgeStatusText.text = "Saved ${selectedProfile.name} ($u)"
                Toast.makeText(context, "Fleet Bridge settings saved", Toast.LENGTH_SHORT).show()
            }
        })
        bridgeCol.addView(bridgeActions)
        bridgeCard.addView(bridgeCol)
        container.addView(bridgeCard)

        // 3. Gemini Live API status + Edit/Rotate Key
        val geminiCard = makeCard()
        val geminiCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        geminiCol.addView(sectionTitle("Gemini Live API"))
        val keyConfigured = GeminiConfig.isConfigured(context)
        geminiCol.addView(TextView(context).apply {
            text = "Encrypted KeyStore key: ${if (keyConfigured) "Configured (reused across all paired machines)" else "Not set"}\nTransport: Direct WSS · 16k/24k PCM · Hardware AEC · WakeLock · Resumption"
            textSize = 12f
            setPadding(0, 0, 0, 6)
        })
        geminiCol.addView(smallBtn(if (keyConfigured) "Edit / Rotate Gemini Key" else "Set Gemini Key") {
            if (locked) return@smallBtn
            showEditGeminiKeyDialog(container)
        }.apply { isEnabled = !locked })
        geminiCard.addView(geminiCol)
        container.addView(geminiCard)

        // 3b. Live Session Tuning (Thinking Level + Context Window Compression)
        val tuningCard = makeCard()
        val tuningCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        tuningCol.addView(sectionTitle("Live Session Tuning"))

        val thinkingLabel = TextView(context).apply {
            text = "Thinking Level (Active Profile):"
            textSize = 12f
        }
        val thinkingOptions = listOf("Minimal", "Low", "Medium", "High")
        val thinkingValues = listOf("minimal", "low", "medium", "high")
        var updatingTuningUi = false
        val thinkingSpinner = Spinner(context).apply {
            adapter = ArrayAdapter(context, android.R.layout.simple_spinner_dropdown_item, thinkingOptions)
            isEnabled = !locked
        }
        scope.launch {
            val active = app.profileService.getActiveProfile()
            if (active != null) {
                updatingTuningUi = true
                try {
                    thinkingLabel.text = "Thinking Level (${active.name}):"
                    val idx = thinkingValues.indexOf(active.thinkingLevel.lowercase()).takeIf { it >= 0 } ?: 2
                    thinkingSpinner.setSelection(idx, false)
                } finally {
                    updatingTuningUi = false
                }
            }
        }
        thinkingSpinner.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: android.view.View?, position: Int, id: Long) {
                if (updatingTuningUi || locked) return
                val chosen = thinkingValues.getOrNull(position) ?: return
                scope.launch {
                    val active = app.profileService.getActiveProfile() ?: return@launch
                    if (!active.thinkingLevel.equals(chosen, ignoreCase = true)) {
                        app.profileService.updateProfile(active.copy(thinkingLevel = chosen))
                        onRefreshHeader()
                        Toast.makeText(
                            context,
                            "Thinking level set to ${thinkingOptions[position]} (${active.name})",
                            Toast.LENGTH_SHORT
                        ).show()
                    }
                }
            }

            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
        }

        val currentLive = LiveSessionConfig.getSettings(context)
        val compressionSummary = TextView(context).apply {
            textSize = 12f
            setPadding(0, 2, 0, 6)
        }
        val triggerInput = EditText(context).apply {
            hint = "Trigger (8k–120k)"
            inputType = InputType.TYPE_CLASS_NUMBER
            setSingleLine(true)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val targetInput = EditText(context).apply {
            hint = "Target (4k–100k)"
            inputType = InputType.TYPE_CLASS_NUMBER
            setSingleLine(true)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val compressionSwitch = SwitchMaterial(context).apply {
            text = "Context window compression"
            isEnabled = !locked
        }
        val applyTokensBtn = MaterialButton(context).apply {
            text = "Apply Tokens"
            isAllCaps = false
            textSize = 12f
        }

        fun bindCompression(s: LiveSessionSettings) {
            updatingTuningUi = true
            try {
                compressionSwitch.isChecked = s.compressionEnabled
                triggerInput.setText(s.compressionTriggerTokens.toString())
                targetInput.setText(s.compressionTargetTokens.toString())
                compressionSummary.text = if (s.compressionEnabled) {
                    "Trigger: ${String.format("%,d", s.compressionTriggerTokens)} · Target: ${String.format("%,d", s.compressionTargetTokens)} tokens (applies next call)"
                } else {
                    "Disabled — uses full uncompacted window (applies next call)"
                }
                val editable = s.compressionEnabled && !locked
                triggerInput.isEnabled = editable
                targetInput.isEnabled = editable
                applyTokensBtn.isEnabled = editable
            } finally {
                updatingTuningUi = false
            }
        }
        bindCompression(currentLive)

        compressionSwitch.setOnCheckedChangeListener { _, checked ->
            if (updatingTuningUi || locked) return@setOnCheckedChangeListener
            val saved = LiveSessionConfig.saveSettings(
                context,
                LiveSessionConfig.getSettings(context).copy(compressionEnabled = checked)
            )
            bindCompression(saved)
            Toast.makeText(
                context,
                if (saved.compressionEnabled) "Context compression enabled" else "Context compression disabled",
                Toast.LENGTH_SHORT
            ).show()
        }

        val tokenRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        tokenRow.addView(triggerInput)
        tokenRow.addView(targetInput)

        fun applyCompressionPreset(trigger: Long, target: Long) {
            if (locked) return
            val saved = LiveSessionConfig.saveSettings(
                context,
                LiveSessionSettings(
                    compressionEnabled = true,
                    compressionTriggerTokens = trigger,
                    compressionTargetTokens = target
                )
            )
            bindCompression(saved)
            Toast.makeText(
                context,
                "Compression: ${saved.compressionTriggerTokens / 1000}k → ${saved.compressionTargetTokens / 1000}k",
                Toast.LENGTH_SHORT
            ).show()
        }

        val compressionPresetsRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        compressionPresetsRow.addView(smallBtn("32k/16k") { applyCompressionPreset(32_000L, 16_000L) }.apply { isEnabled = !locked })
        compressionPresetsRow.addView(smallBtn("64k/32k") { applyCompressionPreset(64_000L, 32_000L) }.apply { isEnabled = !locked })
        compressionPresetsRow.addView(smallBtn("96k/48k") { applyCompressionPreset(96_000L, 48_000L) }.apply { isEnabled = !locked })
        compressionPresetsRow.addView(smallBtn("120k/64k") { applyCompressionPreset(120_000L, 64_000L) }.apply { isEnabled = !locked })

        applyTokensBtn.setOnClickListener {
            val rawTrigger = triggerInput.text?.toString()?.trim()?.replace(",", "")?.toLongOrNull()
            val rawTarget = targetInput.text?.toString()?.trim()?.replace(",", "")?.toLongOrNull()
            if (rawTrigger == null || rawTarget == null) {
                Toast.makeText(context, "Enter valid numeric token values", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            val saved = LiveSessionConfig.saveSettings(
                context,
                LiveSessionSettings(
                    compressionEnabled = compressionSwitch.isChecked,
                    compressionTriggerTokens = rawTrigger,
                    compressionTargetTokens = rawTarget
                )
            )
            bindCompression(saved)
            Toast.makeText(
                context,
                "Saved: trigger ${String.format("%,d", saved.compressionTriggerTokens)}, target ${String.format("%,d", saved.compressionTargetTokens)}",
                Toast.LENGTH_SHORT
            ).show()
        }

        val compressionActionsRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        compressionActionsRow.addView(applyTokensBtn.apply {
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { marginEnd = (6 * context.resources.displayMetrics.density).toInt() }
        })
        compressionActionsRow.addView(smallBtn("Reset Defaults") {
            if (locked) return@smallBtn
            val defaults = LiveSessionConfig.resetToDefaults(context)
            bindCompression(defaults)
            Toast.makeText(context, "Reset compression defaults (64k → 32k)", Toast.LENGTH_SHORT).show()
        }.apply { isEnabled = !locked })

        tuningCol.addView(thinkingLabel)
        tuningCol.addView(thinkingSpinner)
        tuningCol.addView(compressionSwitch)
        tuningCol.addView(compressionSummary)
        tuningCol.addView(tokenRow)
        tuningCol.addView(compressionPresetsRow)
        tuningCol.addView(compressionActionsRow)
        tuningCard.addView(tuningCol)
        container.addView(tuningCard)

        // 4. Wake Word Detection (gated by BuildConfig.HAS_WAKE_WORD)
        if (BuildConfig.HAS_WAKE_WORD) {
            val wakeCard = makeCard()
            val wakeCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
            wakeCol.addView(sectionTitle("Wake Word Detection"))
            val currentWake = WakeWordConfig.getSettings(context)
            val wakeSwitch = SwitchMaterial(context).apply {
                text = "Enable Wake Word ('Hey Pax')"
                isChecked = currentWake.enabled
            }
            val runtimeSpinner = Spinner(context).apply {
                val runtimes = WakeWordRuntime.values().map { it.name }
                adapter = ArrayAdapter(context, android.R.layout.simple_spinner_dropdown_item, runtimes)
                setSelection(runtimes.indexOf(currentWake.runtime.name).coerceAtLeast(0))
            }
            val perfSpinner = Spinner(context).apply {
                val modes = PerformanceMode.values().map { it.name }
                adapter = ArrayAdapter(context, android.R.layout.simple_spinner_dropdown_item, modes)
                val initialMode = when {
                    currentWake.threshold >= 0.58f -> PerformanceMode.BATTERY_SAVER
                    currentWake.threshold <= 0.47f -> PerformanceMode.PERFORMANCE
                    else -> PerformanceMode.BALANCED
                }
                setSelection(modes.indexOf(initialMode.name).coerceAtLeast(1))
            }
            wakeCol.addView(wakeSwitch)
            wakeCol.addView(runtimeSpinner)
            wakeCol.addView(perfSpinner)
            wakeCol.addView(smallBtn("Apply Wake Word") {
                val rt = runCatching { WakeWordRuntime.valueOf(runtimeSpinner.selectedItem.toString()) }
                    .getOrDefault(WakeWordRuntime.ONNX)
                val pm = runCatching { PerformanceMode.valueOf(perfSpinner.selectedItem.toString()) }
                    .getOrDefault(PerformanceMode.BALANCED)
                WakeWordConfig.saveSettings(
                    context,
                    currentWake.copy(
                        enabled = wakeSwitch.isChecked,
                        runtime = rt,
                        threshold = pm.getThreshold(),
                        threadCount = pm.getThreadCount(),
                        executionMode = pm.getExecutionMode(),
                        optimizationLevel = pm.getOptimizationLevel()
                    )
                )
                onRefreshHeader()
                Toast.makeText(context, "Wake word settings updated", Toast.LENGTH_SHORT).show()
            })
            wakeCard.addView(wakeCol)
            container.addView(wakeCard)
        }

        // 5. Camera Settings
        val camCard = makeCard()
        val camCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        camCol.addView(sectionTitle("Camera Stream Settings"))
        val currentCam = CameraConfig.getSettings(context)
        val resSpinner = Spinner(context).apply {
            val items = CameraResolution.values().map { it.displayName }
            adapter = ArrayAdapter(context, android.R.layout.simple_spinner_dropdown_item, items)
            setSelection(CameraResolution.values().indexOf(currentCam.resolution).coerceAtLeast(0))
        }
        val fpsSpinner = Spinner(context).apply {
            val items = CameraFrameRate.values().map { it.displayName }
            adapter = ArrayAdapter(context, android.R.layout.simple_spinner_dropdown_item, items)
            setSelection(CameraFrameRate.values().indexOf(currentCam.frameRate).coerceAtLeast(0))
        }
        camCol.addView(resSpinner)
        camCol.addView(fpsSpinner)
        camCol.addView(smallBtn("Save Camera Settings") {
            val res = CameraResolution.values()[resSpinner.selectedItemPosition]
            val fps = CameraFrameRate.values()[fpsSpinner.selectedItemPosition]
            CameraConfig.saveSettings(context, currentCam.copy(resolution = res, frameRate = fps))
            Toast.makeText(context, "Camera set to ${res.displayName} · ${fps.displayName}", Toast.LENGTH_SHORT).show()
        })
        camCard.addView(camCol)
        container.addView(camCard)

        // 6. Quick Messages Manager (Add, Edit, Toggle, Delete)
        val qmCard = makeCard()
        val qmCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        val qmHeader = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        qmHeader.addView(sectionTitle("Quick Messages").apply {
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        })
        qmHeader.addView(smallBtn("+ Add") {
            showQuickMessageDialog(null, container)
        })
        qmCol.addView(qmHeader)

        val qmConfig = QuickMessageConfig(context)
        for (qm in qmConfig.getQuickMessages()) {
            val row = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, 4, 0, 4)
            }
            val sw = SwitchMaterial(context).apply {
                text = qm.label
                isChecked = qm.enabled
                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                setOnCheckedChangeListener { _, checked ->
                    qmConfig.updateQuickMessage(qm.copy(enabled = checked))
                    onRefreshQuickMessages()
                }
            }
            row.addView(sw)
            row.addView(smallBtn("Edit") { showQuickMessageDialog(qm, container) })
            row.addView(smallBtn("Del") {
                qmConfig.deleteQuickMessage(qm.id)
                onRefreshQuickMessages()
                render(container)
            })
            qmCol.addView(row)
        }
        qmCard.addView(qmCol)
        container.addView(qmCard)

        // 7. Memory, Skills, Theme & Diagnostics
        val diagCard = makeCard()
        val diagCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        diagCol.addView(sectionTitle("Memory, Skills & Diagnostics"))
        diagCol.addView(MaterialButton(context).apply {
            text = "Always-On Memory (SQLite v2)"
            isAllCaps = false
            setOnClickListener { MemoryBottomSheet.newInstance().show(fragmentManager, "MemoryBottomSheet") }
        })
        diagCol.addView(MaterialButton(context, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = "Skills Inspector & Manager"
            isAllCaps = false
            setOnClickListener { SkillsInspectorBottomSheet.newInstance().show(fragmentManager, "SkillsInspectorBottomSheet") }
        })
        diagCol.addView(MaterialButton(context, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = "Open Debug Logs"
            isAllCaps = false
            setOnClickListener { DebugLogsBottomSheet.newInstance().show(fragmentManager, "DebugLogsBottomSheet") }
        })
        diagCol.addView(MaterialButton(context, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = "Toggle Theme (${ThemeConfig.getThemeMode(context).name})"
            isAllCaps = false
            setOnClickListener {
                ThemeConfig.toggleDarkLight(context)
                render(container)
            }
        })
        diagCol.addView(SwitchMaterial(context).apply {
            text = "Use Dummy Tools (Diagnostics)"
            isChecked = DummyToolsConfig.isEnabled(context)
            setOnCheckedChangeListener { _, isChecked ->
                DummyToolsConfig.setEnabled(context, isChecked)
                onRefreshHeader()
            }
        })
        diagCol.addView(SwitchMaterial(context).apply {
            text = "Save Received Model Audio (WAV)"
            isChecked = DebugConfig.isSaveReceivedAudioEnabled(context)
            setOnCheckedChangeListener { _, isChecked ->
                DebugConfig.setSaveReceivedAudioEnabled(context, isChecked)
            }
        })
        diagCol.addView(smallBtn("View / Share Crash Logs") { onShowCrashLogs() })
        diagCard.addView(diagCol)
        container.addView(diagCard)

        // 8. Home Assistant Parity & Advanced SettingsActivity
        val haCard = makeCard()
        val haCol = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        haCol.addView(sectionTitle("Home Assistant & OAuth Parity"))
        haCol.addView(TextView(context).apply {
            text = "HA Status: ${if (HAConfig.isConfigured(context)) "Configured (${app.haUrl ?: "saved"})" else "Fleet-only mode"}"
            textSize = 12f
            setPadding(0, 2, 0, 8)
        })
        val haRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        haRow.addView(smallBtn("Force Sync") {
            scope.launch {
                app.profileService.refreshProfiles()
                Toast.makeText(context, "Profiles synced", Toast.LENGTH_SHORT).show()
            }
        })
        haRow.addView(smallBtn("Advanced Settings") {
            val intent = Intent(context, SettingsActivity::class.java)
            intent.putExtra("isChatActive", isCallActiveProvider())
            context.startActivity(intent)
        })
        haCol.addView(haRow)
        haCard.addView(haCol)
        container.addView(haCard)
    }

    private fun renderPairedMachinesCard(
        container: LinearLayout,
        app: HAGeminiApp,
        locked: Boolean
    ) {
        val machinesCard = makeCard()
        val col = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }

        col.addView(sectionTitle("Paired Machines"))
        col.addView(TextView(context).apply {
            text = "Pair multiple workstations via QR code with mutual Ed25519 auth. Your Gemini API key is stored once and reused automatically."
            textSize = 12f
            setPadding(0, 0, 0, 8)
        })

        val addRow = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, 0, 0, 8)
        }
        addRow.addView(MaterialButton(context).apply {
            text = "+ Add Machine (Scan QR)"
            isAllCaps = false
            textSize = 12f
            isEnabled = !locked
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { marginEnd = (6 * context.resources.displayMetrics.density).toInt() }
            setOnClickListener { onAddMachine(false) }
        })
        addRow.addView(smallBtn("Paste URI") {
            if (!locked) onAddMachine(true)
        }.apply { isEnabled = !locked })
        col.addView(addRow)

        val pairedBridges = FleetConfig.getPairedBridges(context)
        val activeBridgeId = FleetConfig.getActiveBridgeId(context)

        if (pairedBridges.isEmpty()) {
            col.addView(TextView(context).apply {
                text = "No QR-paired workstations yet. Run 'pax-bridge pair' on a workstation and scan its QR code."
                textSize = 12f
                setPadding(0, 2, 0, 6)
            })
        } else {
            for (bridge in pairedBridges) {
                val isActive = bridge.bridgeId == activeBridgeId
                val itemBox = LinearLayout(context).apply {
                    orientation = LinearLayout.VERTICAL
                    setPadding(0, 8, 0, 8)
                }
                itemBox.addView(TextView(context).apply {
                    val label = bridge.name.ifBlank { bridge.bridgeId }
                    text = if (isActive) "● $label (Active)" else "○ $label"
                    textSize = 14f
                    setTypeface(typeface, android.graphics.Typeface.BOLD)
                })
                itemBox.addView(TextView(context).apply {
                    text = PairingUiFormatter.formatMachineSubtitle(bridge, isActive)
                    textSize = 12f
                    setPadding(0, 2, 0, 4)
                })
                if (bridge.discoveredProfiles.isNotEmpty()) {
                    val preview = bridge.discoveredProfiles.take(5).joinToString(", ")
                    itemBox.addView(TextView(context).apply {
                        text = "Profiles: $preview"
                        textSize = 11f
                        setPadding(0, 0, 0, 4)
                    })
                }

                val testStatusText = TextView(context).apply {
                    textSize = 11f
                    visibility = android.view.View.GONE
                    setPadding(0, 0, 0, 4)
                }
                itemBox.addView(testStatusText)

                val actionRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
                if (!isActive) {
                    actionRow.addView(MaterialButton(context).apply {
                        text = "Switch"
                        isAllCaps = false
                        textSize = 11f
                        minWidth = 0
                        isEnabled = !locked
                        layoutParams = LinearLayout.LayoutParams(
                            LinearLayout.LayoutParams.WRAP_CONTENT,
                            LinearLayout.LayoutParams.WRAP_CONTENT
                        ).apply { marginEnd = (6 * context.resources.displayMetrics.density).toInt() }
                        setOnClickListener {
                            FleetConfig.setActiveBridge(context, bridge.bridgeId)
                            app.reloadFleetConfig()
                            onRefreshHeader()
                            Toast.makeText(context, "Switched active machine to ${bridge.name}", Toast.LENGTH_SHORT).show()
                            render(container)
                        }
                    })
                }
                actionRow.addView(smallBtn("Test") {
                    testStatusText.visibility = android.view.View.VISIBLE
                    testStatusText.text = "Checking /health..."
                    scope.launch {
                        val token = bridge.bearerToken.takeIf { it.isNotBlank() }
                        val client = FleetBridgeClient(
                            sharedHttpClient = app.sharedHttpClient,
                            baseUrlProvider = { bridge.url },
                            bearerTokenProvider = { token },
                            requestSignerProvider = { app.getFleetRequestSigner(bridge.url, token) }
                        )
                        client.testHealth().onSuccess { h ->
                            testStatusText.text = "Online (${h.latencyMs}ms) · jobs=${h.activeJobs} · skills=${h.skillsIndexed}"
                        }.onFailure { err ->
                            testStatusText.text = "Offline: ${err.message}"
                        }
                    }
                })
                actionRow.addView(smallBtn("Rename") {
                    if (!locked) showRenameMachineDialog(bridge, app, container)
                }.apply { isEnabled = !locked })
                actionRow.addView(smallBtn("Remove") {
                    if (!locked) showRemoveMachineDialog(bridge, app, container)
                }.apply { isEnabled = !locked })

                itemBox.addView(actionRow)
                col.addView(itemBox)
            }
        }

        if (activeBridgeId != FleetConfig.LOCAL_TERMUX_BRIDGE_ID) {
            col.addView(smallBtn("Switch to Local Termux (127.0.0.1)") {
                if (locked) return@smallBtn
                FleetConfig.setActiveBridge(context, FleetConfig.LOCAL_TERMUX_BRIDGE_ID)
                app.reloadFleetConfig()
                onRefreshHeader()
                Toast.makeText(context, "Switched to Local Termux loopback", Toast.LENGTH_SHORT).show()
                render(container)
            }.apply { isEnabled = !locked })
        }

        machinesCard.addView(col)
        container.addView(machinesCard)
    }

    private fun showRenameMachineDialog(
        bridge: FleetConfig.PairedBridge,
        app: HAGeminiApp,
        container: LinearLayout
    ) {
        val input = EditText(context).apply {
            hint = "Machine name"
            setText(bridge.name)
            setSingleLine(true)
            setPadding(40, 24, 40, 16)
        }
        AlertDialog.Builder(context)
            .setTitle("Rename Machine")
            .setView(input)
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Save") { _, _ ->
                val newName = input.text?.toString()?.trim().orEmpty()
                if (newName.isBlank()) {
                    Toast.makeText(context, "Machine name cannot be empty", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                FleetConfig.renamePairedBridge(context, bridge.bridgeId, newName)
                app.reloadFleetConfig()
                onRefreshHeader()
                Toast.makeText(context, "Renamed to $newName", Toast.LENGTH_SHORT).show()
                render(container)
            }
            .show()
    }

    private fun showRemoveMachineDialog(
        bridge: FleetConfig.PairedBridge,
        app: HAGeminiApp,
        container: LinearLayout
    ) {
        AlertDialog.Builder(context)
            .setTitle("Remove ${bridge.name}?")
            .setMessage("Remove this workstation from your paired machines list on this device? You can pair it again anytime with 'pax-bridge pair'.")
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Remove") { _, _ ->
                FleetConfig.removePairedBridge(context, bridge.bridgeId)
                app.reloadFleetConfig()
                onRefreshHeader()
                Toast.makeText(context, "Removed ${bridge.name}", Toast.LENGTH_SHORT).show()
                render(container)
            }
            .show()
    }

    private fun showEditGeminiKeyDialog(container: LinearLayout) {
        val input = EditText(context).apply {
            hint = "Gemini API Key (ai.google.dev)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            setSingleLine(true)
            setText(GeminiConfig.getLocalApiKey(context).orEmpty())
            setPadding(40, 24, 40, 16)
        }
        AlertDialog.Builder(context)
            .setTitle("Edit / Rotate Gemini API Key")
            .setMessage("Stored encrypted in Android KeyStore and reused across all paired machines.")
            .setView(input)
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Save") { _, _ ->
                val newKey = input.text?.toString()?.trim().orEmpty()
                if (newKey.length < 20) {
                    Toast.makeText(context, "Enter a valid Gemini API key", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                GeminiConfig.saveApiKey(context, newKey)
                Toast.makeText(context, "Gemini API key updated", Toast.LENGTH_SHORT).show()
                render(container)
            }
            .show()
    }

    private fun showQuickMessageDialog(existing: QuickMessage?, container: LinearLayout) {
        val layout = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(40, 20, 40, 12)
        }
        val labelInput = EditText(context).apply {
            hint = "Chip label"
            setText(existing?.label.orEmpty())
            setSingleLine(true)
        }
        val msgInput = EditText(context).apply {
            hint = "Message text to send to Pax"
            setText(existing?.message.orEmpty())
            minLines = 2
        }
        layout.addView(labelInput)
        layout.addView(msgInput)

        AlertDialog.Builder(context)
            .setTitle(if (existing == null) "Add Quick Message" else "Edit Quick Message")
            .setView(layout)
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Save") { _, _ ->
                val label = labelInput.text?.toString()?.trim().orEmpty()
                val msg = msgInput.text?.toString()?.trim().orEmpty()
                if (label.isBlank() || msg.isBlank()) {
                    Toast.makeText(context, "Label and message are required", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                val qmConfig = QuickMessageConfig(context)
                if (existing == null) {
                    qmConfig.addQuickMessage(
                        QuickMessage(id = "qm_${UUID.randomUUID().toString().take(8)}", label = label, message = msg, enabled = true)
                    )
                } else {
                    qmConfig.updateQuickMessage(existing.copy(label = label, message = msg))
                }
                onRefreshQuickMessages()
                render(container)
            }
            .show()
    }

    private fun makeCard(): MaterialCardView = MaterialCardView(context).apply {
        radius = 12f * context.resources.displayMetrics.density
        cardElevation = 0f
        setContentPadding(24, 18, 24, 18)
        layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT
        ).apply { bottomMargin = (10 * context.resources.displayMetrics.density).toInt() }
    }

    private fun sectionTitle(title: String): TextView = TextView(context).apply {
        text = title
        textSize = 15f
        setPadding(0, 0, 0, 6)
    }

    private fun smallBtn(label: String, onClick: () -> Unit): MaterialButton =
        MaterialButton(context, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = label
            isAllCaps = false
            textSize = 11f
            minWidth = 0
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { marginEnd = (6 * context.resources.displayMetrics.density).toInt() }
            setOnClickListener { onClick() }
        }
}
