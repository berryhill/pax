package uk.co.mrsheep.halive.services.glasses

/**
 * Matches spoken Pixel utterances such as `"Pax, take a look"` (and natural variations)
 * into a single Meta glasses capture intent with an optional extracted spoken caption.
 */
data class GlassesVoiceMatch(
    val matched: Boolean,
    val spokenCaption: String? = null
)

object GlassesVoiceTrigger {
    private val TRIGGER_PATTERNS = listOf(
        // "Pax, take a look [at ...]" / "Hey Pax, take a look [at ...]"
        Regex(
            """(?i)(?:^|\b)(?:hey\s+)?pax[\s,.:;-]+take\s+a\s+look(?:\s+(?:at\s+)?(.+))?$"""
        ),
        // Standalone "take a look [at ...]"
        Regex(
            """(?i)^\s*take\s+a\s+look(?:\s+(?:at\s+)?(.+))?$"""
        ),
        // "Pax, look at this / ..."
        Regex(
            """(?i)(?:^|\b)(?:hey\s+)?pax[\s,.:;-]+look\s+at\s+(.+)$"""
        ),
        // "take a photo with my glasses [of ...]"
        Regex(
            """(?i)(?:^|\b)(?:(?:hey\s+)?pax[\s,.:;-]+)?(?:take\s+a\s+(?:photo|picture|snapshot)\s+(?:with|from|on)\s+(?:my\s+|the\s+)?(?:meta\s+)?glasses)(?:\s+(?:of\s+)?(.+))?$"""
        )
    )

    fun match(utterance: String?): GlassesVoiceMatch {
        val cleaned = utterance?.trim()?.replace(Regex("\\s+"), " ")
        if (cleaned.isNullOrBlank()) return GlassesVoiceMatch(matched = false)

        for (pattern in TRIGGER_PATTERNS) {
            val result = pattern.find(cleaned)
            if (result != null) {
                val tail = result.groupValues.getOrNull(1)
                    ?.trim()
                    ?.trimEnd('.', '!', '?')
                    ?.trim()
                    ?.takeIf { it.isNotBlank() }
                return GlassesVoiceMatch(matched = true, spokenCaption = tail)
            }
        }
        return GlassesVoiceMatch(matched = false)
    }
}
