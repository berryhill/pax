package uk.co.mrsheep.halive.ui.fleet

import android.content.Context
import android.content.Intent
import android.view.Gravity
import android.view.View
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.fragment.app.FragmentManager
import com.google.android.material.button.MaterialButton
import com.google.android.material.card.MaterialCardView
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.control.PaxSheet
import uk.co.mrsheep.halive.core.control.PaxTab
import uk.co.mrsheep.halive.core.control.UiCommand
import uk.co.mrsheep.halive.services.bridge.BridgeAgent
import uk.co.mrsheep.halive.services.bridge.BridgeJob
import uk.co.mrsheep.halive.services.bridge.BridgeRoom
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient
import uk.co.mrsheep.halive.ui.SettingsActivity

/**
 * Modular renderer for the Pax v3 Fleet tab (#16):
 * 1. Jobs list + "+ Dispatch" dialog with Inspect, Push Update, Cancel, and Read in Voice actions
 * 2. Multi-Agent Voice Room cards (#7) with live turn feed, Interrupt, and text turn input
 * 3. Fleet Roster & Skills Inspector shortcut
 */
class FleetTabRenderer(
    private val context: Context,
    private val scope: CoroutineScope,
    private val fragmentManager: FragmentManager,
    private val onJobsLoaded: (List<BridgeJob>) -> Unit,
    private val onSendToVoice: (String) -> Unit,
    private val onOpenSettings: () -> Unit
) {

    private var cachedAgents: List<BridgeAgent> = emptyList()

    fun render(container: LinearLayout) {
        container.removeAllViews()
        val app = context.applicationContext as HAGeminiApp
        val bridgeUrl = FleetConfig.getBaseUrl(context) ?: app.fleetBaseUrl

        // Header row with Refresh & + Dispatch
        val headerRow = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(4, 4, 4, 10)
        }
        headerRow.addView(TextView(context).apply {
            text = "Fleet & Multi-Agent Rooms"
            textSize = 18f
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        })
        headerRow.addView(MaterialButton(context, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
            text = "+ Dispatch"
            isAllCaps = false
            textSize = 12f
            setOnClickListener { showDispatchDialog(container) }
        })
        headerRow.addView(MaterialButton(context, null, com.google.android.material.R.attr.borderlessButtonStyle).apply {
            text = "Refresh"
            isAllCaps = false
            textSize = 12f
            setOnClickListener { render(container) }
        })
        container.addView(headerRow)

        container.addView(TextView(context).apply {
            text = "Bridge: ${bridgeUrl ?: "Not configured"} (${FleetConfig.getActiveProfile(context).name})"
            textSize = 12f
            setPadding(4, 0, 4, 12)
        })

        if (bridgeUrl.isNullOrBlank()) {
            container.addView(MaterialButton(context).apply {
                text = "Configure Bridge Endpoint"
                isAllCaps = false
                setOnClickListener { onOpenSettings() }
            })
            return
        }

        val statusLine = TextView(context).apply {
            text = "Loading fleet jobs, rooms, and agents..."
            textSize = 13f
            setPadding(4, 8, 4, 8)
        }
        container.addView(statusLine)

        val client = FleetBridgeClient.fromContext(context)
        val secrets = listOfNotNull(
            GeminiConfig.getApiKey(context)?.takeIf { it.isNotBlank() },
            FleetConfig.getBearerToken(context)?.takeIf { it.isNotBlank() }
        )

        scope.launch {
            val jobsRes = client.listJobs()
            val roomsRes = client.listRooms()
            val agentsRes = client.listAgents()

            container.removeView(statusLine)

            if (jobsRes.isFailure && roomsRes.isFailure && agentsRes.isFailure) {
                container.addView(TextView(context).apply {
                    text = "Bridge offline or auth failed: ${jobsRes.exceptionOrNull()?.message ?: "check bridge settings"}"
                    textSize = 13f
                    setPadding(4, 8, 4, 10)
                })
                container.addView(MaterialButton(context).apply {
                    text = "Retry Connection"
                    isAllCaps = false
                    setOnClickListener { render(container) }
                })
                container.addView(MaterialButton(context, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
                    text = "Bridge Settings"
                    isAllCaps = false
                    setOnClickListener { onOpenSettings() }
                })
                return@launch
            }

            val jobs = jobsRes.getOrDefault(emptyList())
            val rooms = roomsRes.getOrDefault(emptyList())
            val agents = agentsRes.getOrDefault(emptyList())
            cachedAgents = agents
            onJobsLoaded(jobs)

            // Section 1: Background Jobs
            addSectionHeader(container, "Background Jobs (${jobs.size})")
            if (jobs.isEmpty()) {
                addSubtleText(container, "No active or recent jobs. Tap + Dispatch to start one.")
            } else {
                for (job in jobs.take(12)) {
                    container.addView(buildJobCard(job, client, container))
                }
            }

            // Section 2: Multi-Agent Voice Rooms (#7)
            addSectionHeader(container, "Multi-Agent Voice Rooms (${rooms.size})")
            if (rooms.isEmpty()) {
                addSubtleText(container, "No active multi-agent voice rooms.")
            } else {
                for (room in rooms.take(5)) {
                    container.addView(buildRoomCard(room, client, secrets, container))
                }
            }

            // Section 3: Fleet Roster & Skills
            addSectionHeader(container, "Fleet Roster (${agents.size}) & Skills")
            if (agents.isEmpty()) {
                addSubtleText(container, "No agents reported by bridge.")
            } else {
                for (agent in agents) {
                    val desc = agent.description.takeIf { it.isNotBlank() }?.let { "\n$it" } ?: ""
                    addSubtleText(container, "• ${FleetUiFormatter.formatAgentRosterLine(agent)}$desc")
                }
            }

            container.addView(MaterialButton(context, null, com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
                text = "Open Skills Inspector"
                isAllCaps = false
                setOnClickListener {
                    app.uiCommandBus.emit(UiCommand.OpenSheet(PaxSheet.SKILLS_INSPECTOR))
                }
            })
        }
    }

    private fun buildJobCard(job: BridgeJob, client: FleetBridgeClient, root: LinearLayout): View {
        val card = makeCard()
        val body = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        body.addView(TextView(context).apply {
            text = FleetUiFormatter.formatJobStatusBadge(job)
            textSize = 12f
        })
        body.addView(TextView(context).apply {
            text = job.taskPreview.ifBlank { job.summary ?: job.jobId }
            textSize = 14f
            setPadding(0, 4, 0, 8)
        })

        val actions = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL }
        actions.addView(smallBtn("Inspect") {
            JobDetailBottomSheet.newInstance(job.jobId).show(fragmentManager, "JobDetailBottomSheet")
        })
        actions.addView(smallBtn("Push Update") {
            val msg = "Update on job ${job.jobId} (${job.agent}, ${job.status}): ${job.summary ?: job.currentStep ?: job.taskPreview}"
            onSendToVoice(msg)
        })
        val isRunning = job.status.equals("running", ignoreCase = true) || job.status.equals("queued", ignoreCase = true)
        if (isRunning) {
            actions.addView(smallBtn("Cancel") {
                scope.launch {
                    client.cancelJob(job.jobId).onSuccess {
                        Toast.makeText(context, "Cancel requested for ${job.agent}", Toast.LENGTH_SHORT).show()
                        render(root)
                    }.onFailure { err ->
                        Toast.makeText(context, "Cancel failed: ${err.message}", Toast.LENGTH_SHORT).show()
                    }
                }
            })
        } else {
            actions.addView(smallBtn("Read in Voice") {
                val summary = job.summary ?: job.rawOutput?.take(300) ?: job.error ?: "Job finished with status ${job.status}"
                onSendToVoice("Please read this completed job result aloud from ${job.agent}: $summary")
            })
        }
        body.addView(actions)
        card.addView(body)
        return card
    }

    private fun buildRoomCard(
        room: BridgeRoom,
        client: FleetBridgeClient,
        secrets: List<String>,
        root: LinearLayout
    ): View {
        val card = makeCard()
        val body = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        body.addView(TextView(context).apply {
            text = FleetUiFormatter.formatRoomHeader(room)
            textSize = 13f
        })

        val turnsView = TextView(context).apply {
            text = "Loading room turns..."
            textSize = 12f
            setPadding(0, 6, 0, 8)
        }
        body.addView(turnsView)

        scope.launch {
            client.getRoomTurns(room.roomId).onSuccess { turns ->
                turnsView.text = if (turns.isEmpty()) {
                    "No turns yet."
                } else {
                    turns.takeLast(6).joinToString("\n") { FleetUiFormatter.formatRoomTurnLine(it, secrets) }
                }
            }.onFailure { err ->
                turnsView.text = "Could not load turns: ${err.message}"
            }
        }

        val inputRow = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val turnInput = EditText(context).apply {
            hint = "Send text turn to room..."
            setSingleLine(true)
            textSize = 13f
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val sendBtn = smallBtn("Send") {
            val txt = turnInput.text?.toString()?.trim().orEmpty()
            if (txt.isBlank()) return@smallBtn
            scope.launch {
                client.sendRoomTurn(room.roomId, txt).onSuccess {
                    turnInput.setText("")
                    Toast.makeText(context, "Sent turn to room", Toast.LENGTH_SHORT).show()
                    render(root)
                }.onFailure { err ->
                    Toast.makeText(context, "Failed sending turn: ${err.message}", Toast.LENGTH_SHORT).show()
                }
            }
        }
        val interruptBtn = smallBtn("Interrupt") {
            scope.launch {
                client.interruptRoom(room.roomId).onSuccess {
                    Toast.makeText(context, "Interrupted room ${room.roomId.take(8)}", Toast.LENGTH_SHORT).show()
                    render(root)
                }.onFailure { err ->
                    Toast.makeText(context, "Interrupt failed: ${err.message}", Toast.LENGTH_SHORT).show()
                }
            }
        }
        inputRow.addView(turnInput)
        inputRow.addView(sendBtn)
        inputRow.addView(interruptBtn)
        body.addView(inputRow)

        card.addView(body)
        return card
    }

    private fun showDispatchDialog(root: LinearLayout) {
        val layout = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(40, 24, 40, 12)
        }
        val defaultAgent = cachedAgents.firstOrNull { it.available && !it.gatewayOnly }?.name ?: "hermes"
        val agentInput = EditText(context).apply {
            hint = "Agent name (e.g. hermes, agy)"
            setText(defaultAgent)
            setSingleLine(true)
        }
        val promptInput = EditText(context).apply {
            hint = "Task prompt for the agent..."
            minLines = 3
        }
        layout.addView(agentInput)
        layout.addView(promptInput)

        AlertDialog.Builder(context)
            .setTitle("Dispatch Fleet Job")
            .setView(layout)
            .setNegativeButton("Cancel", null)
            .setPositiveButton("Dispatch") { _, _ ->
                val agent = agentInput.text?.toString()?.trim().orEmpty().ifBlank { "hermes" }
                val prompt = promptInput.text?.toString()?.trim().orEmpty()
                if (prompt.isBlank()) {
                    Toast.makeText(context, "Enter a task prompt", Toast.LENGTH_SHORT).show()
                    return@setPositiveButton
                }
                val client = FleetBridgeClient.fromContext(context)
                scope.launch {
                    client.dispatchJob(agent, prompt).onSuccess { job ->
                        Toast.makeText(context, "Dispatched to $agent (${job.jobId.take(8)})", Toast.LENGTH_SHORT).show()
                        render(root)
                    }.onFailure { err ->
                        Toast.makeText(context, "Dispatch failed: ${err.message}", Toast.LENGTH_SHORT).show()
                    }
                }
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

    private fun addSectionHeader(container: LinearLayout, title: String) {
        container.addView(TextView(context).apply {
            text = title
            textSize = 15f
            setPadding(4, 14, 4, 6)
        })
    }

    private fun addSubtleText(container: LinearLayout, textValue: String) {
        container.addView(TextView(context).apply {
            text = textValue
            textSize = 12f
            setPadding(4, 4, 4, 6)
        })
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
