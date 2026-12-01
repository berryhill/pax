package uk.co.mrsheep.halive.services.control

import android.content.Context
import android.content.Intent
import android.net.Uri
import androidx.browser.customtabs.CustomTabsIntent
import java.net.URI

/**
 * Validates http(s) URLs and opens them on the phone via Chrome Custom Tabs
 * with an [Intent.ACTION_VIEW] browser fallback.
 */
object PhoneUrlLauncher {

    private val ALLOWED_SCHEMES = setOf("http", "https")

    fun validateHttpUrl(rawUrl: String): Result<String> {
        val trimmed = rawUrl.trim()
        if (trimmed.isEmpty()) {
            return Result.failure(IllegalArgumentException("URL cannot be blank."))
        }
        if (trimmed.any { it.isWhitespace() || it.code < 0x20 }) {
            return Result.failure(IllegalArgumentException("URL contains invalid whitespace or control characters."))
        }
        val parsed = try {
            URI(trimmed)
        } catch (e: Exception) {
            return Result.failure(IllegalArgumentException("Malformed URL: ${e.message ?: "invalid syntax"}"))
        }
        val scheme = parsed.scheme?.lowercase()
        if (scheme == null || scheme !in ALLOWED_SCHEMES) {
            return Result.failure(IllegalArgumentException("Only http and https URLs are supported."))
        }
        val host = parsed.host
        if (host.isNullOrBlank()) {
            return Result.failure(IllegalArgumentException("URL must include a valid host."))
        }
        return Result.success(trimmed)
    }

    fun open(context: Context, rawUrl: String): Result<String> {
        val validated = validateHttpUrl(rawUrl).getOrElse { return Result.failure(it) }
        val uri = Uri.parse(validated)
        return runCatching {
            val customTabs = CustomTabsIntent.Builder().build().apply {
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            customTabs.launchUrl(context, uri)
            validated
        }.recoverCatching {
            val fallback = Intent(Intent.ACTION_VIEW, uri).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            context.startActivity(fallback)
            validated
        }
    }
}
