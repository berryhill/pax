package uk.co.mrsheep.halive.services.geminidirect.protocol

import kotlinx.serialization.Serializable
import kotlinx.serialization.SerialName
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.KSerializer
import kotlinx.serialization.descriptors.SerialDescriptor
import kotlinx.serialization.descriptors.buildClassSerialDescriptor
import kotlinx.serialization.descriptors.element
import kotlinx.serialization.encoding.Decoder
import kotlinx.serialization.encoding.Encoder
import kotlinx.serialization.json.JsonDecoder
import kotlinx.serialization.json.JsonEncoder
import kotlinx.serialization.json.Json

// --- Server Messages (received from Gemini Live API) ---

/**
 * Sealed class for polymorphic server messages
 * Uses custom deserializer to detect message type based on present key
 */
@Serializable(with = ServerMessageSerializer::class)
sealed class ServerMessage {
    @Serializable
    data class SetupComplete(val empty: String = "") : ServerMessage()

    @Serializable
    data class Content(
        val serverContent: ServerContent
    ) : ServerMessage()

    @Serializable
    data class ToolCall(
        val toolCall: ToolCallData
    ) : ServerMessage()

    @Serializable
    data class ToolCallCancellation(
        val toolCallCancellation: CancellationData
    ) : ServerMessage()

    @Serializable
    data class SessionResumptionUpdate(
        val sessionResumptionUpdate: SessionResumptionUpdateData
    ) : ServerMessage()

    @Serializable
    data class GoAway(
        val goAway: GoAwayData
    ) : ServerMessage()

    /** Local synthetic event emitted when the underlying WebSocket drops unexpectedly. */
    @Serializable
    data class Disconnected(
        val code: Int = -1,
        val reason: String = ""
    ) : ServerMessage()

    /** Benign control frames (e.g., usageMetadata). */
    @Serializable
    data class Ignored(val type: String = "") : ServerMessage()
}

@Serializable
data class SessionResumptionUpdateData(
    val newHandle: String? = null,
    val resumable: Boolean? = null
)

@Serializable
data class GoAwayData(
    val timeLeft: String? = null
)

// --- ServerContent structure ---

@Serializable
data class ServerContent(
    val modelTurn: ModelTurn? = null,
    val turnComplete: Boolean? = null,
    val interrupted: Boolean? = null,
    val generationComplete: Boolean? = null,
    val inputTranscription: Transcription? = null,
    val outputTranscription: Transcription? = null,
)

@Serializable
data class Transcription(
    val text: String? = null
)

@Serializable
data class ModelTurn(
    val parts: List<ServerPart>? = null
)

/**
 * Server-side Part (can contain text, audio, or other inline data)
 */
@Serializable

data class ServerPart (
    val text: String? = null,
    val inlineData: ServerInlineData? = null
){
//    @Serializable
//    @SerialName("text")
//    data class Text(val text: String)
//
//    @Serializable
//    @SerialName("inlineData")
//    data class InlineDataPart(
//        val inlineData: InlineData
//    )
}

@Serializable
data class ServerInlineData(
    val mimeType: String,
    val data: String // base64-encoded data
)

// --- Tool Call Types ---

@Serializable
data class ToolCallData(
    val functionCalls: List<FunctionCall>? = null
)

@Serializable
data class FunctionCall(
    val id: String,
    val name: String,
    val args: JsonElement? = null
)

@Serializable
data class CancellationData(
    val id: String? = null
)

// --- Custom Serializer for polymorphic ServerMessage ---

object ServerMessageSerializer : KSerializer<ServerMessage> {
    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = false
        classDiscriminator = "type"
    }

    override val descriptor: SerialDescriptor = buildClassSerialDescriptor("ServerMessage") {
        element<JsonElement>("raw")
    }

    override fun deserialize(decoder: Decoder): ServerMessage {
        val jsonDecoder = decoder as JsonDecoder
        val jsonElement = jsonDecoder.decodeJsonElement()

        return when {
            jsonElement is JsonObject && jsonElement.containsKey("setupComplete") -> {
                ServerMessage.SetupComplete()
            }

            jsonElement is JsonObject && jsonElement.containsKey("serverContent") -> {
                val serverContent = jsonElement.jsonObject["serverContent"]?.let { content ->
                    json.decodeFromJsonElement(ServerContent.serializer(), content)
                } ?: ServerContent()
                ServerMessage.Content(serverContent)
            }

            jsonElement is JsonObject && jsonElement.containsKey("toolCall") -> {
                val toolCall = jsonElement.jsonObject["toolCall"]?.let { call ->
                    json.decodeFromJsonElement(ToolCallData.serializer(), call)
                } ?: ToolCallData()
                ServerMessage.ToolCall(toolCall)
            }

            jsonElement is JsonObject && jsonElement.containsKey("toolCallCancellation") -> {
                val cancellation = jsonElement.jsonObject["toolCallCancellation"]?.let { cancel ->
                    json.decodeFromJsonElement(CancellationData.serializer(), cancel)
                } ?: CancellationData()
                ServerMessage.ToolCallCancellation(cancellation)
            }

            jsonElement is JsonObject && jsonElement.containsKey("sessionResumptionUpdate") -> {
                val update = jsonElement.jsonObject["sessionResumptionUpdate"]?.let { data ->
                    json.decodeFromJsonElement(SessionResumptionUpdateData.serializer(), data)
                } ?: SessionResumptionUpdateData()
                ServerMessage.SessionResumptionUpdate(update)
            }

            jsonElement is JsonObject && jsonElement.containsKey("goAway") -> {
                val goAway = jsonElement.jsonObject["goAway"]?.let { data ->
                    json.decodeFromJsonElement(GoAwayData.serializer(), data)
                } ?: GoAwayData()
                ServerMessage.GoAway(goAway)
            }

            jsonElement is JsonObject && jsonElement.containsKey("usageMetadata") -> {
                ServerMessage.Ignored("usageMetadata")
            }

            else -> {
                throw IllegalArgumentException("Unknown server message type: $jsonElement")
            }
        }
    }

    override fun serialize(encoder: Encoder, value: ServerMessage) {
        val jsonEncoder = encoder as JsonEncoder
        val jsonElement = when (value) {
            is ServerMessage.SetupComplete -> {
                JsonObject(mapOf("setupComplete" to JsonPrimitive(true)))
            }

            is ServerMessage.Content -> {
                JsonObject(mapOf(
                    "serverContent" to json.encodeToJsonElement(ServerContent.serializer(), value.serverContent)
                ))
            }

            is ServerMessage.ToolCall -> {
                JsonObject(mapOf(
                    "toolCall" to json.encodeToJsonElement(ToolCallData.serializer(), value.toolCall)
                ))
            }

            is ServerMessage.ToolCallCancellation -> {
                JsonObject(mapOf(
                    "toolCallCancellation" to json.encodeToJsonElement(CancellationData.serializer(), value.toolCallCancellation)
                ))
            }

            is ServerMessage.SessionResumptionUpdate -> {
                JsonObject(mapOf(
                    "sessionResumptionUpdate" to json.encodeToJsonElement(
                        SessionResumptionUpdateData.serializer(),
                        value.sessionResumptionUpdate
                    )
                ))
            }

            is ServerMessage.GoAway -> {
                JsonObject(mapOf(
                    "goAway" to json.encodeToJsonElement(GoAwayData.serializer(), value.goAway)
                ))
            }

            is ServerMessage.Disconnected -> {
                JsonObject(mapOf("disconnected" to JsonPrimitive(value.reason)))
            }

            is ServerMessage.Ignored -> {
                JsonObject(emptyMap())
            }
        }
        jsonEncoder.encodeJsonElement(jsonElement)
    }
}
