package uk.co.mrsheep.halive.ui.fleet

import uk.co.mrsheep.halive.core.SecretRedactor
import uk.co.mrsheep.halive.services.bridge.BridgeAgent
import uk.co.mrsheep.halive.services.bridge.BridgeJob
import uk.co.mrsheep.halive.services.bridge.BridgeRoom
import uk.co.mrsheep.halive.services.bridge.BridgeRoomTurn
import kotlin.math.roundToInt

/**
 * Pure Kotlin formatting & summary helpers for the Voice Active Jobs Strip,
 * Fleet tab, Multi-Agent Voice Room card, and Job Detail bottom sheet (#16).
 */
object FleetUiFormatter {

    fun countActiveJobs(jobs: List<BridgeJob>): Int =
        jobs.count { it.status.equals("running", ignoreCase = true) || it.status.equals("queued", ignoreCase = true) }

    fun formatHomeJobsStrip(jobs: List<BridgeJob>): String? {
        if (jobs.isEmpty()) return null
        val running = jobs.filter {
            it.status.equals("running", ignoreCase = true) || it.status.equals("queued", ignoreCase = true)
        }
        return if (running.isNotEmpty()) {
            val lead = running.first()
            val extra = if (running.size > 1) " +${running.size - 1}" else ""
            val step = lead.currentStep?.takeIf { it.isNotBlank() }?.let { " · $it" } ?: ""
            "Active Jobs · ${running.size} running · ${lead.agent}$extra$step"
        } else {
            val latest = jobs.first()
            "Recent Job · ${latest.agent} (${latest.status}) · ${latest.taskPreview.take(40)}"
        }
    }

    fun formatJobStatusBadge(job: BridgeJob): String {
        val elapsed = "${job.elapsedSeconds.roundToInt()}s"
        val steps = if (job.stepsCompleted > 0) " · ${job.stepsCompleted} steps" else ""
        val host = job.bridgeName.takeIf { it.isNotBlank() }?.let { "[$it] " } ?: ""
        return "$host${job.status.uppercase()} · ${job.agent} · $elapsed$steps"
    }

    fun formatJobLogOutput(job: BridgeJob, knownSecrets: Collection<String> = emptyList()): String {
        val raw = when {
            !job.rawOutput.isNullOrBlank() -> job.rawOutput
            !job.summary.isNullOrBlank() -> job.summary
            !job.error.isNullOrBlank() -> "Error: ${job.error}"
            else -> "Waiting for streamed output from ${job.agent}..."
        }
        return SecretRedactor.redact(raw, knownSecrets)
    }

    fun formatRoomHeader(room: BridgeRoom): String {
        val members = if (room.participants.isEmpty()) "no agents joined" else room.participants.joinToString(", ")
        val title = room.topic.ifBlank { "Room ${room.roomId.take(8)}" }
        val host = room.bridgeName.takeIf { it.isNotBlank() }?.let { "[$it] " } ?: ""
        return "$host$title · ${room.status.uppercase()} · $members"
    }

    fun formatRoomTurnLine(turn: BridgeRoomTurn, knownSecrets: Collection<String> = emptyList()): String {
        val to = turn.addressee?.takeIf { it.isNotBlank() }?.let { " → $it" } ?: ""
        return "#${turn.seq} ${turn.speaker}$to: ${SecretRedactor.redact(turn.text, knownSecrets)}"
    }

    fun formatAgentRosterLine(agent: BridgeAgent): String {
        val state = when {
            !agent.available -> "OFFLINE"
            agent.busy -> "BUSY"
            else -> "ONLINE"
        }
        val kind = agent.kind.ifBlank { "agent" }
        val host = agent.bridgeName.takeIf { it.isNotBlank() }?.let { " @ $it" } ?: ""
        return "${agent.name} [$state · $kind$host]"
    }
}
