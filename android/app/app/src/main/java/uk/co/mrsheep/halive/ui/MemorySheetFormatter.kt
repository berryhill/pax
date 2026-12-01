package uk.co.mrsheep.halive.ui

import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import uk.co.mrsheep.halive.core.SecretRedactor
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryItem
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Pure Kotlin formatting, filtering, and secret-redacting helpers for the
 * Always-On Memory (SQLite v2) bottom sheet.
 */
object MemorySheetFormatter {

    fun filterItems(
        items: List<BridgeMemoryItem>,
        query: String = "",
        knownSecrets: Collection<String> = emptyList()
    ): List<BridgeMemoryItem> {
        val needle = query.trim().lowercase()
        val redacted = items.map { item ->
            item.copy(
                text = SecretRedactor.redact(item.text, knownSecrets),
                kind = SecretRedactor.redact(item.kind, knownSecrets)
            )
        }
        if (needle.isEmpty()) return redacted
        return redacted.filter { item ->
            item.text.lowercase().contains(needle) ||
                item.kind.lowercase().contains(needle) ||
                item.sessionId.lowercase().contains(needle)
        }
    }

    fun formatTimestamp(createdAtSec: Double): String {
        if (createdAtSec <= 0.0) return "Unknown time"
        val ms = if (createdAtSec > 10_000_000_000.0) createdAtSec.toLong() else (createdAtSec * 1000.0).toLong()
        return SimpleDateFormat("MMM d, HH:mm", Locale.US).format(Date(ms))
    }

    fun formatStatusSummary(enabled: Boolean, incognito: Boolean, count: Int): String {
        val state = when {
            incognito -> "Incognito active (not saving new turns)"
            enabled -> "Always-On Memory active"
            else -> "Always-On Memory paused"
        }
        val itemsLabel = if (count == 1) "1 item" else "$count items"
        return "$state · $itemsLabel · 30-day TTL · Secret redaction ON"
    }

    fun buildRedactedExportJson(
        items: List<BridgeMemoryItem>,
        knownSecrets: Collection<String> = emptyList()
    ): String {
        return buildJsonObject {
            put("count", items.size)
            put("ttl_days", 30)
            put("redacted", true)
            put(
                "records",
                buildJsonArray {
                    for (item in items) {
                        add(
                            buildJsonObject {
                                put("id", item.id)
                                put("session_id", item.sessionId)
                                put("kind", SecretRedactor.redact(item.kind, knownSecrets))
                                put("text", SecretRedactor.redact(item.text, knownSecrets))
                                put("created_at", item.createdAt)
                            }
                        )
                    }
                }
            )
        }.toString()
    }
}
