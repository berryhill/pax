package uk.co.mrsheep.halive.services.transcript

import android.content.ClipData
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.util.Log
import androidx.core.content.FileProvider
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import uk.co.mrsheep.halive.services.control.LocalDatabaseBackupResult
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Coordinates creating an integrity-verified SQLite snapshot of [PhoneTranscriptStore],
 * streaming it headlessly into public Downloads/Pax via MediaStore (matching
 * ReceivedAudioRecorder), and optionally opening the Android ShareSheet via the
 * existing FileProvider configuration.
 */
object PhoneTranscriptBackupExporter {

    private const val TAG = "PhoneTranscriptBackup"
    private const val RELATIVE_DIR = "Pax"
    private const val STAGING_SUBDIR = "db_backup_staging"
    private const val SHARE_SUBDIR = "db_exports"
    private const val MIME_SQLITE = "application/vnd.sqlite3"

    internal fun formatBackupFileName(timestampMs: Long = System.currentTimeMillis()): String {
        val fmt = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US)
        return "pax-transcripts-${fmt.format(Date(timestampMs))}.db"
    }

    suspend fun exportBackup(
        context: Context,
        share: Boolean = false
    ): Result<LocalDatabaseBackupResult> = withContext(Dispatchers.IO) {
        val appContext = context.applicationContext
        val fileName = formatBackupFileName()
        val stagingDir = File(appContext.cacheDir, STAGING_SUBDIR)
        val stagingFile = File(stagingDir, fileName)

        try {
            val snapshot = PhoneTranscriptStore.getInstance(appContext)
                .createVerifiedSnapshot(stagingFile)
                .getOrElse { return@withContext Result.failure(it) }

            val exportLocation = writeToDownloads(appContext, fileName, snapshot.file)

            var shareSheetOpened = false
            if (share) {
                shareSheetOpened = runCatching {
                    val shareFile = stageShareFile(appContext, fileName, snapshot.file)
                    launchShareSheet(appContext, shareFile, fileName)
                    true
                }.onFailure { err ->
                    Log.w(TAG, "Backup exported to $exportLocation, but failed opening ShareSheet: ${err.message}")
                }.getOrDefault(false)
            }

            Result.success(
                LocalDatabaseBackupResult(
                    fileName = fileName,
                    exportLocation = exportLocation,
                    sizeBytes = snapshot.sizeBytes,
                    snapshotMethod = snapshot.method,
                    integrityCheck = snapshot.integrityDetail,
                    sessionCount = snapshot.sessionCount,
                    turnCount = snapshot.turnCount,
                    shareSheetOpened = shareSheetOpened
                )
            )
        } catch (e: Exception) {
            Log.w(TAG, "Local database backup export failed: ${e.message}")
            Result.failure(e)
        } finally {
            runCatching { stagingFile.delete() }
            for (suffix in listOf("-wal", "-shm", "-journal")) {
                runCatching { File("${stagingFile.path}$suffix").delete() }
            }
        }
    }

    private fun writeToDownloads(context: Context, fileName: String, sourceFile: File): String {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val resolver = context.contentResolver
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, fileName)
                put(MediaStore.Downloads.MIME_TYPE, MIME_SQLITE)
                put(MediaStore.Downloads.RELATIVE_PATH, "${Environment.DIRECTORY_DOWNLOADS}/$RELATIVE_DIR")
                put(MediaStore.Downloads.IS_PENDING, 1)
            }
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                ?: throw IllegalStateException("MediaStore insert returned null")
            try {
                resolver.openOutputStream(uri)?.use { out ->
                    sourceFile.inputStream().use { input ->
                        input.copyTo(out)
                    }
                    out.flush()
                } ?: throw IllegalStateException("Could not open MediaStore output stream")

                val doneValues = ContentValues().apply {
                    put(MediaStore.Downloads.IS_PENDING, 0)
                }
                resolver.update(uri, doneValues, null, null)
                "Downloads/$RELATIVE_DIR/$fileName"
            } catch (e: Exception) {
                runCatching { resolver.delete(uri, null, null) }
                throw e
            }
        } else {
            val dir = File(context.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS), RELATIVE_DIR)
            dir.mkdirs()
            val outFile = File(dir, fileName)
            sourceFile.copyTo(outFile, overwrite = true)
            outFile.absolutePath
        }
    }

    private fun stageShareFile(context: Context, fileName: String, sourceFile: File): File {
        val shareDir = File(context.filesDir, SHARE_SUBDIR)
        shareDir.mkdirs()
        // Prune older exported copies so private filesDir stays compact
        shareDir.listFiles()?.forEach { existing ->
            if (existing.isFile && existing.name.startsWith("pax-transcripts-") && existing.name.endsWith(".db")) {
                runCatching { existing.delete() }
            }
        }
        val shareFile = File(shareDir, fileName)
        sourceFile.copyTo(shareFile, overwrite = true)
        return shareFile
    }

    private fun launchShareSheet(context: Context, shareFile: File, fileName: String) {
        val uri = FileProvider.getUriForFile(
            context,
            "${context.packageName}.fileprovider",
            shareFile
        )
        val sendIntent = Intent(Intent.ACTION_SEND).apply {
            type = MIME_SQLITE
            putExtra(Intent.EXTRA_STREAM, uri)
            putExtra(Intent.EXTRA_SUBJECT, "Pax Transcript Database Backup ($fileName)")
            clipData = ClipData.newRawUri(fileName, uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        val chooser = Intent.createChooser(sendIntent, "Share Pax transcript backup").apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        context.startActivity(chooser)
    }
}
