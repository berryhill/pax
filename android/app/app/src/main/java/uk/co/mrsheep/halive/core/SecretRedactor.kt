package uk.co.mrsheep.halive.core

/**
 * Pure Kotlin utility for redacting secrets, credentials, tokens, and private keys
 * from diagnostic output, settings payloads, and debug logs before exposing them
 * to the voice model or UI.
 */
object SecretRedactor {
    const val REDACTED = "[REDACTED]"

    private val PEM_PRIVATE_KEY_REGEX = Regex(
        """-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"""
    )

    private val BEARER_TOKEN_REGEX = Regex(
        """(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{4,})"""
    )

    private val BASIC_AUTH_URL_REGEX = Regex(
        """([a-zA-Z][a-zA-Z0-9+.-]*://)([^:@\s/]+):([^@\s/]+)@"""
    )

    private val GOOGLE_API_KEY_REGEX = Regex(
        """\bAIza[0-9A-Za-z_-]{16,}\b"""
    )

    private val SK_TOKEN_REGEX = Regex(
        """\bsk-(?:proj-|live-|test-|ant-[a-z0-9]+-)?[A-Za-z0-9_-]{12,}\b"""
    )

    private val GITHUB_TOKEN_REGEX = Regex(
        """\bgh[pousr]_[A-Za-z0-9]{16,}\b"""
    )

    private val JWT_REGEX = Regex(
        """\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b"""
    )

    // Matches JSON-style key/value pairs: "api_key": "value", "token": "value", etc.
    private val JSON_KV_SECRET_REGEX = Regex(
        """(?i)("(?:[a-z0-9_.-]*(?:api[_-]?key|token|password|passwd|secret|authorization))"\s*:\s*")([^"]+)(")"""
    )

    // Matches query/env/log key=value or key: value pairs: api_key=foo, token=bar, password=baz, secret=qux
    private val KV_SECRET_REGEX = Regex(
        """(?i)(\b(?:[a-z0-9_.-]*(?:api[_-]?key|token|password|passwd|secret))\s*[=:]\s*)([^\s&;,"'\]\}]+)"""
    )

    /**
     * Redacts all known secrets and common credential patterns from [text].
     */
    fun redact(text: String, knownSecrets: Collection<String> = emptyList()): String {
        if (text.isEmpty()) return text

        var result = text

        // 1. Scrub explicitly known secrets first (longest first to avoid partial shadowing)
        val sanitizedSecrets = knownSecrets
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .distinct()
            .sortedByDescending { it.length }

        for (secret in sanitizedSecrets) {
            if (result.contains(secret)) {
                result = result.replace(secret, REDACTED)
            }
        }

        // 2. PEM private key blocks
        result = PEM_PRIVATE_KEY_REGEX.replace(result, REDACTED)

        // 3. Basic auth credentials in URLs (e.g., https://user:pass@host)
        result = BASIC_AUTH_URL_REGEX.replace(result) { match ->
            "${match.groupValues[1]}$REDACTED:$REDACTED@"
        }

        // 4. Bearer tokens
        result = BEARER_TOKEN_REGEX.replace(result) { match ->
            "${match.groupValues[1]}$REDACTED"
        }

        // 5. Well-known API key / token formats
        result = GOOGLE_API_KEY_REGEX.replace(result, REDACTED)
        result = SK_TOKEN_REGEX.replace(result, REDACTED)
        result = GITHUB_TOKEN_REGEX.replace(result, REDACTED)
        result = JWT_REGEX.replace(result, REDACTED)

        // 6. Key-value secret pairs (JSON and plain key=value / key:value)
        result = JSON_KV_SECRET_REGEX.replace(result) { match ->
            "${match.groupValues[1]}$REDACTED${match.groupValues[3]}"
        }
        result = KV_SECRET_REGEX.replace(result) { match ->
            "${match.groupValues[1]}$REDACTED"
        }

        return result
    }
}
