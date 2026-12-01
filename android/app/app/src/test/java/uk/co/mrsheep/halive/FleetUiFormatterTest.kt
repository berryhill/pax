package uk.co.mrsheep.halive

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.services.bridge.BridgeAgent
import uk.co.mrsheep.halive.services.bridge.BridgeJob
import uk.co.mrsheep.halive.services.bridge.BridgeRoom
import uk.co.mrsheep.halive.services.bridge.BridgeRoomTurn
import uk.co.mrsheep.halive.ui.fleet.FleetUiFormatter

class FleetUiFormatterTest {

    @Test
    fun formatsHomeJobsStripAndActiveCount() {
        assertNull(FleetUiFormatter.formatHomeJobsStrip(emptyList()))
        assertEquals(0, FleetUiFormatter.countActiveJobs(emptyList()))

        val running = BridgeJob(
            jobId = "j1",
            agent = "agy",
            status = "running",
            elapsedSeconds = 12.4,
            taskPreview = "Fix unit tests",
            currentStep = "Running pytest",
            stepsCompleted = 3
        )
        val completed = BridgeJob(
            jobId = "j2",
            agent = "hermes",
            status = "completed",
            elapsedSeconds = 8.0,
            taskPreview = "Audit issues",
            summary = "All clear"
        )

        assertEquals(1, FleetUiFormatter.countActiveJobs(listOf(running, completed)))
        val strip = FleetUiFormatter.formatHomeJobsStrip(listOf(running, completed))!!
        assertTrue(strip.contains("1 running"))
        assertTrue(strip.contains("agy"))
        assertTrue(strip.contains("Running pytest"))

        val completedStrip = FleetUiFormatter.formatHomeJobsStrip(listOf(completed))!!
        assertTrue(completedStrip.contains("Recent Job"))
        assertTrue(completedStrip.contains("hermes"))
    }

    @Test
    fun redactsSecretsInStreamedJobLogsAndRoomTurns() {
        val secret = "fleet-secret-bearer-token-abc"
        val job = BridgeJob(
            jobId = "j1",
            agent = "agy",
            status = "running",
            rawOutput = "Authorization: Bearer $secret\nDone."
        )
        val safeLog = FleetUiFormatter.formatJobLogOutput(job, listOf(secret))
        assertFalse(safeLog.contains(secret))
        assertTrue(safeLog.contains("[REDACTED]"))

        val room = BridgeRoom(
            roomId = "room_1",
            topic = "Architecture Review",
            status = "active",
            participants = listOf("hermes", "agy"),
            turnCount = 2
        )
        assertTrue(FleetUiFormatter.formatRoomHeader(room).contains("hermes, agy"))

        val turn = BridgeRoomTurn(
            roomId = "room_1",
            seq = 2,
            speaker = "agy",
            text = "Checked token=$secret",
            addressee = "user"
        )
        val line = FleetUiFormatter.formatRoomTurnLine(turn, listOf(secret))
        assertFalse(line.contains(secret))
        assertTrue(line.contains("#2 agy → user"))
        assertTrue(line.contains("[REDACTED]"))

        val agentLine = FleetUiFormatter.formatAgentRosterLine(
            BridgeAgent(name = "agy", kind = "local", available = true, busy = true)
        )
        assertEquals("agy [BUSY · local]", agentLine)
    }
}
