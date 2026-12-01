package uk.co.mrsheep.halive.core

import uk.co.mrsheep.halive.services.mcp.FleetLink

/**
 * Represents an item in the transcript - speech, tool call, or vision frame.
 * Used for the raw log entries before grouping.
 */
sealed class TranscriptItem {
    data class Speech(
        val speaker: TranscriptionSpeaker,
        val chunk: String,
        val skillBadge: String? = null
    ) : TranscriptItem()

    data class ToolCall(
        val toolName: String,
        val targetName: String?,
        val parameters: String,
        val success: Boolean,
        val result: String,
        val timestamp: String,
        val links: List<FleetLink> = emptyList()
    ) : TranscriptItem()

    data class VisionFrame(
        val sourceLabel: String,
        val resolutionLabel: String,
        val fpsLabel: String,
        val caption: String,
        val timestamp: String
    ) : TranscriptItem()
}

/**
 * Represents a display item in the transcript after grouping.
 * Speech entries are grouped into turns, tool calls and vision frames remain individual.
 */
sealed class TranscriptDisplayItem {
    data class SpeechTurn(
        val speaker: TranscriptionSpeaker,
        val fullText: String,
        val skillBadge: String? = null
    ) : TranscriptDisplayItem()

    data class ToolCallItem(
        val toolName: String,
        val targetName: String?,
        val parameters: String,
        val success: Boolean,
        val result: String,
        val links: List<FleetLink> = emptyList()
    ) : TranscriptDisplayItem()

    data class VisionFrameItem(
        val sourceLabel: String,
        val resolutionLabel: String,
        val fpsLabel: String,
        val caption: String,
        val timestamp: String
    ) : TranscriptDisplayItem()
}
