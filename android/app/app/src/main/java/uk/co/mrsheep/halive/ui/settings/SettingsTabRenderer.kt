package uk.co.mrsheep.halive.ui.settings

import android.app.Activity
import android.content.Context
import android.content.ContextWrapper
import android.content.Intent
import android.text.InputType
import android.view.Gravity
import android.view.View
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
import com.meta.wearable.dat.core.Wearables
import com.meta.wearable.dat.core.types.Permission
import com.meta.wearable.dat.core.types.PermissionStatus
import com.meta.wearable.dat.core.types.RegistrationState
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonPrimitive
import uk.co.mrsheep.halive.BuildConfig
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.CameraConfig
import uk.co.mrsheep.halive.core.CameraFrameRate
import uk.co.mrsheep.halive.core.CameraResolution
import uk.co.mrsheep.halive.core.ConversationLane
import uk.co.mrsheep.halive.core.DebugConfig
import uk.co.mrsheep.halive.core.DeviceIdentityStore
import uk.co.mrsheep.halive.core.DummyToolsConfig
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.HAConfig
import uk.co.mrsheep.halive.core.Lane2Settings
import uk.co.mrsheep.halive.core.LaneConfig
import uk.co.mrsheep.halive.core.LiveSessionConfig
import uk.co.mrsheep.halive.core.LiveSessionSettings
import uk.co.mrsheep.halive.core.PerformanceMode
import uk.co.mrsheep.halive.core.QuickMessage
import uk.co.mrsheep.halive.core.QuickMessageConfig
import uk.co.mrsheep.halive.core.SecretRedactor
import uk.co.mrsheep.halive.core.ThemeConfig
import uk.co.mrsheep.halive.core.WakeWordConfig
import uk.co.mrsheep.halive.core.WakeWordRuntime
import uk.co.mrsheep.halive.services.bridge.BridgeConfigFieldSchema
import uk.co.mrsheep.halive.services.bridge.BridgeConfigSnapshot
import uk.co.mrsheep.halive.services.bridge.BridgeHealthResult
import uk.co.mrsheep.halive.services.bridge.BridgeUpdateStatus
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import uk.co.mrsheep.halive.services.glasses.MetaWearablesSdkCameraBridge
import uk.co.mrsheep.halive.services.pipecat.PipecatSignalingClient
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
 * - Fleet MCP Bridge manual URL entry (workstation/Tailscale/loopback), masked Bearer token, Test & Save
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
    private val onAddMachine: (focusPaste: Boolean) -> Unit,
    private val onRequestGlassesCameraPermission: (() -> Unit)? = null
) {

    private var metaGlassesObserverJob: Job? = null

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

        // 1b. Paired Machines Management (Simultaneous Multi-Bridge Registry)
        renderPairedMachinesCard(container, app, locked)

        // 1c. Bridge Runtime Config (Live read/edit/reset for voice & UI parity)
        renderBridgeRuntimeConfigCard(container, app)

        // 1d. Conversational Lane Selector (Lane 1: Gemini Direct vs Lane 2: Pipecat Multi-Model)
        renderConversationalLaneCard(container, app, locked)

        // 2. Gemini Live API status + Edit/Rotate Key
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

        // 5b. Meta Glasses (Ray-Ban Meta) Registration & Devices
        renderMetaGlassesCard(container)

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
            text = "All enabled machines connect simultaneously during voice sessions and in Fleet views — no switching required."
            textSize = 12f
            setPadding(0, 0, 0, 8)
        })

        val addRow = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, 0, 0, 4)
        }
        addRow.addView(MaterialButton(context).apply {
            text = "+ Add Machine (QR)"
            isAllCaps = false
            textSize = 12f
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { marginEnd = (6 * context.resources.displayMetrics.density).toInt() }
            setOnClickListener { onAddMachine(false) }
        })
        addRow.addView(smallBtn("Paste URI") {
            onAddMachine(true)
        })
        addRow.addView(smallBtn("+ Manual URL") {
            showAddManualBridgeDialog(app, container)
        })
        col.addView(addRow)

        val pairedBridges = FleetConfig.getPairedBridges(context)
        val connectedNames = app.uiCommandBus.state.value.connectedBridgeNames.toSet()

        if (pairedBridges.isEmpty()) {
            col.addView(TextView(context).apply {
                text = "No paired workstations yet. Run 'pax-bridge pair' on a workstation and scan its QR code, or tap + Manual URL."
                textSize = 12f
                setPadding(0, 4, 0, 6)
            })
        } else {
            for (bridge in pairedBridges) {
                val label = bridge.name.ifBlank { bridge.bridgeId }
                val isConnectedLive = label in connectedNames || bridge.bridgeId in connectedNames
                val itemBox = LinearLayout(context).apply {
                    orientation = LinearLayout.VERTICAL
                    setPadding(0, 8, 0, 8)
                }

                val headerRow = LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                }
                headerRow.addView(TextView(context).apply {
                    val dot = when {
                        !bridge.enabled -> "○"
                        isConnectedLive -> "●"
                        else -> "◐"
                    }
                    text = "$dot $label"
                    textSize = 14f
                    setTypeface(typeface, android.graphics.Typeface.BOLD)
                    layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                })
                headerRow.addView(SwitchMaterial(context).apply {
                    text = if (bridge.enabled) "Enabled" else "Off"
                    textSize = 11f
                    isChecked = bridge.enabled
                    setOnCheckedChangeListener { _, isChecked ->
                        FleetConfig.setBridgeEnabled(context, bridge.bridgeId, isChecked)
                        app.reloadFleetConfig()
                        onRefreshHeader()
                        text = if (isChecked) "Enabled" else "Off"
                        Toast.makeText(
                            context,
                            if (isChecked) "$label enabled" else "$label disabled",
                            Toast.LENGTH_SHORT
                        ).show()
                        render(container)
                    }
                })
                itemBox.addView(headerRow)

                itemBox.addView(TextView(context).apply {
                    text = PairingUiFormatter.formatMachineSubtitle(bridge)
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
                    setPadding(0, 0, 0, 2)
                }
                itemBox.addView(testStatusText)

                val versionStatusText = TextView(context).apply {
                    textSize = 11f
                    visibility = android.view.View.GONE
                    setPadding(0, 0, 0, 2)
                }
                itemBox.addView(versionStatusText)

                val updateBadgeText = TextView(context).apply {
                    textSize = 11f
                    visibility = android.view.View.GONE
                    setPadding(0, 0, 0, 4)
                }
                itemBox.addView(updateBadgeText)

                var latestHealth: BridgeHealthResult? = null
                var latestUpdateStatus: BridgeUpdateStatus? = null

                val updateBtn = MaterialButton(context).apply {
                    text = "Update"
                    isAllCaps = false
                    textSize = 11f
                    minWidth = 0
                    visibility = android.view.View.GONE
                    layoutParams = LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.WRAP_CONTENT,
                        LinearLayout.LayoutParams.WRAP_CONTENT
                    ).apply { marginEnd = (6 * context.resources.displayMetrics.density).toInt() }
                }

                fun formatVersionLine(h: BridgeHealthResult): String? {
                    val ver = h.serverVersion?.takeIf { it.isNotBlank() } ?: return null
                    val sha = h.gitSha?.take(7)?.takeIf { it.isNotBlank() }
                    val dirty = if (h.gitDirty) " (dirty)" else ""
                    val chan = h.updateChannel?.takeIf { it.isNotBlank() }?.let { " · $it" } ?: ""
                    val extSuffix = if (h.browserExtensions.isNotEmpty()) {
                        val extVers = h.browserExtensions.joinToString(",") { "v${it.extensionVersion}" }
                        " · Chrome $extVers"
                    } else {
                        ""
                    }
                    return buildString {
                        append("v").append(ver)
                        if (sha != null) append(" · ").append(sha)
                        append(dirty).append(chan).append(extSuffix)
                    }
                }

                fun applyUpdateStatusUi(st: BridgeUpdateStatus) {
                    latestUpdateStatus = st
                    val verSha = buildString {
                        if (st.currentVersion.isNotBlank()) append("v").append(st.currentVersion)
                        st.currentSha?.take(7)?.takeIf { it.isNotBlank() }?.let {
                            if (isNotEmpty()) append(" · ")
                            append(it)
                        }
                        if (st.gitDirty) append(" (dirty)")
                        append(" · ").append(st.updateChannel)
                    }
                    if (verSha.isNotBlank()) {
                        versionStatusText.visibility = android.view.View.VISIBLE
                        versionStatusText.text = verSha
                    }
                    when {
                        st.updateAvailable -> {
                            updateBadgeText.visibility = android.view.View.VISIBLE
                            val behindLabel = if (st.commitsBehind > 0) {
                                " · ${st.commitsBehind} commit${if (st.commitsBehind == 1) "" else "s"} behind"
                            } else {
                                ""
                            }
                            val targetLabel = st.latestVersion.takeIf { it.isNotBlank() }?.let { " → v$it" } ?: ""
                            updateBadgeText.text = "Update available$behindLabel$targetLabel"
                            updateBtn.visibility = android.view.View.VISIBLE
                            updateBtn.text = "Update"
                        }
                        st.extensionsStale -> {
                            updateBadgeText.visibility = android.view.View.VISIBLE
                            updateBadgeText.text = "Chrome extension stale (repo v${st.repoExtensionVersion ?: "?"}) — reload available"
                            updateBtn.visibility = android.view.View.VISIBLE
                            updateBtn.text = "Reload Ext"
                        }
                        else -> {
                            updateBadgeText.visibility = android.view.View.VISIBLE
                            updateBadgeText.text = st.summary.ifBlank { "Up to date" }
                            updateBtn.visibility = android.view.View.GONE
                        }
                    }
                }

                fun runUpdateCheck(refresh: Boolean) {
                    updateBadgeText.visibility = android.view.View.VISIBLE
                    updateBadgeText.text = if (refresh) "Checking for updates..." else "Checking update status..."
                    scope.launch {
                        val client = app.createBridgeClient(bridge)
                        client.getBridgeUpdateStatus(refresh = refresh).onSuccess { st ->
                            applyUpdateStatusUi(st)
                        }.onFailure { err ->
                            if (refresh) {
                                updateBadgeText.visibility = android.view.View.VISIBLE
                                updateBadgeText.text = "Update check failed: ${err.message}"
                            } else {
                                updateBadgeText.visibility = android.view.View.GONE
                            }
                        }
                    }
                }

                fun bindHealth(h: BridgeHealthResult, liveSuffix: String = "") {
                    latestHealth = h
                    testStatusText.visibility = android.view.View.VISIBLE
                    testStatusText.text = "Online (${h.latencyMs}ms)$liveSuffix · jobs=${h.activeJobs} · skills=${h.skillsIndexed}"
                    formatVersionLine(h)?.let { line ->
                        versionStatusText.visibility = android.view.View.VISIBLE
                        versionStatusText.text = line
                    }
                }

                updateBtn.setOnClickListener {
                    val status = latestUpdateStatus
                    if (status == null) {
                        runUpdateCheck(refresh = true)
                        return@setOnClickListener
                    }
                    showBridgeUpdateConfirmDialog(
                        bridge = bridge,
                        app = app,
                        status = status,
                        previousSha = latestHealth?.gitSha ?: status.currentSha,
                        onProgress = { msg ->
                            updateBadgeText.visibility = android.view.View.VISIBLE
                            updateBadgeText.text = msg
                        },
                        onCompleted = { newHealth ->
                            if (newHealth != null) {
                                bindHealth(newHealth)
                                runUpdateCheck(refresh = true)
                            } else {
                                render(container)
                            }
                        }
                    )
                }

                // Auto-probe live health & cached update status for enabled machines
                if (bridge.enabled) {
                    testStatusText.visibility = android.view.View.VISIBLE
                    testStatusText.text = if (isConnectedLive) "Connected (live MCP) · probing /health..." else "Checking /health..."
                    scope.launch {
                        val client = app.createBridgeClient(bridge)
                        client.testHealth().onSuccess { h ->
                            val liveSuffix = if (isConnectedLive) " · MCP live" else ""
                            bindHealth(h, liveSuffix)
                            if (h.ok) {
                                runUpdateCheck(refresh = false)
                            }
                        }.onFailure { err ->
                            testStatusText.text = "Offline: ${err.message}"
                        }
                    }
                }

                val actionRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
                actionRow.addView(smallBtn("Test") {
                    testStatusText.visibility = android.view.View.VISIBLE
                    testStatusText.text = "Checking /health..."
                    scope.launch {
                        val client = app.createBridgeClient(bridge)
                        client.testHealth().onSuccess { h ->
                            bindHealth(h)
                        }.onFailure { err ->
                            testStatusText.text = "Offline: ${err.message}"
                        }
                    }
                })
                actionRow.addView(smallBtn("Rename") {
                    showRenameMachineDialog(bridge, app, container)
                })
                actionRow.addView(smallBtn("Remove") {
                    if (!locked) showRemoveMachineDialog(bridge, app, container)
                }.apply { isEnabled = !locked })

                itemBox.addView(actionRow)

                val updateRow = LinearLayout(context).apply {
                    orientation = LinearLayout.HORIZONTAL
                    setPadding(0, 2, 0, 0)
                }
                updateRow.addView(smallBtn("Check Updates") {
                    runUpdateCheck(refresh = true)
                })
                updateRow.addView(updateBtn)
                itemBox.addView(updateRow)

                col.addView(itemBox)
            }
        }

        machinesCard.addView(col)
        container.addView(machinesCard)
    }

    private fun showBridgeUpdateConfirmDialog(
        bridge: FleetConfig.PairedBridge,
        app: HAGeminiApp,
        status: BridgeUpdateStatus,
        previousSha: String?,
        onProgress: (String) -> Unit,
        onCompleted: (BridgeHealthResult?) -> Unit
    ) {
        val label = bridge.name.ifBlank { bridge.bridgeId }
        val hardBlockers = status.blockingReasons.filter {
            it in setOf("not_a_git_repo", "git_dirty", "non_main_branch")
        }
        val activeWarning = status.activeJobs > 0 || status.activeRooms > 0

        val layout = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(40, 20, 40, 12)
        }

        val currentLabel = buildString {
            append("v").append(status.currentVersion.ifBlank { "?" })
            status.currentSha?.take(7)?.let { append(" (").append(it).append(")") }
        }
        val targetLabel = buildString {
            append("v").append(status.latestVersion.ifBlank { status.currentVersion.ifBlank { "?" } })
            status.latestSha?.take(7)?.let { append(" (").append(it).append(")") }
            status.targetRef?.let { append(" · ").append(it) }
        }

        val details = buildString {
            append("Current: ").append(currentLabel).append("\n")
            append("Target: ").append(targetLabel).append("\n")
            append("Channel: ").append(status.updateChannel)
            if (status.commitsBehind > 0) {
                append(" (").append(status.commitsBehind).append(" behind)")
            }
            if (status.recentCommits.isNotEmpty()) {
                append("\n\nRecent changes:\n")
                status.recentCommits.take(4).forEach { append("• ").append(it).append("\n") }
            }
            if (hardBlockers.isNotEmpty()) {
                append("\nBlocked: ").append(hardBlockers.joinToString(", "))
                append("\nResolve local repo state on ").append(label).append(" before updating.")
            } else if (activeWarning) {
                append("\nWarning: ")
                append("${status.activeJobs} active job(s), ${status.activeRooms} active room(s).")
                append(" Restarting interrupts in-flight tasks.")
            }
        }

        layout.addView(TextView(context).apply {
            text = details.trim()
            textSize = 12f
            setPadding(0, 0, 0, 10)
        })

        val reloadExtSwitch = SwitchMaterial(context).apply {
            val extCount = status.browserExtensions.size
            text = if (extCount > 0) {
                "Reload connected Chrome extension ($extCount connected)"
            } else {
                "Reload connected Chrome extension"
            }
            isChecked = true
        }
        layout.addView(reloadExtSwitch)

        val forceSwitch = SwitchMaterial(context).apply {
            text = "Force update despite active jobs/rooms"
            isChecked = false
            visibility = if (activeWarning && hardBlockers.isEmpty()) View.VISIBLE else View.GONE
        }
        layout.addView(forceSwitch)

        val dialogBuilder = AlertDialog.Builder(context)
            .setTitle("Update $label?")
            .setView(layout)
            .setNegativeButton("Cancel", null)

        if (hardBlockers.isEmpty()) {
            dialogBuilder.setPositiveButton("Update & Restart") { _, _ ->
                if (activeWarning && !forceSwitch.isChecked) {
                    Toast.makeText(
                        context,
                        "Enable 'Force update' or wait for active jobs/rooms to finish.",
                        Toast.LENGTH_LONG
                    ).show()
                    return@setPositiveButton
                }
                onProgress("Applying update on $label...")
                scope.launch {
                    val client = app.createBridgeClient(bridge)
                    client.applyBridgeUpdate(
                        force = forceSwitch.isChecked,
                        reloadExtensions = reloadExtSwitch.isChecked,
                        confirmed = true
                    ).onSuccess { res ->
                        when {
                            res.restarting -> {
                                onProgress("Restarting $label (polling /health)...")
                                val updatedHealth = pollBridgeUntilOnline(
                                    client = client,
                                    previousSha = previousSha ?: res.fromSha,
                                    expectedSha = res.toSha
                                )
                                if (updatedHealth != null) {
                                    val newVer = updatedHealth.serverVersion ?: res.toVersion ?: "?"
                                    val newSha = updatedHealth.gitSha?.take(7) ?: res.toSha ?: ""
                                    onProgress("Updated to v$newVer${if (newSha.isNotBlank()) " · $newSha" else ""}")
                                    Toast.makeText(context, "$label updated to v$newVer", Toast.LENGTH_LONG).show()
                                    onCompleted(updatedHealth)
                                } else {
                                    onProgress("Restart triggered; waiting for $label to return online.")
                                    Toast.makeText(
                                        context,
                                        "$label is restarting — tap Test in a moment.",
                                        Toast.LENGTH_LONG
                                    ).show()
                                }
                            }
                            res.rolledBack -> {
                                val errMsg = res.error ?: "Smoke test failed; rolled back automatically."
                                onProgress("Rolled back: $errMsg")
                                Toast.makeText(context, "$label update rolled back: $errMsg", Toast.LENGTH_LONG).show()
                            }
                            res.status == "up_to_date" -> {
                                val reloadedNote = if (res.extensionsReloadedCount > 0) {
                                    " (reloaded ${res.extensionsReloadedCount} Chrome ext)"
                                } else {
                                    ""
                                }
                                onProgress("Up to date$reloadedNote")
                                Toast.makeText(context, "$label is already up to date$reloadedNote", Toast.LENGTH_SHORT).show()
                                onCompleted(null)
                            }
                            else -> {
                                val errMsg = res.error ?: res.message ?: "Update status: ${res.status}"
                                onProgress(errMsg)
                                Toast.makeText(context, "$label: $errMsg", Toast.LENGTH_LONG).show()
                            }
                        }
                    }.onFailure { err ->
                        onProgress("Update failed: ${err.message}")
                        Toast.makeText(context, "Update failed: ${err.message}", Toast.LENGTH_LONG).show()
                    }
                }
            }
        }

        dialogBuilder.show()
    }

    private suspend fun pollBridgeUntilOnline(
        client: FleetBridgeClient,
        previousSha: String?,
        expectedSha: String?,
        maxAttempts: Int = 25,
        intervalMs: Long = 1200L
    ): BridgeHealthResult? {
        delay(1200L)
        var lastOnline: BridgeHealthResult? = null
        repeat(maxAttempts) {
            val health = client.testHealth().getOrNull()
            if (health != null && health.ok) {
                lastOnline = health
                val sha = health.gitSha?.take(7)
                if (expectedSha != null && sha != null && sha.equals(expectedSha.take(7), ignoreCase = true)) {
                    return health
                }
                if (previousSha != null && sha != null && !sha.equals(previousSha.take(7), ignoreCase = true)) {
                    return health
                }
                if (it >= 3) {
                    return health
                }
            }
            delay(intervalMs)
        }
        return lastOnline
    }

    private fun renderBridgeRuntimeConfigCard(
        container: LinearLayout,
        app: HAGeminiApp
    ) {
        val card = makeCard()
        val col = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        col.addView(sectionTitle("Bridge Runtime Config"))

        val enabledBridges = FleetConfig.getEnabledBridges(context)
        if (enabledBridges.isEmpty()) {
            col.addView(TextView(context).apply {
                text = "Enable or pair a Fleet bridge to inspect and edit live runtime settings."
                textSize = 12f
                setPadding(0, 0, 0, 4)
            })
            card.addView(col)
            container.addView(card)
            return
        }

        var selectedBridge = enabledBridges.first()
        var currentSnapshot: BridgeConfigSnapshot? = null

        val statusText = TextView(context).apply {
            text = "Loading runtime config from ${selectedBridge.name}..."
            textSize = 12f
            setPadding(0, 2, 0, 6)
        }
        val summaryText = TextView(context).apply {
            textSize = 12f
            visibility = android.view.View.GONE
            setPadding(0, 0, 0, 8)
        }
        val editBtn = smallBtn("Edit Setting") {
            val snap = currentSnapshot ?: return@smallBtn
            showEditBridgeConfigDialog(selectedBridge, app, snap) {
                render(container)
            }
        }.apply { isEnabled = false }
        val resetBtn = smallBtn("Reset Overrides") {
            val snap = currentSnapshot ?: return@smallBtn
            showResetBridgeConfigDialog(selectedBridge, app, snap) {
                render(container)
            }
        }.apply { isEnabled = false }

        fun loadConfigFor(bridge: FleetConfig.PairedBridge) {
            selectedBridge = bridge
            currentSnapshot = null
            editBtn.isEnabled = false
            resetBtn.isEnabled = false
            statusText.text = "Loading runtime config from ${bridge.name}..."
            summaryText.visibility = android.view.View.GONE
            scope.launch {
                val client = app.createBridgeClient(bridge)
                client.getBridgeConfig().onSuccess { snap ->
                    currentSnapshot = snap
                    val overrideCount = snap.overrides.size
                    statusText.text = if (overrideCount > 0) {
                        "${bridge.name}: $overrideCount active override${if (overrideCount == 1) "" else "s"} (hot-applied)"
                    } else {
                        "${bridge.name}: using startup .env defaults"
                    }
                    summaryText.text = formatBridgeConfigSummary(snap)
                    summaryText.visibility = android.view.View.VISIBLE
                    editBtn.isEnabled = snap.schema.isNotEmpty()
                    resetBtn.isEnabled = overrideCount > 0
                }.onFailure { err ->
                    statusText.text = "${bridge.name}: unavailable (${err.message ?: "error"})"
                    summaryText.visibility = android.view.View.GONE
                }
            }
        }

        if (enabledBridges.size > 1) {
            val bridgeSpinner = Spinner(context).apply {
                val labels = enabledBridges.map { it.name.ifBlank { it.bridgeId } }
                adapter = ArrayAdapter(context, android.R.layout.simple_spinner_dropdown_item, labels)
            }
            var initialSelect = true
            bridgeSpinner.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
                override fun onItemSelected(
                    parent: android.widget.AdapterView<*>?,
                    view: android.view.View?,
                    position: Int,
                    id: Long
                ) {
                    if (initialSelect) {
                        initialSelect = false
                        return
                    }
                    enabledBridges.getOrNull(position)?.let { loadConfigFor(it) }
                }

                override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
            }
            col.addView(bridgeSpinner)
        }

        col.addView(statusText)
        col.addView(summaryText)

        val actionRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        actionRow.addView(smallBtn("Refresh") { loadConfigFor(selectedBridge) })
        actionRow.addView(editBtn)
        actionRow.addView(resetBtn)
        col.addView(actionRow)

        card.addView(col)
        container.addView(card)

        loadConfigFor(selectedBridge)
    }

    private fun formatBridgeConfigSummary(snap: BridgeConfigSnapshot): String {
        val priorityKeys = listOf(
            "agy_timeout_sec",
            "hermes_run_budget_sec",
            "agy_effort",
            "update_channel",
            "enable_agy",
            "enable_doer",
            "memory_chars",
            "room_idle_ttl_sec"
        )
        val displayKeys = linkedSetOf<String>()
        for (k in priorityKeys) {
            if (snap.effective.containsKey(k)) displayKeys.add(k)
        }
        for (k in snap.overrides.keys.sorted()) {
            displayKeys.add(k)
        }
        if (displayKeys.isEmpty()) {
            displayKeys.addAll(snap.effective.keys.sorted().take(8))
        }
        return displayKeys.joinToString("\n") { key ->
            val current = snap.effective[key]?.let(::formatJsonPrimitive) ?: "unset"
            val isOverridden = snap.overrides.containsKey(key)
            if (isOverridden) {
                val def = snap.defaults[key]?.let(::formatJsonPrimitive) ?: "default"
                "• $key = $current (overridden, default $def)"
            } else {
                "• $key = $current"
            }
        }
    }

    private fun formatJsonPrimitive(elem: JsonElement): String {
        return runCatching { elem.jsonPrimitive.contentOrNull }.getOrNull() ?: elem.toString()
    }

    private fun showEditBridgeConfigDialog(
        bridge: FleetConfig.PairedBridge,
        app: HAGeminiApp,
        snapshot: BridgeConfigSnapshot,
        onApplied: () -> Unit
    ) {
        val keys = snapshot.schema.keys.sortedWith(
            compareBy<String>({ snapshot.schema[it]?.tier ?: 1 }, { it })
        )
        if (keys.isEmpty()) return

        val layout = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(40, 20, 40, 12)
        }
        val keyLabels = keys.map { k ->
            val tier = snapshot.schema[k]?.tier ?: 1
            val ov = if (snapshot.overrides.containsKey(k)) " *" else ""
            if (tier == 2) "$k [Tier 2]$ov" else "$k$ov"
        }
        val keySpinner = Spinner(context).apply {
            adapter = ArrayAdapter(context, android.R.layout.simple_spinner_dropdown_item, keyLabels)
        }
        val metaText = TextView(context).apply {
            textSize = 12f
            setPadding(0, 8, 0, 8)
        }
        val valueInput = EditText(context).apply {
            setSingleLine(true)
            hint = "New value"
        }

        fun bindSelectedKey(idx: Int) {
            val key = keys.getOrNull(idx) ?: return
            val spec: BridgeConfigFieldSchema? = snapshot.schema[key]
            val currentVal = snapshot.effective[key]?.let(::formatJsonPrimitive).orEmpty()
            val defVal = snapshot.defaults[key]?.let(::formatJsonPrimitive).orEmpty()
            val bounds = buildList {
                if (spec?.choices?.isNotEmpty() == true) add("choices: ${spec.choices.joinToString(", ")}")
                if (spec?.min != null || spec?.max != null) add("range: ${spec.min ?: ""}..${spec.max ?: ""}")
                if (spec?.type == "bool") add("true or false")
            }.joinToString(" · ")
            metaText.text = buildString {
                if (!spec?.description.isNullOrBlank()) append(spec!!.description).append("\n")
                append("Current: $currentVal · Default: $defVal")
                if (bounds.isNotBlank()) append("\n$bounds")
                if (spec?.tier == 2) append("\nTier-2 privileged setting (confirmation required)")
            }
            valueInput.setText(currentVal)
            valueInput.inputType = when (spec?.type) {
                "int" -> InputType.TYPE_CLASS_NUMBER
                "float" -> InputType.TYPE_CLASS_NUMBER or InputType.TYPE_NUMBER_FLAG_DECIMAL
                else -> InputType.TYPE_CLASS_TEXT
            }
        }

        keySpinner.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onItemSelected(
                parent: android.widget.AdapterView<*>?,
                view: android.view.View?,
                position: Int,
                id: Long
            ) {
                bindSelectedKey(position)
            }

            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
        }
        bindSelectedKey(0)

        layout.addView(keySpinner)
        layout.addView(metaText)
        layout.addView(valueInput)

        AlertDialog.Builder(context)
            .setTitle("Edit ${bridge.name} Config")
            .setView(layout)
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Apply") { _, _ ->
                val key = keys.getOrNull(keySpinner.selectedItemPosition) ?: return@setPositiveButton
                val spec = snapshot.schema[key]
                val raw = valueInput.text?.toString()?.trim().orEmpty()
                val parsed = parseConfigValueForSchema(raw, spec)
                if (parsed == null) {
                    Toast.makeText(context, "Invalid value for $key (${spec?.type ?: "string"})", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                val submitUpdate: (Boolean) -> Unit = { confirmed ->
                    scope.launch {
                        val client = app.createBridgeClient(bridge)
                        client.updateBridgeConfig(mapOf(key to parsed), confirmed = confirmed)
                            .onSuccess { res ->
                                if (res.confirmationRequired && !confirmed) {
                                    AlertDialog.Builder(context)
                                        .setTitle("Confirm Tier-2 Change")
                                        .setMessage(res.message ?: "Updating '$key' requires explicit confirmation.")
                                        .setNegativeButton("Cancel", null)
                                        .setPositiveButton("Confirm") { _, _ ->
                                            scope.launch {
                                                client.updateBridgeConfig(mapOf(key to parsed), confirmed = true)
                                                    .onSuccess {
                                                        Toast.makeText(context, "Updated $key", Toast.LENGTH_SHORT).show()
                                                        onApplied()
                                                    }
                                                    .onFailure { err ->
                                                        Toast.makeText(context, "Update failed: ${err.message}", Toast.LENGTH_LONG).show()
                                                    }
                                            }
                                        }
                                        .show()
                                } else {
                                    Toast.makeText(context, "Updated $key (hot-applied)", Toast.LENGTH_SHORT).show()
                                    onApplied()
                                }
                            }
                            .onFailure { err ->
                                Toast.makeText(context, "Update failed: ${err.message}", Toast.LENGTH_LONG).show()
                            }
                    }
                }
                submitUpdate(false)
            }
            .show()
    }

    private fun parseConfigValueForSchema(raw: String, spec: BridgeConfigFieldSchema?): JsonElement? {
        return when (spec?.type) {
            "int" -> raw.toIntOrNull()?.let { JsonPrimitive(it) }
            "float" -> raw.toDoubleOrNull()?.let { JsonPrimitive(it) }
            "bool" -> when (raw.lowercase()) {
                "true", "1", "yes", "on" -> JsonPrimitive(true)
                "false", "0", "no", "off" -> JsonPrimitive(false)
                else -> null
            }
            else -> JsonPrimitive(raw)
        }
    }

    private fun showResetBridgeConfigDialog(
        bridge: FleetConfig.PairedBridge,
        app: HAGeminiApp,
        snapshot: BridgeConfigSnapshot,
        onReset: () -> Unit
    ) {
        val keysList = snapshot.overrides.keys.sorted().joinToString(", ")
        AlertDialog.Builder(context)
            .setTitle("Reset ${bridge.name} Overrides?")
            .setMessage("Revert ${snapshot.overrides.size} overridden setting(s) ($keysList) back to startup .env defaults?")
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Reset All") { _, _ ->
                scope.launch {
                    val client = app.createBridgeClient(bridge)
                    client.resetBridgeConfig()
                        .onSuccess {
                            Toast.makeText(context, "Reset bridge runtime overrides", Toast.LENGTH_SHORT).show()
                            onReset()
                        }
                        .onFailure { err ->
                            Toast.makeText(context, "Reset failed: ${err.message}", Toast.LENGTH_LONG).show()
                        }
                }
            }
            .show()
    }

    private fun showAddManualBridgeDialog(
        app: HAGeminiApp,
        container: LinearLayout
    ) {
        val layout = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(40, 24, 40, 12)
        }
        val nameInput = EditText(context).apply {
            hint = "Machine name (optional, e.g. Workstation)"
            setSingleLine(true)
        }
        val urlInput = EditText(context).apply {
            hint = "Bridge URL (e.g. https://workstation.example.ts.net:8765 or http://127.0.0.1:8765)"
            setSingleLine(true)
        }
        val tokenInput = EditText(context).apply {
            hint = "Bearer token (optional for Ed25519/loopback)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            setSingleLine(true)
        }
        layout.addView(nameInput)
        layout.addView(urlInput)
        layout.addView(tokenInput)

        AlertDialog.Builder(context)
            .setTitle("Add Machine (Manual URL)")
            .setView(layout)
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Add") { _, _ ->
                val url = urlInput.text?.toString()?.trim().orEmpty()
                val name = nameInput.text?.toString()?.trim().orEmpty()
                val token = tokenInput.text?.toString()?.trim().orEmpty()
                if (!FleetConfig.isValidUrl(url)) {
                    Toast.makeText(context, "Enter a valid http:// or https:// bridge URL", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                val added = FleetConfig.addManualBridge(context, name, url, token.ifBlank { null })
                app.reloadFleetConfig()
                onRefreshHeader()
                Toast.makeText(context, "Added ${added.name}", Toast.LENGTH_SHORT).show()
                render(container)
            }
            .show()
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

    private fun renderMetaGlassesCard(container: LinearLayout) {
        metaGlassesObserverJob?.cancel()
        metaGlassesObserverJob = null

        val glassesCard = makeCard()
        val col = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        col.addView(sectionTitle("Meta Glasses (Ray-Ban Meta)"))

        val statusText = TextView(context).apply {
            text = "Status: Checking Meta Wearables SDK..."
            textSize = 12f
            setPadding(0, 0, 0, 6)
        }
        col.addView(statusText)

        col.addView(TextView(context).apply {
            text = "Discovered Devices:"
            textSize = 12f
            setTypeface(typeface, android.graphics.Typeface.BOLD)
        })

        val devicesText = TextView(context).apply {
            text = "Checking for paired Meta glasses..."
            textSize = 12f
            setPadding(0, 2, 0, 6)
        }
        col.addView(devicesText)

        val app = context.applicationContext as HAGeminiApp
        val enabledBridgeNames = FleetConfig.getEnabledBridges(context)
            .map { it.name.ifBlank { it.bridgeId } }
        val pendingCaptures = runCatching { app.glassesCaptureStore.listPendingRecords().size }.getOrDefault(0)
        val deliveryStatusText = TextView(context).apply {
            text = MetaGlassesUiFormatter.formatBridgeDeliveryStatus(enabledBridgeNames, pendingCaptures)
            textSize = 12f
            setPadding(0, 0, 0, 8)
        }
        col.addView(deliveryStatusText)

        var currentRegState = RegistrationState.UNAVAILABLE
        var lastError: String? = null

        val actionRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        val registerButton = MaterialButton(context).apply {
            text = "Register Meta Glasses"
            isAllCaps = false
            textSize = 12f
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { marginEnd = (6 * context.resources.displayMetrics.density).toInt() }
            setOnClickListener {
                val activity = findHostActivity(context)
                if (activity == null) {
                    Toast.makeText(context, "Unable to open Meta AI registration from this context", Toast.LENGTH_LONG).show()
                    return@setOnClickListener
                }
                val initialized = runCatching { MetaWearablesSdkCameraBridge.ensureInitialized(activity) }.getOrDefault(false)
                if (!initialized) {
                    Toast.makeText(context, "Meta Wearables SDK failed to initialize. Verify Meta AI app is installed.", Toast.LENGTH_LONG).show()
                    return@setOnClickListener
                }
                runCatching {
                    if (MetaGlassesUiFormatter.shouldTriggerRegistration(currentRegState)) {
                        Wearables.startRegistration(activity)
                    } else {
                        Wearables.startUnregistration(activity)
                    }
                }.onFailure { err ->
                    lastError = err.message ?: "Registration launch failed"
                    statusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(currentRegState, lastError)
                    Toast.makeText(context, "Meta Glasses error: ${err.message}", Toast.LENGTH_LONG).show()
                }
            }
        }
        actionRow.addView(registerButton)

        val cameraPermButton = smallBtn("Grant Camera Permission") {
            onRequestGlassesCameraPermission?.invoke()
        }.apply {
            visibility = View.GONE
        }
        actionRow.addView(cameraPermButton)
        col.addView(actionRow)

        glassesCard.addView(col)
        container.addView(glassesCard)

        val sdkReady = runCatching { MetaWearablesSdkCameraBridge.ensureInitialized(context) }.getOrDefault(false)
        if (!sdkReady) {
            statusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(
                RegistrationState.UNAVAILABLE,
                "Meta Wearables SDK not initialized"
            )
            devicesText.text = MetaGlassesUiFormatter.formatDevicesSummary(RegistrationState.UNAVAILABLE, emptyList())
            return
        }

        metaGlassesObserverJob = scope.launch {
            launch {
                runCatching {
                    Wearables.registrationErrorStream.collect { regError ->
                        lastError = regError.description
                        statusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(currentRegState, lastError)
                        Toast.makeText(context, "Meta Glasses: ${regError.description}", Toast.LENGTH_LONG).show()
                    }
                }
            }
            launch {
                runCatching {
                    combine(Wearables.registrationState, Wearables.devices) { state, deviceIds ->
                        val summaries = deviceIds.map { id ->
                            MetaGlassesUiFormatter.fromSdkDevice(id, Wearables.devicesMetadata[id]?.value)
                        }.sortedBy { it.name.lowercase() }
                        state to summaries
                    }.collect { (state, summaries) ->
                        currentRegState = state
                        if (state == RegistrationState.REGISTERED) {
                            lastError = null
                        }
                        statusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(state, lastError)
                        devicesText.text = MetaGlassesUiFormatter.formatDevicesSummary(state, summaries)
                        registerButton.text = MetaGlassesUiFormatter.primaryActionLabel(state)
                        registerButton.isEnabled = MetaGlassesUiFormatter.isPrimaryActionEnabled(state)

                        if (state == RegistrationState.REGISTERED && onRequestGlassesCameraPermission != null) {
                            val permGranted = runCatching {
                                Wearables.checkPermissionStatus(Permission.CAMERA).getOrNull() is PermissionStatus.Granted
                            }.getOrDefault(false)
                            cameraPermButton.visibility = if (permGranted) View.GONE else View.VISIBLE
                        } else {
                            cameraPermButton.visibility = View.GONE
                        }
                    }
                }.onFailure { err ->
                    statusText.text = MetaGlassesUiFormatter.formatRegistrationStatus(
                        RegistrationState.UNAVAILABLE,
                        err.message
                    )
                }
            }
        }
    }

    private fun renderConversationalLaneCard(
        container: LinearLayout,
        app: HAGeminiApp,
        locked: Boolean
    ) {
        val card = makeCard()
        val col = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        col.addView(sectionTitle("Conversational Lane (Dual-Lane Architecture)"))

        val effectiveLane = LaneConfig.getEffectiveLane(context)
        val selectedLane = LaneConfig.getSelectedLane(context)
        val currentSettings = LaneConfig.getLane2Settings(context)

        val statusSummary = TextView(context).apply {
            textSize = 12f
            setPadding(0, 0, 0, 8)
            text = when {
                effectiveLane == ConversationLane.LANE_2_PIPECAT ->
                    "Active: Lane 2 (Pipecat Multi-Model) · ${currentSettings.normalizedServerUrl}\n" +
                        "WebRTC full-duplex audio, >=1 FPS camera & glasses stills (Lane 1 untouched)."
                selectedLane == ConversationLane.LANE_2_PIPECAT && !currentSettings.isConfigured ->
                    "Lane 2 selected but server URL not set — safely falling back to Lane 1 (Gemini Direct)."
                else ->
                    "Active: Lane 1 (Gemini Direct — Default).\n" +
                        "Configure a Lane 2 Pipecat server below to opt into WebRTC multi-model sessions."
            }
        }
        col.addView(statusSummary)

        val laneOptions = listOf(
            ConversationLane.LANE_1_GEMINI_DIRECT,
            ConversationLane.LANE_2_PIPECAT
        )
        var updatingLaneUi = false
        val laneSpinner = Spinner(context).apply {
            adapter = ArrayAdapter(
                context,
                android.R.layout.simple_spinner_dropdown_item,
                laneOptions.map { it.displayName }
            )
            isEnabled = !locked
            setSelection(laneOptions.indexOf(selectedLane).coerceAtLeast(0), false)
        }
        col.addView(laneSpinner)

        val serverUrlInput = EditText(context).apply {
            hint = "Lane 2 Pipecat Server URL (e.g. http://workstation:8766)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine(true)
            setText(currentSettings.serverUrl)
            isEnabled = !locked
        }
        col.addView(serverUrlInput)

        val providerSectionLabel = TextView(context).apply {
            text = if (locked) {
                "Primary S2S Model (locked during active session — end call to switch):"
            } else {
                "Primary S2S Model (pre-session manual selector · 1 active voice/session):"
            }
            textSize = 12f
            setPadding(0, 6, 0, 2)
        }
        col.addView(providerSectionLabel)

        var providerOptions = uk.co.mrsheep.halive.core.Lane2ProviderCatalog.buildSelectorOptions(
            savedProviderId = currentSettings.providerId
        )
        var selectedProviderId = currentSettings.providerId.trim()
        var updatingProviderUi = false
        val providerSpinner = Spinner(context).apply {
            adapter = ArrayAdapter(
                context,
                android.R.layout.simple_spinner_dropdown_item,
                providerOptions.map { it.displayLabel }
            )
            isEnabled = !locked
            val initialIdx = providerOptions.indexOfFirst {
                it.providerId.equals(selectedProviderId, ignoreCase = true)
            }.takeIf { it >= 0 } ?: 0
            setSelection(initialIdx, false)
        }
        col.addView(providerSpinner)

        val modelVoiceRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        val modelInput = EditText(context).apply {
            val activeOpt = providerOptions.firstOrNull {
                it.providerId.equals(selectedProviderId, ignoreCase = true)
            }
            hint = if (!activeOpt?.defaultModel.isNullOrBlank()) {
                "Model override (default: ${activeOpt?.defaultModel})"
            } else {
                "Model override (optional)"
            }
            inputType = InputType.TYPE_CLASS_TEXT
            setSingleLine(true)
            setText(currentSettings.modelName)
            isEnabled = !locked
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val voiceInput = EditText(context).apply {
            hint = "Voice (optional — native voice default)"
            inputType = InputType.TYPE_CLASS_TEXT
            setSingleLine(true)
            setText(currentSettings.voiceName)
            isEnabled = !locked
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        modelVoiceRow.addView(modelInput)
        modelVoiceRow.addView(voiceInput)
        col.addView(modelVoiceRow)

        fun refreshProviderSpinner(discovered: List<uk.co.mrsheep.halive.services.pipecat.PipecatProviderInfo>) {
            val merged = uk.co.mrsheep.halive.core.Lane2ProviderCatalog.buildSelectorOptions(
                discovered = discovered.map { Triple(it.providerId, it.displayName, it.configured to it.defaultModel) },
                savedProviderId = selectedProviderId
            )
            providerOptions = merged
            updatingProviderUi = true
            try {
                providerSpinner.adapter = ArrayAdapter(
                    context,
                    android.R.layout.simple_spinner_dropdown_item,
                    merged.map { it.displayLabel }
                )
                val idx = merged.indexOfFirst {
                    it.providerId.equals(selectedProviderId, ignoreCase = true)
                }.takeIf { it >= 0 } ?: 0
                providerSpinner.setSelection(idx, false)
            } finally {
                updatingProviderUi = false
            }
        }

        providerSpinner.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long) {
                if (updatingProviderUi || locked) return
                val chosen = providerOptions.getOrNull(position) ?: return
                selectedProviderId = chosen.providerId
                modelInput.hint = if (chosen.defaultModel.isNotBlank()) {
                    "Model override (default: ${chosen.defaultModel})"
                } else {
                    "Model override (optional)"
                }
                val updated = LaneConfig.getLane2Settings(context).copy(providerId = chosen.providerId)
                LaneConfig.saveLane2Settings(context, updated)
            }

            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
        }

        val fpsValues = listOf(1, 2, 5, 10)
        val fpsRow = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        fpsRow.addView(TextView(context).apply {
            text = "Lane 2 Camera FPS: "
            textSize = 12f
        })
        val fpsSpinner = Spinner(context).apply {
            adapter = ArrayAdapter(
                context,
                android.R.layout.simple_spinner_dropdown_item,
                fpsValues.map { "$it FPS" }
            )
            isEnabled = !locked
            val idx = fpsValues.indexOf(currentSettings.cameraFps).takeIf { it >= 0 } ?: 0
            setSelection(idx, false)
        }
        fpsRow.addView(fpsSpinner)
        col.addView(fpsRow)

        val iceUrlInput = EditText(context).apply {
            hint = "Optional custom STUN/TURN URL (blank uses server ICE)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine(true)
            setText(currentSettings.customIceServerUrl)
            isEnabled = !locked
        }
        col.addView(iceUrlInput)

        val iceCredRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        val iceUserInput = EditText(context).apply {
            hint = "TURN username (optional)"
            inputType = InputType.TYPE_CLASS_TEXT
            setSingleLine(true)
            setText(currentSettings.customIceUsername)
            isEnabled = !locked
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val icePassInput = EditText(context).apply {
            hint = if (currentSettings.customIceCredential.isNotBlank()) "TURN credential (saved)" else "TURN credential (optional)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            setSingleLine(true)
            setText(currentSettings.customIceCredential)
            isEnabled = !locked
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        iceCredRow.addView(iceUserInput)
        iceCredRow.addView(icePassInput)
        col.addView(iceCredRow)

        val discoveryStatus = TextView(context).apply {
            textSize = 11f
            setPadding(0, 4, 0, 6)
            visibility = View.GONE
        }
        col.addView(discoveryStatus)

        fun collectSettingsFromInputs(): Lane2Settings {
            val fps = fpsValues.getOrElse(fpsSpinner.selectedItemPosition) { Lane2Settings.DEFAULT_CAMERA_FPS }
            val chosenProvider = providerOptions.getOrNull(providerSpinner.selectedItemPosition)?.providerId
                ?: selectedProviderId
            return Lane2Settings(
                serverUrl = serverUrlInput.text?.toString().orEmpty(),
                providerId = chosenProvider,
                modelName = modelInput.text?.toString().orEmpty(),
                voiceName = voiceInput.text?.toString().orEmpty(),
                cameraFps = fps,
                customIceServerUrl = iceUrlInput.text?.toString().orEmpty(),
                customIceUsername = iceUserInput.text?.toString().orEmpty(),
                customIceCredential = icePassInput.text?.toString().orEmpty()
            )
        }

        laneSpinner.onItemSelectedListener = object : android.widget.AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: android.widget.AdapterView<*>?, view: View?, position: Int, id: Long) {
                if (updatingLaneUi || locked) return
                val chosen = laneOptions.getOrElse(position) { ConversationLane.LANE_1_GEMINI_DIRECT }
                val draft = collectSettingsFromInputs()
                if (chosen == ConversationLane.LANE_2_PIPECAT && !draft.isConfigured) {
                    Toast.makeText(
                        context,
                        "Enter a valid Lane 2 http(s):// server URL and tap Save first",
                        Toast.LENGTH_SHORT
                    ).show()
                }
                LaneConfig.setSelectedLane(context, chosen)
                onRefreshHeader()
                val effective = LaneConfig.getEffectiveLane(context)
                statusSummary.text = if (effective == ConversationLane.LANE_2_PIPECAT) {
                    "Active: Lane 2 (Pipecat Multi-Model) · ${LaneConfig.getLane2Settings(context).normalizedServerUrl}"
                } else if (chosen == ConversationLane.LANE_2_PIPECAT) {
                    "Lane 2 selected (save valid server URL to activate; currently falling back to Lane 1)."
                } else {
                    "Active: Lane 1 (Gemini Direct — Default)."
                }
            }

            override fun onNothingSelected(parent: android.widget.AdapterView<*>?) {}
        }

        val btnRow = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        btnRow.addView(smallBtn("Save Lane 2") {
            if (locked) return@smallBtn
            val draft = collectSettingsFromInputs()
            if (draft.serverUrl.isNotBlank() && !draft.isConfigured) {
                Toast.makeText(context, "Server URL must start with http:// or https://", Toast.LENGTH_SHORT).show()
                return@smallBtn
            }
            val saved = LaneConfig.saveLane2Settings(context, draft)
            val chosen = laneOptions.getOrElse(laneSpinner.selectedItemPosition) { ConversationLane.LANE_1_GEMINI_DIRECT }
            LaneConfig.setSelectedLane(context, chosen)
            onRefreshHeader()
            Toast.makeText(
                context,
                if (LaneConfig.isLane2Active(context)) {
                    "Saved Lane 2 (${saved.normalizedServerUrl})"
                } else {
                    "Saved Lane 2 settings (active: ${LaneConfig.getEffectiveLane(context).shortBadge})"
                },
                Toast.LENGTH_SHORT
            ).show()
            render(container)
        }.apply { isEnabled = !locked })

        btnRow.addView(smallBtn("Test & Discover") {
            val draft = collectSettingsFromInputs()
            if (!draft.isConfigured) {
                Toast.makeText(context, "Enter a valid http:// or https:// Pipecat server URL first", Toast.LENGTH_SHORT).show()
                return@smallBtn
            }
            discoveryStatus.visibility = View.VISIBLE
            discoveryStatus.text = "Checking ${draft.normalizedServerUrl}/health and /api/v1/providers..."
            scope.launch {
                val signer = runCatching {
                    val id = app.deviceIdentity ?: DeviceIdentityStore.getOrCreate(context)
                    PaxRequestSigner(id.deviceId, id.seedBytes)
                }.getOrNull()
                val client = PipecatSignalingClient(app.sharedHttpClient) { signer }
                val healthRes = client.checkHealth(draft.normalizedServerUrl)
                val providersRes = client.fetchProviders(draft.normalizedServerUrl)
                healthRes.onSuccess { health ->
                    val provList = providersRes.getOrDefault(emptyList())
                    if (provList.isNotEmpty()) {
                        refreshProviderSpinner(provList)
                    }
                    val provSummary = if (provList.isEmpty()) {
                        "default=${health.defaultProvider}"
                    } else {
                        provList.joinToString(", ") { p ->
                            "${p.providerId}(${if (p.configured) "ready" else "unconfigured"})"
                        }
                    }
                    discoveryStatus.text =
                        "OK · Pipecat ${health.pipecatVersion} · Server ${health.serverVersion}\n" +
                            "Providers: $provSummary\n" +
                            "Bridges: ${health.connectedBridges}/${health.totalBridges} · " +
                            "Auth: ${if (health.authRequired) "Ed25519 required" else "open/optional"} · " +
                            "TURN: ${if (health.turnEphemeralEnabled) "ephemeral Coturn" else "static/STUN"}"
                }.onFailure { err ->
                    discoveryStatus.text = "Connection failed: ${SecretRedactor.redact(err.message ?: "unknown error")}"
                }
            }
        })
        col.addView(btnRow)

        // Opportunistically refresh live provider availability when Lane 2 server is configured
        if (currentSettings.isConfigured) {
            scope.launch {
                val client = PipecatSignalingClient(app.sharedHttpClient)
                client.fetchProviders(currentSettings.normalizedServerUrl).onSuccess { provList ->
                    if (provList.isNotEmpty()) {
                        refreshProviderSpinner(provList)
                    }
                }
            }
        }

        card.addView(col)
        container.addView(card)
    }

    private fun findHostActivity(ctx: Context): Activity? {
        var current: Context? = ctx
        while (current is ContextWrapper) {
            if (current is Activity) return current
            current = current.baseContext
        }
        return null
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
