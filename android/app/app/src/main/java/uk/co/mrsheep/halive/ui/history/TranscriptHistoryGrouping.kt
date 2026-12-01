package uk.co.mrsheep.halive.ui.history

import uk.co.mrsheep.halive.services.transcript.PhoneSessionSummary
import java.util.Calendar

enum class HistoryFilter {
    ALL,
    STARRED,
    TOOL_CALLS,
    WITH_VISION
}

enum class DateBucket(val label: String) {
    TODAY("TODAY"),
    YESTERDAY("YESTERDAY"),
    EARLIER("EARLIER")
}

data class GroupedHistorySection(
    val bucket: DateBucket,
    val sessions: List<PhoneSessionSummary>
)

object TranscriptHistoryGrouping {

    fun filterAndGroup(
        sessions: List<PhoneSessionSummary>,
        query: String = "",
        filter: HistoryFilter = HistoryFilter.ALL,
        nowMs: Long = System.currentTimeMillis()
    ): List<GroupedHistorySection> {
        val needle = query.trim().lowercase()
        val filtered = sessions.filter { s ->
            val matchesFilter = when (filter) {
                HistoryFilter.ALL -> true
                HistoryFilter.STARRED -> s.starred
                HistoryFilter.TOOL_CALLS -> s.hasToolCalls
                HistoryFilter.WITH_VISION -> s.hasVision
            }
            val matchesQuery = needle.isEmpty() ||
                s.preview.lowercase().contains(needle) ||
                s.profileName.lowercase().contains(needle) ||
                s.sessionId.lowercase().contains(needle)
            matchesFilter && matchesQuery
        }.sortedByDescending { it.updatedAtMs }

        val todayStart = startOfDayMs(nowMs, 0)
        val yesterdayStart = startOfDayMs(nowMs, -1)

        val buckets = linkedMapOf(
            DateBucket.TODAY to mutableListOf<PhoneSessionSummary>(),
            DateBucket.YESTERDAY to mutableListOf<PhoneSessionSummary>(),
            DateBucket.EARLIER to mutableListOf<PhoneSessionSummary>()
        )

        for (session in filtered) {
            val bucket = when {
                session.updatedAtMs >= todayStart -> DateBucket.TODAY
                session.updatedAtMs >= yesterdayStart -> DateBucket.YESTERDAY
                else -> DateBucket.EARLIER
            }
            buckets[bucket]?.add(session)
        }

        return buckets.entries
            .filter { it.value.isNotEmpty() }
            .map { GroupedHistorySection(it.key, it.value) }
    }

    private fun startOfDayMs(nowMs: Long, dayOffset: Int): Long {
        val cal = Calendar.getInstance().apply {
            timeInMillis = nowMs
            set(Calendar.HOUR_OF_DAY, 0)
            set(Calendar.MINUTE, 0)
            set(Calendar.SECOND, 0)
            set(Calendar.MILLISECOND, 0)
            add(Calendar.DAY_OF_YEAR, dayOffset)
        }
        return cal.timeInMillis
    }
}
