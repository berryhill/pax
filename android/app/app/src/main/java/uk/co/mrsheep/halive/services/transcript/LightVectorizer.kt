package uk.co.mrsheep.halive.services.transcript

import android.util.Log
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.TimeUnit
import kotlin.math.sqrt

/**
 * Lightweight hybrid vectorizer for on-device transcript recall.
 *
 * Layer 1 (offline, <1ms, zero dependencies):
 *   256-dim L2-normalized signed feature-hashing vector over word unigrams,
 *   word bigrams, and character trigrams (robust to voice STT typos such as
 *   "Aggie" <-> "agy" or "voicer" <-> "voicerr"), paired with lexical token recall.
 *
 * Layer 2 (optional online semantic upgrade):
 *   Compact 256-dim Matryoshka neural embeddings via Gemini `gemini-embedding-001`
 *   using the user's existing Gemini API key, manually L2-normalized per API spec.
 */
object LightVectorizer {
    const val VECTOR_DIM = 256

    private val NON_ALNUM_REGEX = Regex("[^a-z0-9\\s]+")
    private val WHITESPACE_REGEX = Regex("\\s+")

    private val STOPWORDS = setOf(
        "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "did",
        "do", "does", "for", "from", "had", "has", "have", "he", "her", "here",
        "him", "his", "how", "i", "if", "in", "is", "it", "its", "just", "me",
        "my", "no", "not", "of", "on", "or", "our", "out", "she", "so", "that",
        "the", "their", "them", "then", "there", "these", "they", "this", "to",
        "up", "us", "was", "we", "were", "what", "when", "where", "which", "who",
        "why", "will", "with", "you", "your"
    )

    fun tokenize(text: String): List<String> {
        val cleaned = NON_ALNUM_REGEX.replace(text.lowercase(), " ").trim()
        if (cleaned.isEmpty()) return emptyList()
        return cleaned.split(WHITESPACE_REGEX).filter { it.isNotEmpty() }
    }

    /**
     * Produces a deterministic, L2-normalized 256-dim feature vector combining
     * word unigrams, word bigrams, and character 3-grams.
     */
    fun embedLocal(text: String): FloatArray {
        val vec = FloatArray(VECTOR_DIM)
        val tokens = tokenize(text)
        if (tokens.isEmpty()) return vec

        // 1. Word unigrams (higher weight for content words)
        for (tok in tokens) {
            val weight = if (tok.length > 2 && tok !in STOPWORDS) 2.2f else 0.4f
            addHashedFeature(vec, "w:$tok", weight)

            // 2. Character trigrams on padded word (resilient to STT phonetic spelling drift)
            if (tok.length >= 2) {
                val padded = "^$tok$"
                val charWeight = if (tok !in STOPWORDS) 0.85f else 0.15f
                for (i in 0..(padded.length - 3)) {
                    addHashedFeature(vec, "c:${padded.substring(i, i + 3)}", charWeight)
                }
            }
        }

        // 3. Word bigrams for multi-word concepts ("github issue", "smart glasses")
        for (i in 0 until (tokens.size - 1)) {
            addHashedFeature(vec, "b:${tokens[i]}_${tokens[i + 1]}", 1.4f)
        }

        return normalizeInPlace(vec)
    }

    /**
     * Exact + prefix lexical recall of meaningful query terms against document text.
     */
    fun lexicalScore(query: String, document: String): Float {
        val rawQueryTokens = tokenize(query)
        if (rawQueryTokens.isEmpty()) return 0f
        val contentQuery = rawQueryTokens.filter { it.length >= 2 && it !in STOPWORDS }
            .ifEmpty { rawQueryTokens }
            .distinct()
        val docTokens = tokenize(document).toSet()
        if (docTokens.isEmpty()) return 0f

        var hits = 0f
        for (qt in contentQuery) {
            when {
                qt in docTokens -> hits += 1.0f
                qt.length >= 4 && docTokens.any { it.startsWith(qt) || qt.startsWith(it) && it.length >= 4 } -> hits += 0.7f
                qt.length >= 4 && docTokens.any { it.contains(qt) } -> hits += 0.5f
            }
        }
        return (hits / contentQuery.size.toFloat()).coerceIn(0f, 1f)
    }

    fun normalizeInPlace(vec: FloatArray): FloatArray {
        var normSq = 0.0
        for (v in vec) {
            normSq += (v * v).toDouble()
        }
        if (normSq <= 1e-12) return vec
        val invNorm = (1.0 / sqrt(normSq)).toFloat()
        for (i in vec.indices) {
            vec[i] *= invNorm
        }
        return vec
    }

    fun cosine(a: FloatArray, b: FloatArray): Float {
        if (a.size != b.size || a.isEmpty()) return 0f
        var dot = 0f
        for (i in a.indices) {
            dot += a[i] * b[i]
        }
        return dot.coerceIn(-1f, 1f)
    }

    fun toBytes(vec: FloatArray): ByteArray {
        val buf = ByteBuffer.allocate(vec.size * 4).order(ByteOrder.LITTLE_ENDIAN)
        for (v in vec) {
            buf.putFloat(v)
        }
        return buf.array()
    }

    fun fromBytes(bytes: ByteArray?): FloatArray? {
        if (bytes == null || bytes.size < 4 || bytes.size % 4 != 0) return null
        val buf = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
        val out = FloatArray(bytes.size / 4)
        for (i in out.indices) {
            out[i] = buf.getFloat()
        }
        return out
    }

    private fun addHashedFeature(vec: FloatArray, feature: String, weight: Float) {
        val h = fnv1a32(feature)
        val idx = (h and 0x7fffffff) % VECTOR_DIM
        val sign = if (((h ushr 31) and 1) == 0) 1f else -1f
        vec[idx] += sign * weight
    }

    private fun fnv1a32(s: String): Int {
        var hash = 0x811c9dc5.toInt()
        for (i in s.indices) {
            hash = hash xor s[i].code
            hash *= 0x01000193
        }
        return hash
    }
}

/**
 * Best-effort async neural embedding client using Gemini `gemini-embedding-001`
 * with compact 256-dim Matryoshka vectors. Returns null cleanly when offline,
 * unconfigured, or timed out so local vector recall never blocks.
 */
class GeminiEmbeddingClient(
    sharedHttpClient: OkHttpClient
) {
    companion object {
        private const val TAG = "GeminiEmbeddingClient"
        private const val MODEL = "gemini-embedding-001"
        private const val ENDPOINT =
            "https://generativelanguage.googleapis.com/v1beta/models/$MODEL:embedContent"
        private val JSON_MEDIA = "application/json; charset=utf-8".toMediaType()
    }

    private val json = Json { ignoreUnknownKeys = true }

    private val httpClient = sharedHttpClient.newBuilder()
        .connectTimeout(1800, TimeUnit.MILLISECONDS)
        .readTimeout(2200, TimeUnit.MILLISECONDS)
        .writeTimeout(1800, TimeUnit.MILLISECONDS)
        .callTimeout(2500, TimeUnit.MILLISECONDS)
        .build()

    suspend fun embed(
        text: String,
        apiKey: String?,
        dimensions: Int = LightVectorizer.VECTOR_DIM
    ): FloatArray? = withContext(Dispatchers.IO) {
        val cleanText = text.trim().take(2000)
        if (cleanText.length < 4 || apiKey.isNullOrBlank()) return@withContext null

        try {
            val payload = buildJsonObject {
                put("model", "models/$MODEL")
                put("content", buildJsonObject {
                    put("parts", buildJsonArray {
                        add(buildJsonObject {
                            put("text", cleanText)
                        })
                    })
                })
                put("outputDimensionality", dimensions)
            }.toString()

            val request = Request.Builder()
                .url("$ENDPOINT?key=$apiKey")
                .post(payload.toRequestBody(JSON_MEDIA))
                .build()

            httpClient.newCall(request).execute().use { resp ->
                if (!resp.isSuccessful) {
                    Log.d(TAG, "Embedding API returned HTTP ${resp.code}; falling back to local vector")
                    return@withContext null
                }
                val body = resp.body?.string() ?: return@withContext null
                val root = json.parseToJsonElement(body).jsonObject
                val values = root["embedding"]?.jsonObject?.get("values")?.jsonArray
                    ?: return@withContext null
                if (values.size != dimensions) return@withContext null

                val vec = FloatArray(dimensions) { i ->
                    values[i].jsonPrimitive.doubleOrNull?.toFloat() ?: 0f
                }
                // Reduced-dimension Matryoshka vectors require manual L2 normalization
                LightVectorizer.normalizeInPlace(vec)
            }
        } catch (e: Exception) {
            Log.d(TAG, "Embedding call skipped (${e.javaClass.simpleName}); using local vector")
            null
        }
    }
}
