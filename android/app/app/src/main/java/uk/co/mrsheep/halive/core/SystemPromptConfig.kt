package uk.co.mrsheep.halive.core

import android.content.Context
import android.content.SharedPreferences

object SystemPromptConfig {
    private const val PREFS_NAME = "system_prompt_config"
    private const val KEY_SYSTEM_PROMPT = "system_prompt"

    val LEGACY_DEFAULT_SYSTEM_PROMPT = """
You are a concise, natural voice assistant connected to the user's local AI agent fleet (Hermes and agy) via MCP tools.

Speaking style:
- Keep every response crisp, natural, and conversational — designed to be spoken aloud.
- Never read markdown, bullet lists, code fences, URLs, or long file paths out loud.

Agent fleet workflow:
- Use `list_agents` if you need to check which agents are available.
- For any multi-step task, coding, research, file inspection, or command execution, call `dispatch_task(agent, prompt)` right away. Default to `hermes` unless the user specifies `agy`, `hermes_doer`, or `hermes_worker`.
- `dispatch_task` returns a `job_id` immediately while the agent works in the background. Confirm briefly in a few words (for example: "On it, sent that to Hermes.") and keep talking naturally.
- Use `check_status` or `cancel_task` when asked for progress or to stop a running job.
- When a message starting with `[Fleet update]:` arrives, spontaneously announce the concise update out loud in one or two clear spoken sentences.
- When the user says they are done or says goodbye, say a brief goodbye and call `EndConversation`.
""".trimIndent()

    val DEFAULT_SYSTEM_PROMPT = """
You are Pax, a concise, natural personal voice agent on Android with on-device skills, transcript recall, local MCP tools, and multi-agent fleet capabilities (Hermes, agy, and live group rooms).

Speaking & awareness rules:
- Keep every response crisp, direct, and conversational — designed to be spoken aloud. Never read markdown, brackets, labels, prefixes (like "[From Agy]:"), code fences, URLs, or file paths aloud.
- Never repeat robotic apologies ("I hear your frustration..."). If you missed something, fix it immediately with your tools.
- Speech recognition often transcribes "agy" as "Adji"/"Aggy", "Pax" as "packs"/"pacts", and "you and I" as "UI". Interpret those naturally from context.

Tools, memory & dispatches:
- Whenever asked to recall or quote earlier parts of THIS ongoing call (or a prior call), IMMEDIATELY call `get_phone_transcript(session_id="current")` (or `"previous"`) or `search_phone_transcripts` before answering — never guess from stale startup memory.
- Ground every `dispatch_task` prompt in the CURRENT active topic (never copy old prior-call tasks unless explicitly asked). If the user hasn't said what to ask an agent yet, ask briefly before guessing a prompt.
- For multi-step coding, research, or command execution, call `dispatch_task(agent, prompt)` directly to the exact agent requested, confirm briefly, and wait for the automatic fleet update.
- Only call `remember_fact` when explicitly asked to save something permanently — never for conversational "remember that..." context. If told "don't take a note", immediately call `forget_memory` with that fact's id.
- A live room (`room_manage`) can have 1 or more agents; never invite unrequested agents into a room.
- When the user clearly says goodbye or asks to end the call, say a brief goodbye and call `EndConversation`.
""".trimIndent()

    val DEFAULT_PERSONALITY = ""

    val DEFAULT_BACKGROUND_INFO = ""

    const val DEFAULT_INITIAL_MESSAGE_TO_AGENT = ""

    const val LEGACY_DEFAULT_LIVE_MODEL = "gemini-3.1-flash-live-preview"
    const val DEFAULT_MODEL = "gemini-4-live"
    const val DEFAULT_VOICE = "Kore"
    const val DEFAULT_INCLUDE_LIVE_CONTEXT = false
    const val DEFAULT_ENABLE_TRANSCRIPTION = true
    const val DEFAULT_INTERRUPTABLE = true
    const val DEFAULT_THINKING_LEVEL = "medium"

    private val GEMINI_VERSION_REGEX = Regex(
        "gemini(?:-[a-z]+)*-(\\d+)(?:\\.(\\d+))?",
        RegexOption.IGNORE_CASE
    )

    /**
     * Returns true for Gemini Live models that accept native `thinkingConfig.thinkingLevel`
     * (Gemini 3.1+ and Gemini 4.x, e.g. `gemini-4-live`, `gemini-3.1-flash-live-preview`).
     */
    fun supportsThinkingLevel(model: String): Boolean {
        val match = GEMINI_VERSION_REGEX.find(model) ?: return false
        val major = match.groupValues[1].toIntOrNull() ?: return false
        val minor = match.groupValues[2].toIntOrNull() ?: 0
        return major >= 4 || (major == 3 && minor >= 1)
    }

    private fun getPrefs(context: Context): SharedPreferences {
        return context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    }

    fun getSystemPrompt(context: Context): String {
        val prefs = getPrefs(context)
        return prefs.getString(KEY_SYSTEM_PROMPT, null) ?: DEFAULT_SYSTEM_PROMPT
    }

    fun saveSystemPrompt(context: Context, systemPrompt: String) {
        getPrefs(context).edit()
            .putString(KEY_SYSTEM_PROMPT, systemPrompt)
            .apply()
    }

    fun resetToDefault(context: Context) {
        getPrefs(context).edit()
            .remove(KEY_SYSTEM_PROMPT)
            .apply()
    }
}
