package uk.co.mrsheep.halive

import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.services.geminidirect.protocol.ClientMessage
import uk.co.mrsheep.halive.services.geminidirect.protocol.ContextWindowCompressionConfig
import uk.co.mrsheep.halive.services.geminidirect.protocol.GenerationConfig
import uk.co.mrsheep.halive.services.geminidirect.protocol.ServerMessage
import uk.co.mrsheep.halive.services.geminidirect.protocol.SessionResumptionConfig
import uk.co.mrsheep.halive.services.geminidirect.protocol.SetupMessage
import uk.co.mrsheep.halive.services.geminidirect.protocol.SlidingWindow

class ProtocolResumptionTest {

    @OptIn(ExperimentalSerializationApi::class)
    private val setupJson = Json {
        encodeDefaults = true
        explicitNulls = false
        ignoreUnknownKeys = true
    }

    @Test
    fun setupMessageSerializesResumptionAndCompressionCleanly() {
        val initial = ClientMessage(
            setup = SetupMessage(
                model = "models/gemini-3.1-flash-live-preview",
                generationConfig = GenerationConfig(responseModalities = listOf("AUDIO")),
                sessionResumption = SessionResumptionConfig(handle = null),
                contextWindowCompression = ContextWindowCompressionConfig(
                    triggerTokens = 12_000L,
                    slidingWindow = SlidingWindow(targetTokens = 6_000L)
                )
            )
        )
        val encodedInitial = setupJson.encodeToString(ClientMessage.serializer(), initial)
        assertTrue(encodedInitial.contains("\"session_resumption\":{}"))
        assertTrue(encodedInitial.contains("\"trigger_tokens\":12000"))
        assertTrue(encodedInitial.contains("\"target_tokens\":6000"))
        assertFalse(encodedInitial.contains("\"handle\":null"))

        val resumed = initial.copy(
            setup = initial.setup!!.copy(
                sessionResumption = SessionResumptionConfig(handle = "resume-tok-123")
            )
        )
        val encodedResumed = setupJson.encodeToString(ClientMessage.serializer(), resumed)
        assertTrue(encodedResumed.contains("\"session_resumption\":{\"handle\":\"resume-tok-123\"}"))
    }

    @Test
    fun serverMessageParsesSessionResumptionAndGoAway() {
        val parser = Json { ignoreUnknownKeys = true }

        val updateMsg = parser.decodeFromString(
            ServerMessage.serializer(),
            """{"sessionResumptionUpdate":{"newHandle":"h-42","resumable":true}}"""
        )
        assertTrue(updateMsg is ServerMessage.SessionResumptionUpdate)
        val upd = (updateMsg as ServerMessage.SessionResumptionUpdate).sessionResumptionUpdate
        assertEquals("h-42", upd.newHandle)
        assertEquals(true, upd.resumable)

        val goAwayMsg = parser.decodeFromString(
            ServerMessage.serializer(),
            """{"goAway":{"timeLeft":"45s"}}"""
        )
        assertTrue(goAwayMsg is ServerMessage.GoAway)
        assertEquals("45s", (goAwayMsg as ServerMessage.GoAway).goAway.timeLeft)

        val usageMsg = parser.decodeFromString(
            ServerMessage.serializer(),
            """{"usageMetadata":{"totalTokenCount":123}}"""
        )
        assertTrue(usageMsg is ServerMessage.Ignored)
    }
}
