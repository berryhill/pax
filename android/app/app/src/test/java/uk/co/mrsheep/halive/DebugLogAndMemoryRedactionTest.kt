package uk.co.mrsheep.halive

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryItem
import uk.co.mrsheep.halive.ui.DebugLogFilter
import uk.co.mrsheep.halive.ui.DebugLogFormatter
import uk.co.mrsheep.halive.ui.MemorySheetFormatter

class DebugLogAndMemoryRedactionTest {

    @Test
    fun debugLogFormatterRedactsGeminiApiKeysOAuthAndBearerTokens() {
        val fakeGeminiKey = "AIzaSyFakeKey1234567890abcdef"
        val fakeOAuthToken = "ya29.a0FakeOAuthAccessTokenValue98765"
        val fakeBearerToken = "super-secret-fleet-bearer-token-42"

        val logs = listOf(
            LogEntry(
                timestamp = "12:00:01",
                toolName = "dispatch_agent",
                parameters = """{"api_key":"$fakeGeminiKey","auth":"Bearer $fakeBearerToken"}""",
                success = true,
                result = "oauth_token=$fakeOAuthToken ok"
            ),
            LogEntry(
                timestamp = "12:00:05",
                toolName = "set_media_volume",
                parameters = """{"percent":50}""",
                success = false,
                result = "STREAM_MUSIC stuck at 25/25"
            )
        )

        val formattedAll = DebugLogFormatter.formatAndFilter(
            logs = logs,
            query = "",
            filter = DebugLogFilter.ALL,
            knownSecrets = listOf(fakeGeminiKey, fakeOAuthToken, fakeBearerToken)
        )

        assertFalse(formattedAll.contains(fakeGeminiKey))
        assertFalse(formattedAll.contains(fakeOAuthToken))
        assertFalse(formattedAll.contains(fakeBearerToken))
        assertTrue(formattedAll.contains("[REDACTED]"))
        assertTrue(formattedAll.contains("dispatch_agent"))
        assertTrue(formattedAll.contains("set_media_volume"))

        val failedOnly = DebugLogFormatter.formatAndFilter(
            logs = logs,
            filter = DebugLogFilter.FAILED,
            knownSecrets = listOf(fakeGeminiKey, fakeOAuthToken, fakeBearerToken)
        )
        assertFalse(failedOnly.contains("dispatch_agent"))
        assertTrue(failedOnly.contains("set_media_volume"))

        val queryFiltered = DebugLogFormatter.formatAndFilter(
            logs = logs,
            query = "25/25",
            filter = DebugLogFilter.ALL
        )
        assertTrue(queryFiltered.contains("set_media_volume"))
        assertFalse(queryFiltered.contains("dispatch_agent"))
    }

    @Test
    fun memorySheetFormatterFiltersRedactsAndBuildsSafeExportJson() {
        val fakeBearer = "fleet-bearer-secret-999"
        val fakeKey = "AIzaSyMemoryLeakTest1234567890"
        val items = listOf(
            BridgeMemoryItem(
                id = "m1",
                sessionId = "s1",
                kind = "fact",
                text = "User prefers dark theme; token=$fakeBearer",
                createdAt = 1764590000.0
            ),
            BridgeMemoryItem(
                id = "m2",
                sessionId = "s2",
                kind = "summary",
                text = "Key was $fakeKey during test",
                createdAt = 1764590100.0
            )
        )

        val filtered = MemorySheetFormatter.filterItems(
            items = items,
            query = "dark theme",
            knownSecrets = listOf(fakeBearer, fakeKey)
        )
        assertEquals(1, filtered.size)
        assertFalse(filtered[0].text.contains(fakeBearer))
        assertTrue(filtered[0].text.contains("[REDACTED]"))

        val exportJson = MemorySheetFormatter.buildRedactedExportJson(
            items = items,
            knownSecrets = listOf(fakeBearer, fakeKey)
        )
        assertFalse(exportJson.contains(fakeBearer))
        assertFalse(exportJson.contains(fakeKey))
        assertTrue(exportJson.contains("[REDACTED]"))
        assertTrue(exportJson.contains("\"ttl_days\":30"))

        val summary = MemorySheetFormatter.formatStatusSummary(enabled = true, incognito = false, count = 2)
        assertTrue(summary.contains("Always-On Memory active"))
        assertTrue(summary.contains("2 items"))
        assertTrue(summary.contains("30-day TTL"))
    }
}
