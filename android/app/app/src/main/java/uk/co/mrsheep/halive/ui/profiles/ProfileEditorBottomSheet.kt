package uk.co.mrsheep.halive.ui.profiles

import android.os.Bundle
import android.view.Gravity
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.ArrayAdapter
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.core.widget.NestedScrollView
import androidx.lifecycle.lifecycleScope
import com.google.android.material.bottomsheet.BottomSheetBehavior
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.google.android.material.bottomsheet.BottomSheetDialogFragment
import com.google.android.material.button.MaterialButton
import com.google.android.material.switchmaterial.SwitchMaterial
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.ProfileSource
import uk.co.mrsheep.halive.core.SkillActivationMode
import uk.co.mrsheep.halive.core.ToolFilterMode
import uk.co.mrsheep.halive.core.control.PaxSheet
import uk.co.mrsheep.halive.core.control.UiCommand
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient
import uk.co.mrsheep.halive.services.mcp.McpClientManager
import java.util.UUID

/**
 * Pax v3 Profile Editor Bottom Sheet (#17).
 * Supports name, model, thinking level, voice + bridge audio preview (#8), core toggles,
 * dynamic MCP tool allowlist from live tools/list, per-profile skill pinning, lossless
 * expandable Advanced fields, and inline Test Profile verification.
 */
class ProfileEditorBottomSheet : BottomSheetDialogFragment() {

    private var profileId: String? = null
    private var editingProfile: Profile? = null
    var onSaved: (() -> Unit)? = null

    private val availableModels = listOf(
        "gemini-4-live",
        "gemini-3.1-flash-live-preview",
        "gemini-2.5-flash-native-audio-preview-12-2025",
        "gemini-2.5-flash-native-audio"
    )
    private val availableVoices = listOf("Kore", "Aoede", "Puck", "Charon", "Fenrir", "Leda", "Orus", "Zephyr")
    private val thinkingLevels = listOf("minimal", "low", "medium", "high")

    private val selectedTools = mutableSetOf<String>()
    private val pinnedSkills = mutableSetOf<String>()
    private val disabledSkills = mutableSetOf<String>()

    companion object {
        private const val ARG_PROFILE_ID = "arg_profile_id"

        fun newInstance(profileId: String? = null): ProfileEditorBottomSheet = ProfileEditorBottomSheet().apply {
            arguments = Bundle().apply {
                if (!profileId.isNullOrBlank()) putString(ARG_PROFILE_ID, profileId)
            }
        }
    }

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View {
        val ctx = requireContext()
        val app = ctx.applicationContext as HAGeminiApp
        profileId = arguments?.getString(ARG_PROFILE_ID)
        val existing = profileId?.let { id -> app.profileService.getAllProfiles().firstOrNull { it.id == id } }
        editingProfile = existing
        val base = existing ?: Profile.createDefault().copy(id = UUID.randomUUID().toString(), name = "")

        selectedTools.clear()
        selectedTools.addAll(base.selectedToolNames)
        pinnedSkills.clear()
        pinnedSkills.addAll(base.pinnedSkills)
        disabledSkills.clear()
        disabledSkills.addAll(base.disabledSkills)

        val scroll = NestedScrollView(ctx).apply {
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT
            )
        }
        val root = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(36, 28, 36, 40)
        }
        scroll.addView(root)

        root.addView(TextView(ctx).apply {
            text = if (existing == null) "New Pax Profile" else "Edit Profile · ${existing.name}"
            textSize = 18f
        })
        if (base.source == ProfileSource.SHARED) {
            root.addView(TextView(ctx).apply {
                text = "Shared HA Profile (metadata preserved on save)"
                textSize = 11f
                setPadding(0, 4, 0, 8)
            })
        }

        // Name
        root.addView(fieldLabel("Profile Name"))
        val nameInput = EditText(ctx).apply {
            hint = "e.g. Pax Field Analyst"
            setText(base.name)
            setSingleLine(true)
        }
        root.addView(nameInput)

        // Model selector
        root.addView(fieldLabel("Gemini Live Model"))
        val models = (availableModels + base.model).distinct()
        val modelSpinner = Spinner(ctx).apply {
            adapter = ArrayAdapter(ctx, android.R.layout.simple_spinner_dropdown_item, models)
            setSelection(models.indexOf(base.model).coerceAtLeast(0))
        }
        root.addView(modelSpinner)

        // Thinking level
        root.addView(fieldLabel("Thinking Level"))
        val thinkingSpinner = Spinner(ctx).apply {
            adapter = ArrayAdapter(ctx, android.R.layout.simple_spinner_dropdown_item, thinkingLevels)
            setSelection(thinkingLevels.indexOf(base.thinkingLevel.lowercase()).coerceAtLeast(1))
        }
        root.addView(thinkingSpinner)

        // Voice picker + Bridge Audio Preview (#8)
        root.addView(fieldLabel("Voice & Bridge Audio Preview"))
        val voiceRow = LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val voices = (availableVoices + base.voice).distinct()
        val voiceSpinner = Spinner(ctx).apply {
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            adapter = ArrayAdapter(ctx, android.R.layout.simple_spinner_dropdown_item, voices)
            setSelection(voices.indexOf(base.voice).coerceAtLeast(0))
        }
        val previewVoiceBtn = MaterialButton(ctx, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = "▶ Preview"
            isAllCaps = false
            textSize = 12f
            setOnClickListener {
                val chosenVoice = voiceSpinner.selectedItem?.toString() ?: base.voice
                app.uiCommandBus.emit(UiCommand.PreviewVoice(chosenVoice))
            }
        }
        voiceRow.addView(voiceSpinner)
        voiceRow.addView(previewVoiceBtn)
        root.addView(voiceRow)

        // Core toggles
        val bargeInSwitch = SwitchMaterial(ctx).apply {
            text = "Allow Interruptions / Barge-In"
            isChecked = base.interruptable
        }
        val transcriptionSwitch = SwitchMaterial(ctx).apply {
            text = "Transcription Logging"
            isChecked = base.enableTranscription
        }
        val autoStartSwitch = SwitchMaterial(ctx).apply {
            text = "Auto-Start Chat"
            isChecked = base.autoStartChat
        }
        root.addView(bargeInSwitch)
        root.addView(transcriptionSwitch)
        root.addView(autoStartSwitch)

        // System prompt
        root.addView(fieldLabel("System Prompt"))
        val promptInput = EditText(ctx).apply {
            setText(base.systemPrompt)
            minLines = 3
            maxLines = 6
        }
        root.addView(promptInput)

        // Dynamic MCP Tool Allowlist (populated from live tools/list)
        root.addView(fieldLabel("MCP Tool Allowlist"))
        val selectedOnlySwitch = SwitchMaterial(ctx).apply {
            text = "Selected Tools Only (off = All Tools)"
            isChecked = base.toolFilterMode == ToolFilterMode.SELECTED
        }
        root.addView(selectedOnlySwitch)
        val toolsContainer = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            visibility = if (selectedOnlySwitch.isChecked) View.VISIBLE else View.GONE
        }
        val toolsStatus = TextView(ctx).apply {
            text = "Loading live MCP tools from bridge..."
            textSize = 11f
        }
        toolsContainer.addView(toolsStatus)
        root.addView(toolsContainer)
        selectedOnlySwitch.setOnCheckedChangeListener { _, checked ->
            toolsContainer.visibility = if (checked) View.VISIBLE else View.GONE
        }
        loadDynamicTools(toolsContainer, toolsStatus)

        // Per-Profile Skill Pinning
        root.addView(fieldLabel("Skill Activation & Pinning"))
        val activationModes = SkillActivationMode.values().map { it.name }
        val skillModeSpinner = Spinner(ctx).apply {
            adapter = ArrayAdapter(ctx, android.R.layout.simple_spinner_dropdown_item, activationModes)
            setSelection(activationModes.indexOf(base.skillActivationMode.name).coerceAtLeast(0))
        }
        root.addView(skillModeSpinner)
        val skillsContainer = LinearLayout(ctx).apply { orientation = LinearLayout.VERTICAL }
        val skillsStatus = TextView(ctx).apply {
            text = "Loading skills catalog..."
            textSize = 11f
        }
        skillsContainer.addView(skillsStatus)
        root.addView(skillsContainer)
        loadBridgeSkillsForPinning(skillsContainer, skillsStatus)

        // Expandable Advanced Section (preserves all legacy Profile fields)
        val advancedContainer = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
            setPadding(0, 6, 0, 6)
        }
        val toggleAdvancedBtn = MaterialButton(ctx, null, com.google.android.material.R.attr.borderlessButtonStyle).apply {
            text = "▸ Show Advanced Fields"
            isAllCaps = false
            setOnClickListener {
                val show = advancedContainer.visibility != View.VISIBLE
                advancedContainer.visibility = if (show) View.VISIBLE else View.GONE
                text = if (show) "▾ Hide Advanced Fields" else "▸ Show Advanced Fields"
            }
        }
        root.addView(toggleAdvancedBtn)

        val personalityInput = EditText(ctx).apply { hint = "Personality"; setText(base.personality) }
        val backgroundInput = EditText(ctx).apply { hint = "Background info"; setText(base.backgroundInfo) }
        val initialMsgInput = EditText(ctx).apply { hint = "Initial message to agent"; setText(base.initialMessageToAgent) }
        val camerasInput = EditText(ctx).apply {
            hint = "Allowed model cameras (comma-separated entity IDs)"
            setText(base.allowedModelCameras.joinToString(", "))
        }
        val liveContextSwitch = SwitchMaterial(ctx).apply { text = "Include Live Context"; isChecked = base.includeLiveContext }
        val affectiveSwitch = SwitchMaterial(ctx).apply { text = "Enable Affective Dialog"; isChecked = base.enableAffectiveDialog }
        val proactivitySwitch = SwitchMaterial(ctx).apply { text = "Enable Proactivity"; isChecked = base.enableProactivity }

        advancedContainer.addView(fieldLabel("Personality"))
        advancedContainer.addView(personalityInput)
        advancedContainer.addView(fieldLabel("Background Info"))
        advancedContainer.addView(backgroundInput)
        advancedContainer.addView(fieldLabel("Initial Message To Agent"))
        advancedContainer.addView(initialMsgInput)
        advancedContainer.addView(fieldLabel("Allowed Model Cameras"))
        advancedContainer.addView(camerasInput)
        advancedContainer.addView(liveContextSwitch)
        advancedContainer.addView(affectiveSwitch)
        advancedContainer.addView(proactivitySwitch)
        root.addView(advancedContainer)

        fun buildCandidate(): Profile {
            val cams = camerasInput.text?.toString().orEmpty()
                .split(",")
                .map { it.trim() }
                .filter { it.isNotEmpty() }
                .toSet()
            return base.copy(
                name = nameInput.text?.toString()?.trim().orEmpty().ifBlank { "Untitled Profile" },
                model = modelSpinner.selectedItem?.toString() ?: base.model,
                thinkingLevel = thinkingSpinner.selectedItem?.toString() ?: base.thinkingLevel,
                voice = voiceSpinner.selectedItem?.toString() ?: base.voice,
                interruptable = bargeInSwitch.isChecked,
                enableTranscription = transcriptionSwitch.isChecked,
                autoStartChat = autoStartSwitch.isChecked,
                systemPrompt = promptInput.text?.toString().orEmpty(),
                toolFilterMode = if (selectedOnlySwitch.isChecked) ToolFilterMode.SELECTED else ToolFilterMode.ALL,
                selectedToolNames = selectedTools.toSet(),
                skillActivationMode = runCatching {
                    SkillActivationMode.valueOf(skillModeSpinner.selectedItem?.toString() ?: "DEFAULT")
                }.getOrDefault(SkillActivationMode.DEFAULT),
                pinnedSkills = pinnedSkills.toSet(),
                disabledSkills = disabledSkills.toSet(),
                personality = personalityInput.text?.toString().orEmpty(),
                backgroundInfo = backgroundInput.text?.toString().orEmpty(),
                initialMessageToAgent = initialMsgInput.text?.toString().orEmpty(),
                allowedModelCameras = cams,
                includeLiveContext = liveContextSwitch.isChecked,
                enableAffectiveDialog = affectiveSwitch.isChecked,
                enableProactivity = proactivitySwitch.isChecked
            )
        }

        // Action buttons: Test Profile + Save
        val actionsRow = LinearLayout(ctx).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, 16, 0, 0)
        }
        val testBtn = MaterialButton(ctx, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = "Test Profile"
            isAllCaps = false
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
                marginEnd = 12
            }
            setOnClickListener {
                val c = buildCandidate()
                val issues = buildList {
                    if (c.name.isBlank()) add("Profile name is empty")
                    if (c.systemPrompt.isBlank()) add("System prompt is blank")
                    if (c.toolFilterMode == ToolFilterMode.SELECTED && c.selectedToolNames.isEmpty()) {
                        add("Selected Tools Only is enabled with 0 tools selected")
                    }
                    val overlap = c.pinnedSkills.intersect(c.disabledSkills)
                    if (overlap.isNotEmpty()) add("Skills both pinned and disabled: ${overlap.joinToString()}")
                }
                val summary = if (issues.isEmpty()) {
                    "Profile '${c.name}' passed validation.\nModel: ${c.model}\nVoice: ${c.voice}\nThinking: ${c.thinkingLevel}\nPinned skills: ${c.pinnedSkills.size}"
                } else {
                    "Warnings:\n• " + issues.joinToString("\n• ")
                }
                AlertDialog.Builder(ctx)
                    .setTitle("Test Profile")
                    .setMessage(summary)
                    .setPositiveButton("OK", null)
                    .show()
            }
        }
        val saveBtn = MaterialButton(ctx).apply {
            text = "Save Profile"
            isAllCaps = false
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            setOnClickListener {
                val candidate = buildCandidate()
                viewLifecycleOwner.lifecycleScope.launch {
                    if (existing == null) {
                        app.profileService.createProfile(candidate)
                    } else {
                        app.profileService.updateProfile(candidate)
                    }
                    onSaved?.invoke()
                    Toast.makeText(ctx, "Saved profile '${candidate.name}'", Toast.LENGTH_SHORT).show()
                    dismiss()
                }
            }
        }
        actionsRow.addView(testBtn)
        actionsRow.addView(saveBtn)
        root.addView(actionsRow)

        return scroll
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)
        (dialog as? BottomSheetDialog)?.behavior?.apply {
            skipCollapsed = true
            state = BottomSheetBehavior.STATE_EXPANDED
        }
        val app = requireContext().applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState { it.copy(openSheet = PaxSheet.PROFILE_EDITOR) }
    }

    override fun onDestroyView() {
        val app = context?.applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState {
            if (it.openSheet == PaxSheet.PROFILE_EDITOR) it.copy(openSheet = PaxSheet.NONE) else it
        }
        super.onDestroyView()
    }

    private fun loadDynamicTools(container: LinearLayout, status: TextView) {
        val ctx = requireContext()
        val app = ctx.applicationContext as HAGeminiApp
        val fleetUrl = FleetConfig.getBaseUrl(ctx) ?: app.fleetBaseUrl
        val token = FleetConfig.getBearerToken(ctx) ?: app.fleetBearerToken
        if (fleetUrl.isNullOrBlank()) {
            status.text = "Configure Fleet Bridge URL to load live MCP tools."
            return
        }
        viewLifecycleOwner.lifecycleScope.launch {
            val mcp = McpClientManager(
                baseUrl = fleetUrl,
                bearerToken = token,
                sharedHttpClient = app.sharedHttpClient,
                requestSigner = app.getFleetRequestSigner(fleetUrl, token)
            )
            try {
                mcp.connect()
                val tools = mcp.getTools().sortedBy { it.name }
                status.text = "${tools.size} live MCP tools from bridge:"
                for (tool in tools) {
                    container.addView(CheckBox(ctx).apply {
                        text = tool.name
                        isChecked = selectedTools.contains(tool.name)
                        setOnCheckedChangeListener { _, checked ->
                            if (checked) selectedTools.add(tool.name) else selectedTools.remove(tool.name)
                        }
                    })
                }
            } catch (e: Exception) {
                status.text = "Could not load live MCP tools: ${e.message}"
            } finally {
                mcp.shutdown()
            }
        }
    }

    private fun loadBridgeSkillsForPinning(container: LinearLayout, status: TextView) {
        val ctx = requireContext()
        val client = FleetBridgeClient.fromContext(ctx)
        viewLifecycleOwner.lifecycleScope.launch {
            client.listSkills().onSuccess { skills ->
                status.text = "Pin skills to preload for this profile (${skills.size} available):"
                for (skill in skills) {
                    container.addView(CheckBox(ctx).apply {
                        text = "${skill.name} [${skill.locality}]"
                        isChecked = pinnedSkills.contains(skill.name)
                        setOnCheckedChangeListener { _, checked ->
                            if (checked) {
                                pinnedSkills.add(skill.name)
                                disabledSkills.remove(skill.name)
                            } else {
                                pinnedSkills.remove(skill.name)
                            }
                        }
                    })
                }
            }.onFailure { err ->
                status.text = "Skills catalog offline (${err.message}); existing pinned skills preserved."
            }
        }
    }

    private fun fieldLabel(label: String): TextView = TextView(requireContext()).apply {
        text = label
        textSize = 12f
        setPadding(0, 12, 0, 2)
    }
}
