package uk.co.mrsheep.halive.ui.skills

import android.os.Bundle
import android.text.Editable
import android.text.TextWatcher
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.core.widget.NestedScrollView
import androidx.lifecycle.lifecycleScope
import com.google.android.material.bottomsheet.BottomSheetBehavior
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.google.android.material.bottomsheet.BottomSheetDialogFragment
import com.google.android.material.button.MaterialButton
import com.google.android.material.card.MaterialCardView
import com.google.android.material.chip.Chip
import com.google.android.material.chip.ChipGroup
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.control.PaxSheet
import uk.co.mrsheep.halive.services.bridge.BridgeSkillSummary
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient

/**
 * Live Skills Inspector & Manager Bottom Sheet (#17).
 * Lists bundled, Termux-local, and bridge SKILL.md catalog entries with locality badges,
 * dependency health, per-profile activation states (Default / Pinned / Disabled / On-Demand),
 * quick pinning toggles, and full SKILL.md detail inspection.
 */
class SkillsInspectorBottomSheet : BottomSheetDialogFragment() {

    private var allSkills: List<BridgeSkillSummary> = emptyList()
    private var activeProfile: Profile? = null
    private var searchQuery: String = ""
    private var localityFilter: String = "all"

    private lateinit var summaryText: TextView
    private lateinit var listContainer: LinearLayout

    companion object {
        fun newInstance(): SkillsInspectorBottomSheet = SkillsInspectorBottomSheet()
    }

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View {
        val ctx = requireContext()
        val root = LinearLayout(ctx).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(36, 28, 36, 32)
        }
        root.addView(TextView(ctx).apply {
            text = "Skills Inspector & Manager"
            textSize = 18f
        })
        summaryText = TextView(ctx).apply {
            text = "Loading skills catalog from bridge..."
            textSize = 12f
            setPadding(0, 4, 0, 12)
        }
        root.addView(summaryText)

        val searchInput = EditText(ctx).apply {
            hint = "Filter skills by name, tag, or description..."
            setSingleLine(true)
            textSize = 13f
            addTextChangedListener(object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
                override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
                override fun afterTextChanged(s: Editable?) {
                    searchQuery = s?.toString().orEmpty()
                    renderSkillsList()
                }
            })
        }
        root.addView(searchInput)

        val chips = ChipGroup(ctx).apply {
            isSingleSelection = true
            isSelectionRequired = true
        }
        for ((key, label) in listOf(
            "all" to "All",
            "on-device" to "On-Device",
            "local-bridge" to "Local Bridge",
            "remote-fleet" to "Remote Fleet"
        )) {
            chips.addView(Chip(ctx).apply {
                text = label
                isCheckable = true
                isChecked = key == "all"
                setOnClickListener {
                    localityFilter = key
                    renderSkillsList()
                }
            })
        }
        root.addView(chips)

        listContainer = LinearLayout(ctx).apply { orientation = LinearLayout.VERTICAL }
        val scroll = NestedScrollView(ctx).apply {
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                (380 * resources.displayMetrics.density).toInt()
            )
            addView(listContainer)
        }
        root.addView(scroll)
        return root
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)
        (dialog as? BottomSheetDialog)?.behavior?.apply {
            skipCollapsed = true
            state = BottomSheetBehavior.STATE_EXPANDED
        }
        val app = requireContext().applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState { it.copy(openSheet = PaxSheet.SKILLS_INSPECTOR) }
        loadSkills()
    }

    override fun onDestroyView() {
        val app = context?.applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState {
            if (it.openSheet == PaxSheet.SKILLS_INSPECTOR) it.copy(openSheet = PaxSheet.NONE) else it
        }
        super.onDestroyView()
    }

    private fun loadSkills() {
        val app = requireContext().applicationContext as HAGeminiApp
        val enabledPairs = app.getEnabledBridgeClients()
        viewLifecycleOwner.lifecycleScope.launch {
            activeProfile = app.profileService.getActiveProfile()
            val clients = enabledPairs.map { it.second }.ifEmpty { listOf(FleetBridgeClient.fromContext(requireContext())) }
            val results = clients.map { c -> async { c.listSkills() } }.awaitAll()
            val merged = results.flatMap { it.getOrDefault(emptyList()) }
            if (merged.isEmpty() && results.all { it.isFailure }) {
                val err = results.first().exceptionOrNull()
                summaryText.text = "Bridges unavailable: ${err?.message ?: "check settings"}"
                listContainer.removeAllViews()
                listContainer.addView(TextView(requireContext()).apply {
                    text = "Could not load /api/v1/skills from any enabled Fleet bridge."
                    setPadding(8, 16, 8, 16)
                })
                return@launch
            }
            allSkills = merged
            val readyCount = merged.count { it.ready }
            val bridgeCountLabel = if (clients.size > 1) " across ${clients.size} bridges" else ""
            summaryText.text = "${merged.size} skills indexed$bridgeCountLabel · $readyCount ready · Active profile: ${activeProfile?.name ?: "Default"}"
            renderSkillsList()
        }
    }

    private fun renderSkillsList() {
        listContainer.removeAllViews()
        val ctx = requireContext()
        val filtered = SkillsUiFormatter.filterSkills(allSkills, searchQuery, localityFilter)
        if (filtered.isEmpty()) {
            listContainer.addView(TextView(ctx).apply {
                text = "No matching skills."
                setPadding(8, 16, 8, 16)
            })
            return
        }

        for (skill in filtered) {
            val stateLabel = SkillsUiFormatter.activationStateLabel(skill, activeProfile)
            val locBadge = SkillsUiFormatter.localityBadge(skill.locality)
            val health = SkillsUiFormatter.dependencyHealthLabel(skill)

            val card = MaterialCardView(ctx).apply {
                radius = 12f * resources.displayMetrics.density
                cardElevation = 0f
                setContentPadding(22, 16, 22, 16)
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT
                ).apply { bottomMargin = (8 * resources.displayMetrics.density).toInt() }
            }
            val col = LinearLayout(ctx).apply { orientation = LinearLayout.VERTICAL }
            val hostBadge = skill.bridgeName.takeIf { it.isNotBlank() }?.let { " · $it" } ?: ""
            col.addView(TextView(ctx).apply {
                text = "${skill.name}  [$locBadge · $stateLabel$hostBadge]"
                textSize = 14f
            })
            col.addView(TextView(ctx).apply {
                text = "Health: $health · Source: ${skill.source.ifBlank { "voice" }}"
                textSize = 11f
            })
            if (skill.description.isNotBlank()) {
                col.addView(TextView(ctx).apply {
                    text = skill.description
                    textSize = 12f
                    setPadding(0, 4, 0, 8)
                })
            }
            val btnRow = LinearLayout(ctx).apply { orientation = LinearLayout.HORIZONTAL }
            btnRow.addView(smallBtn("Inspect") { showSkillDetail(skill.name, skill.bridgeId) })
            if (activeProfile != null) {
                val isPinned = skill.name in activeProfile!!.pinnedSkills
                val isDisabled = skill.name in activeProfile!!.disabledSkills
                btnRow.addView(smallBtn(if (isPinned) "Unpin" else "Pin") {
                    toggleSkillOnActiveProfile(skill.name, if (isPinned) "unpin" else "pin")
                })
                btnRow.addView(smallBtn(if (isDisabled) "Enable" else "Disable") {
                    toggleSkillOnActiveProfile(skill.name, if (isDisabled) "unpin" else "disable")
                })
            }
            col.addView(btnRow)
            card.addView(col)
            listContainer.addView(card)
        }
    }

    private fun toggleSkillOnActiveProfile(skillName: String, mode: String) {
        val prof = activeProfile ?: return
        val app = requireContext().applicationContext as HAGeminiApp
        val (pinned, disabled) = when (mode) {
            "pin" -> (prof.pinnedSkills + skillName) to (prof.disabledSkills - skillName)
            "disable" -> (prof.pinnedSkills - skillName) to (prof.disabledSkills + skillName)
            else -> (prof.pinnedSkills - skillName) to (prof.disabledSkills - skillName)
        }
        viewLifecycleOwner.lifecycleScope.launch {
            activeProfile = app.profileService.updateProfile(
                prof.copy(pinnedSkills = pinned, disabledSkills = disabled)
            )
            renderSkillsList()
            Toast.makeText(requireContext(), "Updated $skillName ($mode) on ${prof.name}", Toast.LENGTH_SHORT).show()
        }
    }

    private fun showSkillDetail(skillName: String, bridgeId: String = "") {
        val app = requireContext().applicationContext as HAGeminiApp
        val client = bridgeId.takeIf { it.isNotBlank() }?.let { app.getBridgeClientById(it) }
            ?: FleetBridgeClient.fromContext(requireContext())
        viewLifecycleOwner.lifecycleScope.launch {
            client.getSkill(skillName).onSuccess { detail ->
                val scroll = ScrollView(requireContext()).apply {
                    addView(TextView(requireContext()).apply {
                        text = buildString {
                            append("Locality: ${detail.locality}\n")
                            append("Ready: ${detail.ready}\n")
                            if (detail.requiredLocalTools.isNotEmpty()) {
                                append("Local Tools: ${detail.requiredLocalTools.joinToString(", ")}\n")
                            }
                            if (detail.requiredMcp.isNotEmpty()) {
                                append("MCP Servers: ${detail.requiredMcp.joinToString(", ")}\n")
                            }
                            append("\n")
                            append(detail.content)
                        }
                        textSize = 12f
                        setPadding(28, 16, 28, 16)
                        setTextIsSelectable(true)
                    })
                }
                AlertDialog.Builder(requireContext())
                    .setTitle(detail.name)
                    .setView(scroll)
                    .setPositiveButton("Close", null)
                    .show()
            }.onFailure { err ->
                Toast.makeText(requireContext(), "Failed loading skill: ${err.message}", Toast.LENGTH_SHORT).show()
            }
        }
    }

    private fun smallBtn(label: String, onClick: () -> Unit): MaterialButton =
        MaterialButton(requireContext(), null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = label
            isAllCaps = false
            textSize = 11f
            minWidth = 0
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { marginEnd = (6 * resources.displayMetrics.density).toInt() }
            setOnClickListener { onClick() }
        }
}
