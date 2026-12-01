package uk.co.mrsheep.halive.ui

import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.SecretRedactor

enum class DebugLogFilter {
    ALL,
    SUCCESS,
    FAILED
}

/**
 * Pure Kotlin log filtering and secret-redacting formatter for DebugLogsBottomSheet.
 * Guarantees that raw API keys, OAuth tokens, and Bearer tokens never appear in
 * displayed or copied debug log output.
 */
object DebugLogFormatter {

    fun formatAndFilter(
        logs: List<LogEntry>,
        query: String = "",
        filter: DebugLogFilter = DebugLogFilter.ALL,
        knownSecrets: Collection<String> = emptyList()
    ): String {
        if (logs.isEmpty()) return "No logs yet..."

        val needle = query.trim().lowercase()
        val matching = logs.filter { log ->
            val matchesLevel = when (filter) {
                DebugLogFilter.ALL -> true
                DebugLogFilter.SUCCESS -> log.success
                DebugLogFilter.FAILED -> !log.success
            }
            if (!matchesLevel) return@filter false
            if (needle.isEmpty()) return@filter true

            val safeName = SecretRedactor.redact(log.toolName, knownSecrets).lowercase()
            val safeParams = SecretRedactor.redact(log.parameters, knownSecrets).lowercase()
            val safeResult = SecretRedactor.redact(log.result, knownSecrets).lowercase()
            safeName.contains(needle) || safeParams.contains(needle) || safeResult.contains(needle)
        }

        if (matching.isEmpty()) {
            return "No logs match the current filter."
        }

        return matching.joinToString("\n\n") { log ->
            val statusIcon = if (log.success) "✓" else "✗"
            val statusLabel = if (log.success) "SUCCESS" else "FAILED"
            val safeTool = SecretRedactor.redact(log.toolName, knownSecrets)
            val safeParams = SecretRedactor.redact(log.parameters, knownSecrets)
            val safeResult = SecretRedactor.redact(log.result, knownSecrets)

            """
            |[$statusIcon] ${log.timestamp} - $statusLabel
            |Tool: $safeTool
            |Params: $safeParams
            |Result: $safeResult
            """.trimMargin()
        }
    }
}
