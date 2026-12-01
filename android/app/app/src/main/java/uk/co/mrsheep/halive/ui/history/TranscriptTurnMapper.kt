package uk.co.mrsheep.halive.ui.history

import uk.co.mrsheep.halive.core.SecretRedactor
import uk.co.mrsheep.halive.core.TranscriptDisplayItem
import uk.co.mrsheep.halive.core.TranscriptionSpeaker
import uk.co.mrsheep.halive.services.transcript.PhoneSessionSummary
import uk.co.mrsheep.halive.services.transcript.PhoneTranscriptTurn

/**
 * Pure Kotlin serializer/deserializer between persisted [PhoneTranscriptTurn] rows
 * and card-fidelity [TranscriptDisplayItem] entries (speech, thought, tool call, vision frame),
 * plus formatting helpers for copy and follow-up actions.
 */
object TranscriptTurnMapper {
    const val SPEAKER_USER = "user"
    const val SPEAKER_ASSISTANT = "assistant"
    const val SPEAKER_THOUGHT = "thought"
    const val SPEAKER_TOOL = "tool"
    const val SPEAKER_VISION = "vision"
    const val SPEAKER_FLEET_UPDATE = "fleet_update"

    private const val FIELD_SEP = "\u001F"

    fun encodeToolTurn(
        toolName: String,
        targetName: String?,
        success: Boolean,
        parameters: String,
        result: String
    ): String {
        val safeParams = SecretRedactor.redact(parameters).replace(FIELD_SEP, " ")
        val safeResult = SecretRedactor.redact(result).replace(FIELD_SEP, " ")
        val safeTarget = (targetName ?: "").replace(FIELD_SEP, " ")
        val safeName = toolName.replace(FIELD_SEP, " ")
        return listOf(safeName, safeTarget, if (success) "1" else "0", safeParams, safeResult)
            .joinToString(FIELD_SEP)
    }

    fun encodeVisionTurn(
        sourceLabel: String,
        resolutionLabel: String,
        fpsLabel: String,
        timestamp: String,
        caption: String
    ): String {
        return listOf(sourceLabel, resolutionLabel, fpsLabel, timestamp, caption)
            .map { it.replace(FIELD_SEP, " ") }
            .joinToString(FIELD_SEP)
    }

    fun toDisplayItems(turns: List<PhoneTranscriptTurn>): List<TranscriptDisplayItem> {
        return turns.map { turn -> toDisplayItem(turn) }
    }

    fun toDisplayItem(turn: PhoneTranscriptTurn): TranscriptDisplayItem {
        return when (turn.speaker) {
            SPEAKER_USER -> TranscriptDisplayItem.SpeechTurn(
                speaker = TranscriptionSpeaker.USER,
                fullText = turn.text
            )
            SPEAKER_THOUGHT -> TranscriptDisplayItem.SpeechTurn(
                speaker = TranscriptionSpeaker.MODELTHOUGHT,
                fullText = turn.text
            )
            SPEAKER_TOOL -> {
                val parts = turn.text.split(FIELD_SEP)
                if (parts.size >= 5) {
                    TranscriptDisplayItem.ToolCallItem(
                        toolName = parts[0].ifBlank { "tool" },
                        targetName = parts[1].ifBlank { null },
                        success = parts[2] == "1" || parts[2].equals("true", ignoreCase = true),
                        parameters = SecretRedactor.redact(parts[3]),
                        result = SecretRedactor.redact(parts[4])
                    )
                } else {
                    TranscriptDisplayItem.ToolCallItem(
                        toolName = "tool",
                        targetName = null,
                        success = true,
                        parameters = "",
                        result = SecretRedactor.redact(turn.text)
                    )
                }
            }
            SPEAKER_VISION -> {
                val parts = turn.text.split(FIELD_SEP)
                if (parts.size >= 5) {
                    TranscriptDisplayItem.VisionFrameItem(
                        sourceLabel = parts[0],
                        resolutionLabel = parts[1],
                        fpsLabel = parts[2],
                        timestamp = parts[3],
                        caption = parts[4]
                    )
                } else {
                    TranscriptDisplayItem.VisionFrameItem(
                        sourceLabel = "Camera",
                        resolutionLabel = "",
                        fpsLabel = "",
                        timestamp = "",
                        caption = turn.text
                    )
                }
            }
            SPEAKER_FLEET_UPDATE -> TranscriptDisplayItem.SpeechTurn(
                speaker = TranscriptionSpeaker.MODEL,
                fullText = turn.text,
                skillBadge = "Fleet"
            )
            else -> TranscriptDisplayItem.SpeechTurn(
                speaker = TranscriptionSpeaker.MODEL,
                fullText = turn.text
            )
        }
    }

    fun buildPlainTextTranscript(turns: List<PhoneTranscriptTurn>): String {
        if (turns.isEmpty()) return ""
        return turns.joinToString("\n\n") { turn ->
            when (val item = toDisplayItem(turn)) {
                is TranscriptDisplayItem.SpeechTurn -> {
                    val label = when (item.speaker) {
                        TranscriptionSpeaker.USER -> "You"
                        TranscriptionSpeaker.MODELTHOUGHT -> "Pax (Thought)"
                        TranscriptionSpeaker.MODEL -> if (!item.skillBadge.isNullOrBlank()) "Pax [${item.skillBadge}]" else "Pax"
                    }
                    "$label: ${SecretRedactor.redact(item.fullText)}"
                }
                is TranscriptDisplayItem.ToolCallItem -> {
                    val status = if (item.success) "OK" else "FAILED"
                    val target = item.targetName?.let { " ($it)" } ?: ""
                    "Tool [${item.toolName}$target] $status: ${SecretRedactor.redact(item.result)}"
                }
                is TranscriptDisplayItem.VisionFrameItem -> {
                    "Vision [${item.sourceLabel} ${item.resolutionLabel} ${item.fpsLabel}]: ${item.caption}"
                }
            }
        }
    }

    fun buildFollowUpPrompt(
        summary: PhoneSessionSummary?,
        turns: List<PhoneTranscriptTurn>,
        maxChars: Int = 1200
    ): String {
        val header = buildString {
            append("Let's follow up on a previous conversation")
            if (summary != null && summary.profileName.isNotBlank()) {
                append(" (profile: ${summary.profileName})")
            }
            append(". Here is the recent transcript context:\n")
        }
        val body = buildPlainTextTranscript(turns.takeLast(8))
        val trimmedBody = if (body.length > maxChars) body.takeLast(maxChars) else body
        return "$header$trimmedBody\n\nPlease summarize where we left off and ask how I'd like to continue."
    }
}
