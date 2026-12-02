package uk.co.mrsheep.halive

import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.services.geminidirect.GeminiLiveSession
import uk.co.mrsheep.halive.services.geminidirect.protocol.ClientMessage
import uk.co.mrsheep.halive.services.geminidirect.protocol.ContextWindowCompressionConfig
import uk.co.mrsheep.halive.services.geminidirect.protocol.GenerationConfig
import uk.co.mrsheep.halive.services.geminidirect.protocol.PrebuiltVoiceConfig
import uk.co.mrsheep.halive.services.geminidirect.protocol.ServerMessage
import uk.co.mrsheep.halive.services.geminidirect.protocol.SessionResumptionConfig
import uk.co.mrsheep.halive.services.geminidirect.protocol.SetupMessage
import uk.co.mrsheep.halive.services.geminidirect.protocol.SlidingWindow
import uk.co.mrsheep.halive.services.geminidirect.protocol.SpeechConfig
import uk.co.mrsheep.halive.services.geminidirect.protocol.VoiceConfig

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

    @Test
    fun speechConfigOmitsLanguageCodeForMultilingualAutoDetect() {
        val setup = ClientMessage(
            setup = SetupMessage(
                model = "models/gemini-3.1-flash-live-preview",
                generationConfig = GenerationConfig(
                    responseModalities = listOf("AUDIO"),
                    speechConfig = SpeechConfig(
                        voiceConfig = VoiceConfig(PrebuiltVoiceConfig("Aoede")),
                        languageCode = null
                    )
                )
            )
        )
        val encoded = setupJson.encodeToString(ClientMessage.serializer(), setup)
        assertTrue(encoded.contains("\"voice_name\":\"Aoede\""))
        assertFalse(encoded.contains("language_code"))
    }

    @Test
    fun disconnectClassificationAllowsReconnectOnTransientErrorsAndClearsPoisonedHandles() {
        // Generic 1007 / 1008 / 1006 / IO errors should reconnect rather than die silently
        assertFalse(GeminiLiveSession.isFatalDisconnectError(1007, "Invalid frame payload data"))
        assertFalse(GeminiLiveSession.isFatalDisconnectError(1008, "Session resumption handle expired"))
        assertFalse(GeminiLiveSession.isFatalDisconnectError(1006, "EOFException"))
        assertFalse(GeminiLiveSession.isFatalDisconnectError(-1, "SocketException: Software caused connection abort"))

        // Genuine auth / quota / billing errors are fatal and must surface failure immediately
        assertTrue(GeminiLiveSession.isFatalDisconnectError(1008, "API key not valid. Please pass a valid API key."))
        assertTrue(GeminiLiveSession.isFatalDisconnectError(1008, "Your credits are depleted"))
        assertTrue(GeminiLiveSession.isFatalDisconnectError(1008, "Quota exceeded for project"))
        assertTrue(GeminiLiveSession.isFatalDisconnectError(1008, "Unauthenticated request"))

        // Poisoned handles / 1007 / 1008 should clear the resumption handle before reconnecting
        assertTrue(GeminiLiveSession.shouldClearResumptionHandle(1007, "Invalid argument"))
        assertTrue(GeminiLiveSession.shouldClearResumptionHandle(1008, "Policy violation"))
        assertTrue(GeminiLiveSession.shouldClearResumptionHandle(1011, "Session resumption handle expired"))

        // Normal network drops should preserve the resumption handle for seamless continuation
        assertFalse(GeminiLiveSession.shouldClearResumptionHandle(1006, "Connection reset by peer"))
        assertFalse(GeminiLiveSession.shouldClearResumptionHandle(-1, "SocketTimeoutException: timeout"))
    }
}
