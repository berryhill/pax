package uk.co.mrsheep.halive

import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Request
import org.junit.Assert.*
import org.junit.Test
import uk.co.mrsheep.halive.services.mcp.FleetUpdateNotification
import uk.co.mrsheep.halive.services.mcp.verifiedFleetRequest

class FleetRequestTest {
    private val origin = "https://fleet.example".toHttpUrl()
    private val loopbackOrigin = "http://127.0.0.1:8765".toHttpUrl()

    @Test fun authenticatedRequestsCarryPrivacyMode() {
        for (path in listOf("/mcp_server/sse", "/mcp_server/messages", "/api/v1/context/turns")) {
            val request = Request.Builder().url(origin.resolve(path)!!).build()
            val verified = verifiedFleetRequest(request, origin, "fixture", true)
            assertEquals("Bearer fixture", verified.header("Authorization"))
            assertEquals("1", verified.header("X-Fleet-Incognito"))
            assertThrows(java.io.IOException::class.java) { verifiedFleetRequest(request, origin, null, false) }
        }
    }

    @Test fun loopbackAllowsMissingTokenWhileEnforcingOrigin() {
        for (path in listOf("/mcp_server/sse", "/api/v1/memory/settings", "/api/v1/context/turns")) {
            val request = Request.Builder().url(loopbackOrigin.resolve(path)!!).build()
            val verified = verifiedFleetRequest(request, loopbackOrigin, null, false)
            assertNull(verified.header("Authorization"))
            assertEquals("0", verified.header("X-Fleet-Incognito"))
        }
        val foreign = Request.Builder().url("http://192.168.1.50:8765/api/v1/memory/settings").build()
        assertThrows(java.io.IOException::class.java) {
            verifiedFleetRequest(foreign, loopbackOrigin, null, false)
        }
    }

    @Test fun credentialsStayOnOrigin() {
        val foreign = Request.Builder().url("https://other.example").build()
        assertThrows(java.io.IOException::class.java) { verifiedFleetRequest(foreign, origin, "fixture", false) }
    }

    @Test fun fleetUpdateNotificationPreservesSessionMetadata() {
        val rich = FleetUpdateNotification(
            jobId = "job-123",
            handle = "S4",
            agent = "agy",
            status = "completed",
            title = "Fix session tracking",
            branch = "pax/s4-fix",
            conversationId = "conv-abc",
            summary = "Update from agy: tests passed."
        )
        assertEquals(
            "[Fleet update | S4 | agy | completed]: Update from agy: tests passed.",
            rich.formatForVoice()
        )

        val minimal = FleetUpdateNotification(
            jobId = null,
            handle = null,
            agent = null,
            status = null,
            title = null,
            branch = null,
            conversationId = null,
            summary = "Plain update."
        )
        assertEquals("[Fleet update]: Plain update.", minimal.formatForVoice())
    }
}
