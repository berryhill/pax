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
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.core.widget.NestedScrollView
import androidx.lifecycle.lifecycleScope
import com.google.android.material.bottomsheet.BottomSheetBehavior
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.google.android.material.bottomsheet.BottomSheetDialogFragment
import com.google.android.material.chip.ChipGroup
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.SecureTokenStorage
import uk.co.mrsheep.halive.core.control.PaxSheet

class DebugLogsBottomSheet : BottomSheetDialogFragment() {

    private lateinit var debugLogText: TextView
    private lateinit var debugLogScrollView: NestedScrollView
    private lateinit var debugLogSearchInput: EditText
    private lateinit var debugLogFilterGroup: ChipGroup

    private var latestLogs: List<LogEntry> = emptyList()
    private var currentQuery: String = ""
    private var currentFilter: DebugLogFilter = DebugLogFilter.ALL

    companion object {
        fun newInstance(): DebugLogsBottomSheet {
            return DebugLogsBottomSheet()
        }
    }

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View? {
        return inflater.inflate(R.layout.fragment_debug_logs_bottom_sheet, container, false)
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)

        debugLogText = view.findViewById(R.id.debugLogText)
        debugLogScrollView = view.findViewById(R.id.debugLogScrollView)
        debugLogSearchInput = view.findViewById(R.id.debugLogSearchInput)
        debugLogFilterGroup = view.findViewById(R.id.debugLogFilterGroup)

        (dialog as? BottomSheetDialog)?.behavior?.apply {
            skipCollapsed = true
            state = BottomSheetBehavior.STATE_EXPANDED
        }

        debugLogSearchInput.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(s: Editable?) {
                currentQuery = s?.toString().orEmpty()
                renderFilteredLogs(scrollToBottom = false)
            }
        })

        debugLogFilterGroup.setOnCheckedStateChangeListener { _, checkedIds ->
            currentFilter = when (checkedIds.firstOrNull()) {
                R.id.filterSuccessChip -> DebugLogFilter.SUCCESS
                R.id.filterFailedChip -> DebugLogFilter.FAILED
                else -> DebugLogFilter.ALL
            }
            renderFilteredLogs(scrollToBottom = false)
        }

        view.findViewById<Button>(R.id.copyAllButton).setOnClickListener {
            val redactedText = DebugLogFormatter.formatAndFilter(
                logs = latestLogs,
                query = currentQuery,
                filter = currentFilter,
                knownSecrets = collectKnownSecrets()
            )
            val clipboard = requireContext().getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            clipboard.setPrimaryClip(ClipData.newPlainText("Debug Logs", redactedText))
            Toast.makeText(requireContext(), "Redacted logs copied to clipboard", Toast.LENGTH_SHORT).show()
        }

        val app = requireContext().applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState { it.copy(openSheet = PaxSheet.DEBUG_LOGS) }

        val viewModel = (requireActivity() as MainActivity).provideViewModel()

        viewLifecycleOwner.lifecycleScope.launch {
            viewModel.toolLogs.collect { logs ->
                latestLogs = logs
                renderFilteredLogs(scrollToBottom = true)
            }
        }
    }

    override fun onDestroyView() {
        val app = context?.applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState {
            if (it.openSheet == PaxSheet.DEBUG_LOGS) it.copy(openSheet = PaxSheet.NONE) else it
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

    private fun renderFilteredLogs(scrollToBottom: Boolean) {
        debugLogText.text = DebugLogFormatter.formatAndFilter(
            logs = latestLogs,
            query = currentQuery,
            filter = currentFilter,
            knownSecrets = collectKnownSecrets()
        )
        if (scrollToBottom && latestLogs.isNotEmpty()) {
            debugLogScrollView.post {
                debugLogScrollView.fullScroll(View.FOCUS_DOWN)
            }
        }
    }
}
