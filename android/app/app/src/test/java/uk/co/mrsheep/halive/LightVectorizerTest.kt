package uk.co.mrsheep.halive

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.services.transcript.LightVectorizer
import kotlin.math.sqrt

class LightVectorizerTest {

    @Test
    fun embedLocalProducesNormalizedRoundTripVector() {
        val vec = LightVectorizer.embedLocal("Dispatch agy on laptop to implement GitHub issue 5")
        assertEquals(LightVectorizer.VECTOR_DIM, vec.size)

        val norm = sqrt(vec.sumOf { (it * it).toDouble() })
        assertEquals(1.0, norm, 1e-4)

        val bytes = LightVectorizer.toBytes(vec)
        assertEquals(LightVectorizer.VECTOR_DIM * 4, bytes.size)
        val restored = LightVectorizer.fromBytes(bytes)!!
        assertArrayEquals(vec, restored, 1e-6f)
    }

    @Test
    fun characterTrigramsMatchSttSpellingDrift() {
        val queryVec = LightVectorizer.embedLocal("voicerr agy github issue")
        val sttDocVec = LightVectorizer.embedLocal("Ask Aggie about the voicer github issue five")
        val unrelatedVec = LightVectorizer.embedLocal("Order pepperoni pizza and check weather forecast")

        val simRelated = LightVectorizer.cosine(queryVec, sttDocVec)
        val simUnrelated = LightVectorizer.cosine(queryVec, unrelatedVec)
        assertTrue("Expected related STT transcript ($simRelated) > unrelated ($simUnrelated)", simRelated > simUnrelated + 0.15f)
    }

    @Test
    fun lexicalScoreBoostsExactAndPrefixTerms() {
        val high = LightVectorizer.lexicalScore("bluetooth smart glasses", "Checking bluetooth connections for your smart glasses now")
        val low = LightVectorizer.lexicalScore("bluetooth smart glasses", "Deployed the web search proxy")
        assertTrue("Expected high lexical score ($high) > low ($low)", high >= 0.9f && low == 0f)
    }
}
