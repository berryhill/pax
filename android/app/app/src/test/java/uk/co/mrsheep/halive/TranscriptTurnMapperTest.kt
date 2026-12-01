package uk.co.mrsheep.halive

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.core.TranscriptDisplayItem
import uk.co.mrsheep.halive.core.TranscriptionSpeaker
import uk.co.mrsheep.halive.services.transcript.PhoneSessionSummary
import uk.co.mrsheep.halive.services.transcript.PhoneTranscriptTurn
import uk.co.mrsheep.halive.ui.history.TranscriptTurnMapper

class TranscriptTurnMapperTest {

    @Test
    fun encodesAndDecodesAllCardTypesWithSecretRedaction() {
        val fakeKey = "AIzaSyTranscriptSecretKey987654321"
        val encodedTool = TranscriptTurnMapper.encodeToolTurn(
            toolName = "dispatch_agent",
            targetName = "agy",
            success = true,
            parameters = """{"api_key":"$fakeKey"}""",
            result = "Bearer super-secret-token-99 ok"
        )
        assertFalse(encodedTool.contains(fakeKey))
        assertFalse(encodedTool.contains("super-secret-token-99"))

        val encodedVision = TranscriptTurnMapper.encodeVisionTurn(
            sourceLabel = "Rear Camera",
            resolutionLabel = "1024p",
            fpsLabel = "1fps",
            timestamp = "12:01:02",
            caption = "Streaming live frame (42 KB)"
        )

        val turns = listOf(
            PhoneTranscriptTurn("t1", "s1", TranscriptTurnMapper.SPEAKER_USER, "Check the kitchen light", 1000L),
            PhoneTranscriptTurn("t2", "s1", TranscriptTurnMapper.SPEAKER_THOUGHT, "Inspecting light state", 1001L),
            PhoneTranscriptTurn("t3", "s1", TranscriptTurnMapper.SPEAKER_TOOL, encodedTool, 1002L),
            PhoneTranscriptTurn("t4", "s1", TranscriptTurnMapper.SPEAKER_VISION, encodedVision, 1003L),
            PhoneTranscriptTurn("t5", "s1", TranscriptTurnMapper.SPEAKER_FLEET_UPDATE, "Job finished", 1004L),
            PhoneTranscriptTurn("t6", "s1", TranscriptTurnMapper.SPEAKER_ASSISTANT, "All done!", 1005L)
        )

        val display = TranscriptTurnMapper.toDisplayItems(turns)
        assertEquals(6, display.size)

        val user = display[0] as TranscriptDisplayItem.SpeechTurn
        assertEquals(TranscriptionSpeaker.USER, user.speaker)
        assertEquals("Check the kitchen light", user.fullText)

        val thought = display[1] as TranscriptDisplayItem.SpeechTurn
        assertEquals(TranscriptionSpeaker.MODELTHOUGHT, thought.speaker)

        val tool = display[2] as TranscriptDisplayItem.ToolCallItem
        assertEquals("dispatch_agent", tool.toolName)
        assertEquals("agy", tool.targetName)
        assertTrue(tool.success)
        assertFalse(tool.parameters.contains(fakeKey))
        assertFalse(tool.result.contains("super-secret-token-99"))
        assertTrue(tool.result.contains("[REDACTED]"))

        val vision = display[3] as TranscriptDisplayItem.VisionFrameItem
        assertEquals("Rear Camera", vision.sourceLabel)
        assertEquals("1024p", vision.resolutionLabel)
        assertEquals("1fps", vision.fpsLabel)
        assertEquals("12:01:02", vision.timestamp)
        assertEquals("Streaming live frame (42 KB)", vision.caption)

        val fleet = display[4] as TranscriptDisplayItem.SpeechTurn
        assertEquals("Fleet", fleet.skillBadge)

        val model = display[5] as TranscriptDisplayItem.SpeechTurn
        assertEquals(TranscriptionSpeaker.MODEL, model.speaker)
        assertNull(model.skillBadge)

        val plain = TranscriptTurnMapper.buildPlainTextTranscript(turns)
        assertTrue(plain.contains("You: Check the kitchen light"))
        assertTrue(plain.contains("Pax (Thought): Inspecting light state"))
        assertTrue(plain.contains("Tool [dispatch_agent (agy)] OK"))
        assertTrue(plain.contains("Vision [Rear Camera 1024p 1fps]"))
        assertFalse(plain.contains(fakeKey))

        val summary = PhoneSessionSummary(
            sessionId = "s1",
            profileName = "Pax",
            startedAtMs = 1000L,
            updatedAtMs = 2000L,
            turnCount = 6,
            preview = "Check the kitchen light",
            starred = true,
            hasToolCalls = true,
            hasVision = true,
            archived = false
        )
        val followUp = TranscriptTurnMapper.buildFollowUpPrompt(summary, turns)
        assertTrue(followUp.contains("profile: Pax"))
        assertTrue(followUp.contains("Check the kitchen light"))
        assertTrue(followUp.contains("summarize where we left off"))
    }
}
