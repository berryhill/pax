package uk.co.mrsheep.halive.ui

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.os.Bundle
import android.text.Editable
import android.text.TextWatcher
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.lifecycle.lifecycleScope
import com.google.android.material.bottomsheet.BottomSheetBehavior
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.google.android.material.bottomsheet.BottomSheetDialogFragment
import com.google.android.material.button.MaterialButton
import com.google.android.material.card.MaterialCardView
import com.google.android.material.switchmaterial.SwitchMaterial
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.SecureTokenStorage
import uk.co.mrsheep.halive.core.control.PaxSheet
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryItem
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient

/**
 * Always-On Memory (SQLite v2) inspection and management bottom sheet (#18).
 * Displays bridge memory state, 30-day TTL & redaction indicators, stored records,
 * confirmation-gated per-item Forget, redacted JSON export, and Forget All.
 */
class MemoryBottomSheet : BottomSheetDialogFragment() {

    private lateinit var statusSummary: TextView
    private lateinit var memoryEnabledSwitch: SwitchMaterial
    private lateinit var memoryIncognitoSwitch: SwitchMaterial
    private lateinit var memorySearchInput: EditText
    private lateinit var memoryItemsContainer: LinearLayout
    private lateinit var memoryExportButton: MaterialButton
    private lateinit var memoryForgetAllButton: MaterialButton

    private var allItems: List<BridgeMemoryItem> = emptyList()
    private var memoryEnabled: Boolean = false
    private var currentQuery: String = ""
    private var suppressSwitchCallback: Boolean = false

    companion object {
        fun newInstance(): MemoryBottomSheet = MemoryBottomSheet()
    }

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View = inflater.inflate(R.layout.fragment_memory_bottom_sheet, container, false)

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)

        statusSummary = view.findViewById(R.id.memoryStatusSummary)
        memoryEnabledSwitch = view.findViewById(R.id.memoryEnabledSwitch)
        memoryIncognitoSwitch = view.findViewById(R.id.memoryIncognitoSwitch)
        memorySearchInput = view.findViewById(R.id.memorySearchInput)
        memoryItemsContainer = view.findViewById(R.id.memoryItemsContainer)
        memoryExportButton = view.findViewById(R.id.memoryExportButton)
        memoryForgetAllButton = view.findViewById(R.id.memoryForgetAllButton)

        (dialog as? BottomSheetDialog)?.behavior?.apply {
            skipCollapsed = true
            state = BottomSheetBehavior.STATE_EXPANDED
        }

        val app = requireContext().applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState { it.copy(openSheet = PaxSheet.MEMORY) }

        memoryIncognitoSwitch.isChecked = FleetConfig.incognito(requireContext())
        memoryIncognitoSwitch.setOnCheckedChangeListener { _, isChecked ->
            FleetConfig.setIncognito(requireContext(), isChecked)
            updateHeaderSummary()
        }

        memoryEnabledSwitch.setOnCheckedChangeListener { _, isChecked ->
            if (suppressSwitchCallback) return@setOnCheckedChangeListener
            toggleBridgeMemory(isChecked)
        }

        view.findViewById<MaterialButton>(R.id.memoryRefreshButton).setOnClickListener {
            loadMemoryFromBridge()
        }

        memorySearchInput.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(s: Editable?) {
                currentQuery = s?.toString().orEmpty()
                renderItems()
            }
        })

        memoryExportButton.setOnClickListener {
            val exportJson = MemorySheetFormatter.buildRedactedExportJson(
                items = allItems,
                knownSecrets = collectKnownSecrets()
            )
            val clipboard = requireContext().getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            clipboard.setPrimaryClip(ClipData.newPlainText("Pax Memory Export", exportJson))
            Toast.makeText(requireContext(), "Redacted memory JSON copied", Toast.LENGTH_SHORT).show()
        }

        memoryForgetAllButton.setOnClickListener {
            AlertDialog.Builder(requireContext())
                .setTitle("Forget All Saved Memory?")
                .setMessage("Permanently delete all bridge-scoped SQLite memory records? This cannot be undone.")
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Forget All") { _, _ ->
                    forgetAllMemory()
                }
                .show()
        }

        loadMemoryFromBridge()
    }

    override fun onDestroyView() {
        val app = context?.applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState {
            if (it.openSheet == PaxSheet.MEMORY) it.copy(openSheet = PaxSheet.NONE) else it
        }
        super.onDestroyView()
    }

    private fun collectKnownSecrets(): List<String> {
        val ctx = context ?: return emptyList()
        val app = ctx.applicationContext as? HAGeminiApp
        val oauthTokens = runCatching { SecureTokenStorage(ctx).getTokens() }.getOrNull()
        return listOfNotNull(
            GeminiConfig.getApiKey(ctx)?.takeIf { it.isNotBlank() },
            FleetConfig.getBearerToken(ctx)?.takeIf { it.isNotBlank() },
            app?.fleetBearerToken?.takeIf { it.isNotBlank() },
            oauthTokens?.accessToken?.takeIf { it.isNotBlank() },
            oauthTokens?.refreshToken?.takeIf { it.isNotBlank() }
        )
    }

    private fun loadMemoryFromBridge() {
        statusSummary.text = "Loading bridge memory..."
        val app = requireContext().applicationContext as HAGeminiApp
        val clients = app.getEnabledBridgeClients().map { it.second }.ifEmpty {
            listOf(FleetBridgeClient.fromContext(requireContext()))
        }
        viewLifecycleOwner.lifecycleScope.launch {
            val perBridge = clients.map { c ->
                async { c.getMemorySettings() to c.listMemoryItems(limit = 100) }
            }.awaitAll()

            val anyEnabled = perBridge.any { it.first.getOrNull()?.enabled == true }
            if (perBridge.any { it.first.isSuccess }) {
                memoryEnabled = anyEnabled
                suppressSwitchCallback = true
                memoryEnabledSwitch.isChecked = anyEnabled
                suppressSwitchCallback = false
            }

            val merged = perBridge.flatMap { it.second.getOrDefault(emptyList()) }
                .sortedByDescending { it.createdAt }
            if (merged.isEmpty() && perBridge.all { it.second.isFailure }) {
                val err = perBridge.first().second.exceptionOrNull()
                allItems = emptyList()
                statusSummary.text = "Bridge unavailable: ${err?.message ?: "check bridge settings"}"
                renderEmptyMessage("Unable to load memory items from Fleet Bridge.")
            } else {
                allItems = merged
                updateHeaderSummary()
                renderItems()
            }
        }
    }

    private fun toggleBridgeMemory(enabled: Boolean) {
        val app = requireContext().applicationContext as HAGeminiApp
        val clients = app.getEnabledBridgeClients().map { it.second }.ifEmpty {
            listOf(FleetBridgeClient.fromContext(requireContext()))
        }
        viewLifecycleOwner.lifecycleScope.launch {
            val results = clients.map { c -> async { c.setMemoryEnabled(enabled) } }.awaitAll()
            val anyOk = results.any { it.isSuccess }
            if (anyOk) {
                memoryEnabled = enabled
                updateHeaderSummary()
                Toast.makeText(
                    requireContext(),
                    if (enabled) "Always-On Memory enabled" else "Always-On Memory paused",
                    Toast.LENGTH_SHORT
                ).show()
            } else {
                val err = results.first().exceptionOrNull()
                suppressSwitchCallback = true
                memoryEnabledSwitch.isChecked = !enabled
                suppressSwitchCallback = false
                Toast.makeText(
                    requireContext(),
                    "Failed updating memory setting: ${err?.message}",
                    Toast.LENGTH_SHORT
                ).show()
            }
        }
    }

    private fun confirmForgetItem(item: BridgeMemoryItem) {
        val preview = item.text.take(120)
        AlertDialog.Builder(requireContext())
            .setTitle("Forget Memory Item?")
            .setMessage("Delete this saved memory?\n\n\"$preview\"")
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Forget") { _, _ ->
                val app = requireContext().applicationContext as HAGeminiApp
                val client = item.bridgeId.takeIf { it.isNotBlank() }?.let { app.getBridgeClientById(it) }
                    ?: FleetBridgeClient.fromContext(requireContext())
                viewLifecycleOwner.lifecycleScope.launch {
                    client.forgetMemoryItem(item.id).onSuccess {
                        allItems = allItems.filterNot { it.id == item.id && it.bridgeId == item.bridgeId }
                        updateHeaderSummary()
                        renderItems()
                        Toast.makeText(requireContext(), "Memory item forgotten", Toast.LENGTH_SHORT).show()
                    }.onFailure { err ->
                        Toast.makeText(requireContext(), "Failed to forget: ${err.message}", Toast.LENGTH_SHORT).show()
                    }
                }
            }
            .show()
    }

    private fun forgetAllMemory() {
        val app = requireContext().applicationContext as HAGeminiApp
        val clients = app.getEnabledBridgeClients().map { it.second }.ifEmpty {
            listOf(FleetBridgeClient.fromContext(requireContext()))
        }
        viewLifecycleOwner.lifecycleScope.launch {
            val results = clients.map { c -> async { c.forgetAllMemory() } }.awaitAll()
            if (results.any { it.isSuccess }) {
                allItems = emptyList()
                updateHeaderSummary()
                renderItems()
                Toast.makeText(requireContext(), "All saved memory cleared", Toast.LENGTH_SHORT).show()
            } else {
                val err = results.first().exceptionOrNull()
                Toast.makeText(requireContext(), "Failed clearing memory: ${err?.message}", Toast.LENGTH_SHORT).show()
            }
        }
    }

    private fun updateHeaderSummary() {
        statusSummary.text = MemorySheetFormatter.formatStatusSummary(
            enabled = memoryEnabled,
            incognito = FleetConfig.incognito(requireContext()),
            count = allItems.size
        )
    }

    private fun renderEmptyMessage(message: String) {
        memoryItemsContainer.removeAllViews()
        memoryItemsContainer.addView(
            TextView(requireContext()).apply {
                text = message
                textSize = 13f
                setPadding(8, 24, 8, 24)
            }
        )
    }

    private fun renderItems() {
        val filtered = MemorySheetFormatter.filterItems(
            items = allItems,
            query = currentQuery,
            knownSecrets = collectKnownSecrets()
        )
        if (filtered.isEmpty()) {
            renderEmptyMessage(
                if (allItems.isEmpty()) "No saved memory items yet."
                else "No memory items match \"$currentQuery\"."
            )
            return
        }

        memoryItemsContainer.removeAllViews()
        val ctx = requireContext()
        for (item in filtered) {
            val card = MaterialCardView(ctx).apply {
                radius = 12f * resources.displayMetrics.density
                cardElevation = 0f
                setContentPadding(24, 18, 24, 18)
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT
                ).apply { bottomMargin = (8 * resources.displayMetrics.density).toInt() }
            }
            val row = LinearLayout(ctx).apply {
                orientation = LinearLayout.VERTICAL
            }
            val meta = TextView(ctx).apply {
                val kindLabel = item.kind.ifBlank { "memory" }
                text = "$kindLabel · ${MemorySheetFormatter.formatTimestamp(item.createdAt)}"
                textSize = 11f
            }
            val body = TextView(ctx).apply {
                text = item.text
                textSize = 13f
                setPadding(0, 6, 0, 8)
            }
            val forgetBtn = MaterialButton(ctx, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
                text = "Forget"
                isAllCaps = false
                textSize = 12f
                setOnClickListener { confirmForgetItem(item) }
            }
            row.addView(meta)
            row.addView(body)
            row.addView(forgetBtn)
            card.addView(row)
            memoryItemsContainer.addView(card)
        }
    }
}
