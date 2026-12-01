package uk.co.mrsheep.halive

import android.content.Context
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.mockito.Mockito.`when`
import org.mockito.Mockito.mock
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.SystemPromptConfig
import uk.co.mrsheep.halive.services.transcript.PhoneTranscriptStore
import java.io.File

class PaxIdentityTest {

    @get:Rule
    val tempFolder = TemporaryFolder()

    @Test
    fun defaultProfileAndPromptIdentifyAsPax() {
        val profile = Profile.createDefault()
        assertEquals("Pax", profile.name)
        assertTrue(profile.systemPrompt.contains("You are Pax"))
        assertFalse(profile.systemPrompt.contains("Voicerr", ignoreCase = true))
        assertTrue(SystemPromptConfig.LEGACY_DEFAULT_SYSTEM_PROMPT.contains("concise, natural voice assistant"))
    }

    @Test
    fun transcriptDbMigratesLegacyDatabaseAndSidecarsWithoutDataLoss() {
        val dbDir = tempFolder.newFolder("databases")
        val legacyMain = File(dbDir, "voicerr_transcripts.db").apply { writeText("main-db") }
        val legacyWal = File(dbDir, "voicerr_transcripts.db-wal").apply { writeText("wal-data") }
        val legacyShm = File(dbDir, "voicerr_transcripts.db-shm").apply { writeText("shm-data") }
        val newMain = File(dbDir, "pax_transcripts.db")

        val mockContext = mock(Context::class.java)
        `when`(mockContext.getDatabasePath("pax_transcripts.db")).thenReturn(newMain)
        `when`(mockContext.getDatabasePath("voicerr_transcripts.db")).thenReturn(legacyMain)

        val resolved = PhoneTranscriptStore.resolveDbName(mockContext)
        assertEquals("pax_transcripts.db", resolved)
        assertTrue(newMain.exists())
        assertEquals("main-db", newMain.readText())
        assertEquals("wal-data", File(dbDir, "pax_transcripts.db-wal").readText())
        assertEquals("shm-data", File(dbDir, "pax_transcripts.db-shm").readText())
        assertFalse(legacyMain.exists())
        assertFalse(legacyWal.exists())
        assertFalse(legacyShm.exists())
    }

    @Test
    fun transcriptDbFreshInstallUsesPaxFilename() {
        val dbDir = tempFolder.newFolder("fresh_databases")
        val mockContext = mock(Context::class.java)
        `when`(mockContext.getDatabasePath("pax_transcripts.db")).thenReturn(File(dbDir, "pax_transcripts.db"))
        `when`(mockContext.getDatabasePath("voicerr_transcripts.db")).thenReturn(File(dbDir, "voicerr_transcripts.db"))

        assertEquals("pax_transcripts.db", PhoneTranscriptStore.resolveDbName(mockContext))
    }
}
