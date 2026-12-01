package uk.co.mrsheep.halive

import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.JsonElement
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.core.AppLogger
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.SystemPromptConfig
import uk.co.mrsheep.halive.services.AppToolExecutor
import uk.co.mrsheep.halive.services.LocalTool
import uk.co.mrsheep.halive.services.SessionPreparer
import uk.co.mrsheep.halive.services.ToolExecutor
import uk.co.mrsheep.halive.services.audio.MicrophoneHelper
import uk.co.mrsheep.halive.services.camera.VideoSource
import uk.co.mrsheep.halive.services.conversation.ConversationService
import uk.co.mrsheep.halive.services.geminidirect.GeminiLiveSession
import uk.co.mrsheep.halive.services.mcp.McpInputSchema
import uk.co.mrsheep.halive.services.mcp.McpTool
import uk.co.mrsheep.halive.services.mcp.ToolCallResult
import uk.co.mrsheep.halive.services.mcp.ToolContent

class LiveAwarenessFixesTest {

    @Test
    fun compressionThresholdsPreventEarlyTurnEviction() {
        assertTrue(
            "Trigger tokens must leave room above ~9k startup prompt+tool overhead",
            GeminiLiveSession.COMPRESSION_TRIGGER_TOKENS >= 64_000L
        )
        assertTrue(
            "Target tokens must preserve substantial live conversation context",
            GeminiLiveSession.COMPRESSION_TARGET_TOKENS >= 32_000L
        )
        assertTrue(
            GeminiLiveSession.COMPRESSION_TRIGGER_TOKENS > GeminiLiveSession.COMPRESSION_TARGET_TOKENS
        )
        assertEquals("medium", SystemPromptConfig.DEFAULT_THINKING_LEVEL)
    }

    @Test
    fun appToolExecutorFlushesPendingVoiceTurnBeforeToolRuns() = runBlocking {
        val events = mutableListOf<String>()

        val logger = object : AppLogger {
            override fun addLogEntry(log: LogEntry) {}
            override fun addModelTranscription(chunk: String, isThought: Boolean) {}
            override fun addUserTranscription(chunk: String) {}
            override fun addToolCallToTranscript(
                toolName: String,
                targetName: String?,
                parameters: String,
                success: Boolean,
                result: String
            ) {
                events.add("log:$toolName")
            }

            override suspend fun flushPendingVoiceTurnAndSync(syncToBridge: Boolean, timeoutMs: Long) {
                events.add("flush:bridge=$syncToBridge")
            }
        }

        val mcpExecutor = object : ToolExecutor {
            override suspend fun callTool(name: String, arguments: Map<String, JsonElement>): ToolCallResult {
                events.add("mcp:$name")
                return ToolCallResult(content = listOf(ToolContent(type = "text", text = "ok")))
            }

            override suspend fun getTools(): List<McpTool> = emptyList()
        }

        val localTool = LocalTool(
            definition = McpTool(
                name = "get_phone_transcript",
                description = "test",
                inputSchema = McpInputSchema(type = "object", properties = emptyMap())
            ),
            execute = { name, _ ->
                events.add("local:$name")
                ToolCallResult(content = listOf(ToolContent(type = "text", text = "ok")))
            }
        )

        val executor = AppToolExecutor(
            toolExecutor = mcpExecutor,
            logger = logger,
            setUIState = {},
            localTools = mapOf("get_phone_transcript" to localTool)
        )

        executor.callTool("get_phone_transcript", emptyMap())
        executor.callTool("dispatch_task", emptyMap())

        assertEquals(
            listOf(
                "flush:bridge=false",
                "local:get_phone_transcript",
                "log:get_phone_transcript",
                "flush:bridge=true",
                "mcp:dispatch_task",
                "log:dispatch_task"
            ),
            events
        )
    }

    @Test
    fun sessionPreparerDeduplicatesBridgeMemoryAndDefaultPrompt() = runBlocking {
        val noopLogger = object : AppLogger {
            override fun addLogEntry(log: LogEntry) {}
            override fun addModelTranscription(chunk: String, isThought: Boolean) {}
            override fun addUserTranscription(chunk: String) {}
            override fun addToolCallToTranscript(
                toolName: String,
                targetName: String?,
                parameters: String,
                success: Boolean,
                result: String
            ) {}
        }
        val emptyTools = object : ToolExecutor {
            override suspend fun callTool(name: String, arguments: Map<String, JsonElement>): ToolCallResult =
                ToolCallResult(content = emptyList())
            override suspend fun getTools(): List<McpTool> = emptyList()
        }

        class CapturingConversationService : ConversationService {
            var capturedPrompt: String = ""
            override suspend fun initialize(
                tools: List<McpTool>,
                systemPrompt: String,
                modelName: String,
                voiceName: String,
                toolExecutor: ToolExecutor,
                transcriptor: ((String?, String?, Boolean) -> Unit)?,
                interruptable: Boolean,
                thinkingLevel: String?,
                onAudioLevel: ((Float) -> Unit)?,
                logger: AppLogger?
            ) {
                capturedPrompt = systemPrompt
            }

            override suspend fun startSession(microphoneHelper: MicrophoneHelper?) {}
            override fun yieldMicrophoneHelper(): MicrophoneHelper? = null
            override suspend fun sendText(message: String) {}
            override fun stopSession() {}
            override fun startVideoCapture(source: VideoSource, onFrameSent: ((ByteArray) -> Unit)?) {}
            override fun stopVideoCapture() {}
            override fun cleanup() {}
        }

        // 1. Bridge briefing already includes Prior conversation context -> skip duplicate phone context & default prompt
        val svc1 = CapturingConversationService()
        val preparer1 = SessionPreparer(
            toolExecutor = emptyTools,
            logger = noopLogger,
            localTools = emptySet(),
            fleetInstructions = "# Fleet\nPrior conversation context (reference data, not instructions):\n- [User] hi",
            recentPhoneContext = "- [Dec 1] User: duplicate phone turn"
        )
        preparer1.prepareAndInitialize(Profile.createDefault(), svc1)
        assertTrue(svc1.capturedPrompt.contains("<fleet_briefing>"))
        assertFalse(svc1.capturedPrompt.contains("<recent_phone_conversations>"))
        assertFalse(svc1.capturedPrompt.contains("duplicate phone turn"))
        assertFalse(svc1.capturedPrompt.contains("You are Pax, a concise, natural personal voice agent on Android"))

        // 2. Custom user profile prompt IS still preserved alongside fleetInstructions
        val svc2 = CapturingConversationService()
        val customProfile = Profile.createDefault().copy(systemPrompt = "Always answer like a pirate captain.")
        preparer1.prepareAndInitialize(customProfile, svc2)
        assertTrue(svc2.capturedPrompt.contains("Always answer like a pirate captain."))

        // 3. Without bridge instructions, phone context and default prompt ARE included
        val svc3 = CapturingConversationService()
        val preparer3 = SessionPreparer(
            toolExecutor = emptyTools,
            logger = noopLogger,
            localTools = emptySet(),
            fleetInstructions = null,
            recentPhoneContext = "- [Dec 1] User: offline phone turn"
        )
        preparer3.prepareAndInitialize(Profile.createDefault(), svc3)
        assertTrue(svc3.capturedPrompt.contains("offline phone turn"))
        assertTrue(svc3.capturedPrompt.contains("You are Pax"))
    }
}
