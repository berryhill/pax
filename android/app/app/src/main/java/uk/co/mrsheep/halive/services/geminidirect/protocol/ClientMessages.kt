package uk.co.mrsheep.halive.services.geminidirect.protocol

import kotlinx.serialization.Serializable
import kotlinx.serialization.SerialName
import kotlinx.serialization.json.JsonElement

// --- Client Messages (sent to Gemini Live API) ---

/**
 * Wrapper for all client messages - only one field should be present per message
 */
@Serializable
data class ClientMessage(
    val setup: SetupMessage? = null,
    @SerialName("realtime_input")
    val realtimeInput: RealtimeInput? = null,
    @SerialName("tool_response")
    val toolResponse: ToolResponse? = null,
    @SerialName("client_content")
    val clientContent: ClientContent? = null
)

// --- SetupMessage (first message after connection) ---

@Serializable
data class AutomaticActivityDetection(
    val disabled: Boolean = false,
    @SerialName("start_of_speech_sensitivity")
    val startOfSpeechSensitivity: String? = null,
    @SerialName("end_of_speech_sensitivity")
    val endOfSpeechSensitivity: String? = null,
    @SerialName("prefix_padding_ms")
    val prefixPaddingMs: Int? = null,
    @SerialName("silence_duration_ms")
    val silenceDurationMs: Int? = null
)

@Serializable
data class RealtimeInputConfig(
    @SerialName("automatic_activity_detection")
    val automaticActivityDetection: AutomaticActivityDetection? = null,
    @SerialName("activity_handling")
    val activityHandling: String? = null,
    @SerialName("turn_coverage")
    val turnCoverage: String? = null
)

@Serializable
data class SessionResumptionConfig(
    val handle: String? = null
)

@Serializable
data class SlidingWindow(
    @SerialName("target_tokens")
    val targetTokens: Long? = null
)

@Serializable
data class ContextWindowCompressionConfig(
    @SerialName("trigger_tokens")
    val triggerTokens: Long? = null,
    @SerialName("sliding_window")
    val slidingWindow: SlidingWindow = SlidingWindow()
)

@Serializable
data class SetupMessage(
    val model: String,
    @SerialName("generation_config")
    val generationConfig: GenerationConfig,
    @SerialName("system_instruction")
    val systemInstruction: Content? = null,
    val tools: List<ToolDeclaration>? = null,
    @SerialName("input_audio_transcription")
    val inputAudioTranscription: AudioTranscriptionConfig? = null,
    @SerialName("output_audio_transcription")
    val outputAudioTranscription: AudioTranscriptionConfig? = null,
    @SerialName("realtime_input_config")
    val realtimeInputConfig: RealtimeInputConfig? = null,
    @SerialName("session_resumption")
    val sessionResumption: SessionResumptionConfig? = null,
    @SerialName("context_window_compression")
    val contextWindowCompression: ContextWindowCompressionConfig? = null,
)

@Serializable
class AudioTranscriptionConfig()

// --- GenerationConfig (output settings) ---

@Serializable
data class ThinkingConfig(
    @SerialName("thinking_level")
    val thinkingLevel: String // "minimal", "low", "medium", "high"
)

@Serializable
data class GenerationConfig(
    @SerialName("response_modalities")
    val responseModalities: List<String>? = null, // e.g., ["AUDIO"]
    @SerialName("speech_config")
    val speechConfig: SpeechConfig? = null,
    @SerialName("thinking_config")
    val thinkingConfig: ThinkingConfig? = null,
)

// --- SpeechConfig (voice settings) ---

@Serializable
data class SpeechConfig(
    @SerialName("voice_config")
    val voiceConfig: VoiceConfig,
    @SerialName("language_code")
    val languageCode: String? = null
)

@Serializable
data class VoiceConfig(
    @SerialName("prebuilt_voice_config")
    val prebuiltVoiceConfig: PrebuiltVoiceConfig,
)

@Serializable
data class PrebuiltVoiceConfig(
    @SerialName("voice_name")
    val voiceName: String // e.g., "Aoede"
)

// --- RealtimeInputMessage (streaming audio) ---


@Serializable
data class RealtimeInput(
    @SerialName("media_chunks")
    val mediaChunks: List<MediaChunk>? = null,
    val audio: MediaChunk? = null,
    val video: MediaChunk? = null,
    val text: String? = null,
)

// --- ToolResponseMessage (reply to function calls) ---

@Serializable
data class ToolResponse(
    @SerialName("function_responses")
    val functionResponses: List<FunctionResponse>
)

@Serializable
data class FunctionResponse(
    val id: String,
    val name: String,
    val response: JsonElement? = null // The result of tool execution
)

// --- ClientContent (send text) ---

@Serializable
data class ClientContent(
    val turns: List<Turn>,
    @SerialName("turn_complete")
    val turnComplete: Boolean = false
)

@Serializable
data class Turn(
    val role: String, // "user"
    val parts: List<TextPart>  // Use TextPart directly instead of polymorphic Part
)
