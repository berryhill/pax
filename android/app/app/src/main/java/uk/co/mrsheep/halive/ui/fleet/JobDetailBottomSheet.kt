package uk.co.mrsheep.halive.ui.fleet

import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.core.widget.NestedScrollView
import androidx.lifecycle.lifecycleScope
import com.google.android.material.bottomsheet.BottomSheetBehavior
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.google.android.material.bottomsheet.BottomSheetDialogFragment
import com.google.android.material.button.MaterialButton
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.control.PaxSheet
import uk.co.mrsheep.halive.core.control.PaxTab
import uk.co.mrsheep.halive.core.control.UiCommand
import uk.co.mrsheep.halive.services.bridge.BridgeJob
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient

/**
 * Agent Session / Background Job Detail Bottom Sheet (#16).
 * Streams monospace output logs while running and provides Ask Pax Status,
 * Push Update, and Cancel controls.
 */
class JobDetailBottomSheet : BottomSheetDialogFragment() {

    private lateinit var titleView: TextView
    private lateinit var metaView: TextView
    private lateinit var progressBar: ProgressBar
    private lateinit var taskView: TextView
    private lateinit var logScroll: NestedScrollView
    private lateinit var logText: TextView
    private lateinit var cancelButton: MaterialButton

    private var jobId: String = ""
    private var bridgeId: String? = null
    private var resolvedBridgeId: String? = null
    private var latestJob: BridgeJob? = null
    private var pollJob: Job? = null

    companion object {
        private const val ARG_JOB_ID = "arg_job_id"
        private const val ARG_BRIDGE_ID = "arg_bridge_id"

        fun newInstance(jobId: String, bridgeId: String? = null): JobDetailBottomSheet = JobDetailBottomSheet().apply {
            arguments = Bundle().apply {
                putString(ARG_JOB_ID, jobId)
                if (!bridgeId.isNullOrBlank()) putString(ARG_BRIDGE_ID, bridgeId)
            }
        }
    }

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View = inflater.inflate(R.layout.fragment_job_detail_bottom_sheet, container, false)

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)
        jobId = arguments?.getString(ARG_JOB_ID).orEmpty()
        bridgeId = arguments?.getString(ARG_BRIDGE_ID)
        resolvedBridgeId = bridgeId

        titleView = view.findViewById(R.id.jobDetailTitle)
        metaView = view.findViewById(R.id.jobDetailMeta)
        progressBar = view.findViewById(R.id.jobDetailProgress)
        taskView = view.findViewById(R.id.jobDetailTask)
        logScroll = view.findViewById(R.id.jobDetailLogScroll)
        logText = view.findViewById(R.id.jobDetailLogText)
        cancelButton = view.findViewById(R.id.jobCancelButton)

        (dialog as? BottomSheetDialog)?.behavior?.apply {
            skipCollapsed = true
            state = BottomSheetBehavior.STATE_EXPANDED
        }

        val app = requireContext().applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState { it.copy(openSheet = PaxSheet.JOB_DETAIL) }

        titleView.text = "Job ${jobId.take(12)}"

        view.findViewById<MaterialButton>(R.id.jobDetailRefreshButton).setOnClickListener {
            refreshOnce()
        }

        view.findViewById<MaterialButton>(R.id.jobAskPaxButton).setOnClickListener {
            val agent = latestJob?.agent ?: "fleet"
            val prompt = "Check the status of background job $jobId on $agent and summarize what's happening."
            app?.uiCommandBus?.emit(UiCommand.NavigateTab(PaxTab.VOICE))
            app?.uiCommandBus?.emit(UiCommand.SendQuickMessage(prompt))
            dismiss()
        }

        view.findViewById<MaterialButton>(R.id.jobPushUpdateButton).setOnClickListener {
            val summary = latestJob?.let {
                "Background job ${it.jobId} (${it.agent}, ${it.status}): ${it.summary ?: it.currentStep ?: it.taskPreview}"
            } ?: "Check update on job $jobId."
            app?.uiCommandBus?.emit(UiCommand.NavigateTab(PaxTab.VOICE))
            app?.uiCommandBus?.emit(UiCommand.SendQuickMessage(summary))
            Toast.makeText(requireContext(), "Pushed update to Voice", Toast.LENGTH_SHORT).show()
            dismiss()
        }

        cancelButton.setOnClickListener {
            val ctx = requireContext()
            val appRef = ctx.applicationContext as HAGeminiApp
            val client = resolvedBridgeId?.let { appRef.getBridgeClientById(it) }
                ?: FleetBridgeClient.fromContext(ctx)
            viewLifecycleOwner.lifecycleScope.launch {
                client.cancelJob(jobId).onSuccess {
                    Toast.makeText(requireContext(), "Job cancel requested", Toast.LENGTH_SHORT).show()
                    refreshOnce()
                }.onFailure { err ->
                    Toast.makeText(requireContext(), "Cancel failed: ${err.message}", Toast.LENGTH_SHORT).show()
                }
            }
        }

        startPolling()
    }

    override fun onDestroyView() {
        pollJob?.cancel()
        val app = context?.applicationContext as? HAGeminiApp
        app?.uiCommandBus?.updateState {
            if (it.openSheet == PaxSheet.JOB_DETAIL) it.copy(openSheet = PaxSheet.NONE) else it
        }
        super.onDestroyView()
    }

    private fun startPolling() {
        pollJob?.cancel()
        pollJob = viewLifecycleOwner.lifecycleScope.launch {
            while (isActive) {
                val running = refreshSuspend()
                if (!running) break
                delay(3000L)
            }
        }
    }

    private fun refreshOnce() {
        viewLifecycleOwner.lifecycleScope.launch {
            refreshSuspend()
        }
    }

    private suspend fun refreshSuspend(): Boolean {
        val ctx = context ?: return false
        val appRef = ctx.applicationContext as HAGeminiApp
        val secrets = buildList {
            GeminiConfig.getApiKey(ctx)?.takeIf { it.isNotBlank() }?.let { add(it) }
            addAll(FleetConfig.getAllBearerTokens(ctx))
        }
        val candidateClients = buildList {
            resolvedBridgeId?.let { id -> appRef.getBridgeClientById(id)?.let { add(it) } }
            if (isEmpty()) {
                addAll(appRef.getEnabledBridgeClients().map { it.second })
            }
            if (isEmpty()) {
                add(FleetBridgeClient.fromContext(ctx))
            }
        }
        var lastErr: Throwable? = null
        for (client in candidateClients) {
            val res = client.getJob(jobId)
            if (res.isSuccess) {
                val job = res.getOrThrow()
                if (job.bridgeId.isNotBlank()) resolvedBridgeId = job.bridgeId
                latestJob = job
                titleView.text = "${job.agent} · ${job.jobId.take(12)}"
                metaView.text = FleetUiFormatter.formatJobStatusBadge(job)
                taskView.text = job.taskPreview.ifBlank { job.currentStep.orEmpty() }
                val isRunning = job.status.equals("running", ignoreCase = true) ||
                    job.status.equals("queued", ignoreCase = true)
                progressBar.isIndeterminate = isRunning
                if (!isRunning) {
                    progressBar.max = 100
                    progressBar.progress = 100
                }
                cancelButton.isEnabled = isRunning
                logText.text = FleetUiFormatter.formatJobLogOutput(job, secrets)
                logScroll.post { logScroll.fullScroll(View.FOCUS_DOWN) }
                return isRunning
            }
            lastErr = res.exceptionOrNull()
        }
        metaView.text = "Unable to load job: ${lastErr?.message ?: "not found"}"
        progressBar.isIndeterminate = false
        return false
    }
}
