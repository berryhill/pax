package uk.co.mrsheep.halive

import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Request
import org.junit.Assert.*
import org.junit.Test
import uk.co.mrsheep.halive.services.mcp.verifiedFleetRequest

class FleetRequestTest {
    private val origin = "https://fleet.example".toHttpUrl()
    @Test fun authenticatedRequestsCarryPrivacyMode() {
        for (path in listOf("/mcp_server/sse", "/mcp_server/messages")) {
            val request = Request.Builder().url(origin.resolve(path)!!).build()
            val verified = verifiedFleetRequest(request, origin, "fixture", true)
            assertEquals("Bearer fixture", verified.header("Authorization"))
            assertEquals("1", verified.header("X-Fleet-Incognito"))
            assertThrows(java.io.IOException::class.java) { verifiedFleetRequest(request, origin, null, false) }
        }
    }
    @Test fun credentialsStayOnOrigin() {
        val foreign = Request.Builder().url("https://other.example").build()
        assertThrows(java.io.IOException::class.java) { verifiedFleetRequest(foreign, origin,"fixture",false) }
    }
}
