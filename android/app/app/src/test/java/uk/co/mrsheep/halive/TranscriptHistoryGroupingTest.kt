package uk.co.mrsheep.halive

import org.junit.Assert.assertEquals
import org.junit.Test
import uk.co.mrsheep.halive.services.transcript.PhoneSessionSummary
import uk.co.mrsheep.halive.ui.history.DateBucket
import uk.co.mrsheep.halive.ui.history.HistoryFilter
import uk.co.mrsheep.halive.ui.history.TranscriptHistoryGrouping
import java.util.Calendar

class TranscriptHistoryGroupingTest {

    private fun sampleSessions(nowMs: Long): List<PhoneSessionSummary> {
        val oneDayMs = 24L * 60L * 60L * 1000L
        return listOf(
            PhoneSessionSummary(
                sessionId = "s-today",
                profileName = "Pax",
                startedAtMs = nowMs - 60_000L,
                updatedAtMs = nowMs - 30_000L,
                turnCount = 6,
                preview = "Checking build pipeline status and camera view",
                starred = true,
                hasToolCalls = true,
                hasVision = true
            ),
            PhoneSessionSummary(
                sessionId = "s-yesterday",
                profileName = "Architect",
                startedAtMs = nowMs - oneDayMs,
                updatedAtMs = nowMs - oneDayMs,
                turnCount = 4,
                preview = "Reviewing Pax v3 mobile design",
                starred = false,
                hasToolCalls = true,
                hasVision = false
            ),
            PhoneSessionSummary(
                sessionId = "s-older",
                profileName = "Pax",
                startedAtMs = nowMs - (4 * oneDayMs),
                updatedAtMs = nowMs - (4 * oneDayMs),
                turnCount = 2,
                preview = "Weather check",
                starred = false,
                hasToolCalls = false,
                hasVision = false
            )
        )
    }

    @Test
    fun groupsIntoTodayYesterdayAndEarlier() {
        val cal = Calendar.getInstance().apply {
            set(Calendar.HOUR_OF_DAY, 15)
            set(Calendar.MINUTE, 0)
            set(Calendar.SECOND, 0)
            set(Calendar.MILLISECOND, 0)
        }
        val nowMs = cal.timeInMillis
        val grouped = TranscriptHistoryGrouping.filterAndGroup(sampleSessions(nowMs), nowMs = nowMs)
        assertEquals(listOf(DateBucket.TODAY, DateBucket.YESTERDAY, DateBucket.EARLIER), grouped.map { it.bucket })
    }

    @Test
    fun filtersByStarredToolCallsVisionAndQuery() {
        val nowMs = System.currentTimeMillis()
        val sessions = sampleSessions(nowMs)

        val starred = TranscriptHistoryGrouping.filterAndGroup(sessions, filter = HistoryFilter.STARRED, nowMs = nowMs)
        assertEquals(1, starred.sumOf { it.sessions.size })
        assertEquals("s-today", starred.first().sessions.first().sessionId)

        val toolCalls = TranscriptHistoryGrouping.filterAndGroup(sessions, filter = HistoryFilter.TOOL_CALLS, nowMs = nowMs)
        assertEquals(2, toolCalls.sumOf { it.sessions.size })

        val vision = TranscriptHistoryGrouping.filterAndGroup(sessions, filter = HistoryFilter.WITH_VISION, nowMs = nowMs)
        assertEquals(1, vision.sumOf { it.sessions.size })

        val query = TranscriptHistoryGrouping.filterAndGroup(sessions, query = "mobile design", nowMs = nowMs)
        assertEquals(1, query.sumOf { it.sessions.size })
        assertEquals("s-yesterday", query.first().sessions.first().sessionId)
    }
}
