package uk.co.mrsheep.halive.services.transcript

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import android.os.Build
import android.util.Log
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.math.exp

data class PhoneSessionSummary(
    val sessionId: String,
    val profileName: String,
    val startedAtMs: Long,
    val updatedAtMs: Long,
    val turnCount: Int,
    val preview: String,
    val starred: Boolean = false,
    val hasToolCalls: Boolean = false,
    val hasVision: Boolean = false,
    val archived: Boolean = false
)

data class PhoneTranscriptTurn(
    val id: String,
    val sessionId: String,
    val speaker: String, // "user", "assistant", "fleet_update"
    val text: String,
    val createdAtMs: Long
)

data class TranscriptSearchHit(
    val turn: PhoneTranscriptTurn,
    val score: Float,
    val usedSemanticVector: Boolean,
    val contextBefore: PhoneTranscriptTurn?,
    val contextAfter: PhoneTranscriptTurn?
)

data class DatabaseSnapshotResult(
    val file: File,
    val sizeBytes: Long,
    val method: String,
    val integrityOk: Boolean,
    val integrityDetail: String,
    val sessionCount: Int,
    val turnCount: Int
)

/**
 * On-device SQLite store for voice conversation transcripts with lightweight
 * hybrid vector search (offline 256-dim trigram/token vectors + optional
 * 256-dim Gemini semantic embeddings).
 *
 * Stored privately in app-internal storage (never backed up; allowBackup=false).
 * Use [getInstance] so UI components and background services share a single
 * synchronized SQLite connection across the process.
 */
class PhoneTranscriptStore internal constructor(context: Context) {

    companion object {
        private const val TAG = "PhoneTranscriptStore"
        private const val DB_NAME = "pax_transcripts.db"
        private const val LEGACY_DB_NAME = "voicerr_transcripts.db"
        private const val DB_VERSION = 2
        private const val RETENTION_MS = 90L * 24L * 60L * 60L * 1000L // 90 days
        private const val MAX_TURNS = 10_000
        private const val SEARCH_SCAN_LIMIT = 2_000
        internal const val SNAPSHOT_METHOD_VACUUM_INTO = "vacuum_into"
        internal const val SNAPSHOT_METHOD_WAL_CHECKPOINT_COPY = "wal_checkpoint_copy"

        @Volatile
        private var instance: PhoneTranscriptStore? = null

        fun getInstance(context: Context): PhoneTranscriptStore {
            return instance ?: synchronized(this) {
                instance ?: PhoneTranscriptStore(context.applicationContext).also {
                    instance = it
                }
            }
        }

        internal fun snapshotMethodForSdk(sdkInt: Int): String {
            return if (sdkInt >= Build.VERSION_CODES.R) {
                SNAPSHOT_METHOD_VACUUM_INTO
            } else {
                SNAPSHOT_METHOD_WAL_CHECKPOINT_COPY
            }
        }

        private fun logInfo(msg: String) {
            try {
                Log.i(TAG, msg)
            } catch (_: RuntimeException) {
                // android.util.Log is unmocked in local JVM unit tests
            }
        }

        private fun logWarn(msg: String) {
            try {
                Log.w(TAG, msg)
            } catch (_: RuntimeException) {
                // android.util.Log is unmocked in local JVM unit tests
            }
        }

        /**
         * Preserves existing phone transcripts across the Voicerr -> Pax rename.
         * Moves legacy database + WAL sidecars atomically when present and the new
         * DB does not exist yet; falls back to the legacy filename if rename fails.
         */
        internal fun resolveDbName(context: Context): String {
            return try {
                val newDb = context.getDatabasePath(DB_NAME)
                val oldDb = context.getDatabasePath(LEGACY_DB_NAME)
                if (newDb.exists() || !oldDb.exists()) {
                    return DB_NAME
                }
                val moved = oldDb.renameTo(newDb)
                if (!moved) {
                    logWarn("Could not rename $LEGACY_DB_NAME -> $DB_NAME; keeping legacy DB")
                    return LEGACY_DB_NAME
                }
                for (suffix in listOf("-wal", "-shm", "-journal")) {
                    val oldSidecar = java.io.File("${oldDb.path}$suffix")
                    val newSidecar = java.io.File("${newDb.path}$suffix")
                    if (oldSidecar.exists() && !newSidecar.exists()) {
                        oldSidecar.renameTo(newSidecar)
                    }
                }
                logInfo("Migrated on-device transcript DB $LEGACY_DB_NAME -> $DB_NAME")
                DB_NAME
            } catch (e: Exception) {
                logWarn("Transcript DB migration check failed: ${e.message}")
                if (context.getDatabasePath(LEGACY_DB_NAME).exists() && !context.getDatabasePath(DB_NAME).exists()) {
                    LEGACY_DB_NAME
                } else {
                    DB_NAME
                }
            }
        }
    }

    private val dbHelper = DbHelper(context.applicationContext, resolveDbName(context.applicationContext))
    private val lock = Any()

    private class DbHelper(context: Context, dbName: String) : SQLiteOpenHelper(context, dbName, null, DB_VERSION) {
        override fun onConfigure(db: SQLiteDatabase) {
            super.onConfigure(db)
            db.enableWriteAheadLogging()
        }

        override fun onCreate(db: SQLiteDatabase) {
            db.execSQL(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    profile_name TEXT NOT NULL DEFAULT '',
                    started_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    preview TEXT NOT NULL DEFAULT '',
                    starred INTEGER NOT NULL DEFAULT 0,
                    has_tool_calls INTEGER NOT NULL DEFAULT 0,
                    has_vision INTEGER NOT NULL DEFAULT 0,
                    archived INTEGER NOT NULL DEFAULT 0
                )
                """.trimIndent()
            )
            db.execSQL(
                """
                CREATE TABLE IF NOT EXISTS turns (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    speaker TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    local_vec BLOB,
                    semantic_vec BLOB
                )
                """.trimIndent()
            )
            db.execSQL("CREATE INDEX IF NOT EXISTS idx_turns_session_time ON turns(session_id, created_at ASC)")
            db.execSQL("CREATE INDEX IF NOT EXISTS idx_turns_created ON turns(created_at DESC)")
            db.execSQL("CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC)")
        }

        override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
            if (oldVersion < 2) {
                runCatching { db.execSQL("ALTER TABLE sessions ADD COLUMN starred INTEGER NOT NULL DEFAULT 0") }
                runCatching { db.execSQL("ALTER TABLE sessions ADD COLUMN has_tool_calls INTEGER NOT NULL DEFAULT 0") }
                runCatching { db.execSQL("ALTER TABLE sessions ADD COLUMN has_vision INTEGER NOT NULL DEFAULT 0") }
                runCatching { db.execSQL("ALTER TABLE sessions ADD COLUMN archived INTEGER NOT NULL DEFAULT 0") }
            }
        }
    }

    fun recordSessionStart(sessionId: String, profileName: String, startedAtMs: Long = System.currentTimeMillis()) {
        if (sessionId.isBlank()) return
        synchronized(lock) {
            try {
                val db = dbHelper.writableDatabase
                val values = ContentValues().apply {
                    put("session_id", sessionId)
                    put("profile_name", profileName.take(80))
                    put("started_at", startedAtMs)
                    put("updated_at", startedAtMs)
                    put("turn_count", 0)
                    put("preview", "")
                }
                db.insertWithOnConflict("sessions", null, values, SQLiteDatabase.CONFLICT_IGNORE)
            } catch (e: Exception) {
                Log.w(TAG, "Failed recording session start: ${e.message}")
            }
        }
    }

    /**
     * Persists a single conversation turn immediately with its offline 256-dim vector.
     */
    fun appendTurn(
        id: String,
        sessionId: String,
        speaker: String,
        text: String,
        createdAtMs: Long = System.currentTimeMillis(),
        profileName: String = ""
    ) {
        val cleanText = text.trim()
        if (cleanText.isEmpty() || sessionId.isBlank()) return
        val localVecBytes = LightVectorizer.toBytes(LightVectorizer.embedLocal(cleanText))

        synchronized(lock) {
            try {
                val db = dbHelper.writableDatabase
                db.beginTransaction()
                try {
                    val sessionVals = ContentValues().apply {
                        put("session_id", sessionId)
                        put("profile_name", profileName.take(80))
                        put("started_at", createdAtMs)
                        put("updated_at", createdAtMs)
                        put("turn_count", 0)
                        put("preview", "")
                    }
                    db.insertWithOnConflict("sessions", null, sessionVals, SQLiteDatabase.CONFLICT_IGNORE)

                    val turnVals = ContentValues().apply {
                        put("id", id)
                        put("session_id", sessionId)
                        put("speaker", speaker)
                        put("text", cleanText.take(4000))
                        put("created_at", createdAtMs)
                        put("local_vec", localVecBytes)
                    }
                    val inserted = db.insertWithOnConflict("turns", null, turnVals, SQLiteDatabase.CONFLICT_IGNORE)
                    if (inserted != -1L) {
                        val previewSnippet = if (speaker == "user") cleanText.take(140) else ""
                        db.execSQL(
                            """
                            UPDATE sessions
                            SET updated_at = CASE WHEN updated_at < ? THEN ? ELSE updated_at END,
                                turn_count = turn_count + 1,
                                preview = CASE WHEN preview = '' AND ? != '' THEN ? ELSE preview END
                            WHERE session_id = ?
                            """.trimIndent(),
                            arrayOf(createdAtMs, createdAtMs, previewSnippet, previewSnippet, sessionId)
                        )
                    }
                    pruneLocked(db, createdAtMs)
                    db.setTransactionSuccessful()
                } finally {
                    db.endTransaction()
                }
            } catch (e: Exception) {
                Log.w(TAG, "Failed saving phone transcript turn: ${e.message}")
            }
        }
    }

    /**
     * Attaches an async neural semantic embedding (256-dim normalized float vector) to a stored turn.
     */
    fun updateSemanticEmbedding(turnId: String, semanticVec: FloatArray) {
        if (turnId.isBlank() || semanticVec.isEmpty()) return
        val blob = LightVectorizer.toBytes(semanticVec)
        synchronized(lock) {
            try {
                val db = dbHelper.writableDatabase
                val values = ContentValues().apply { put("semantic_vec", blob) }
                db.update("turns", values, "id = ?", arrayOf(turnId))
            } catch (e: Exception) {
                Log.w(TAG, "Failed updating semantic vector: ${e.message}")
            }
        }
    }

    fun listSessions(limit: Int = 10): List<PhoneSessionSummary> {
        val safeLimit = limit.coerceIn(1, 50)
        synchronized(lock) {
            val out = mutableListOf<PhoneSessionSummary>()
            try {
                val db = dbHelper.readableDatabase
                db.rawQuery(
                    """
                    SELECT session_id, profile_name, started_at, updated_at, turn_count, preview,
                           starred, has_tool_calls, has_vision, archived
                    FROM sessions
                    WHERE turn_count > 0
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """.trimIndent(),
                    arrayOf(safeLimit.toString())
                ).use { cursor ->
                    while (cursor.moveToNext()) {
                        out.add(
                            PhoneSessionSummary(
                                sessionId = cursor.getString(0),
                                profileName = cursor.getString(1) ?: "",
                                startedAtMs = cursor.getLong(2),
                                updatedAtMs = cursor.getLong(3),
                                turnCount = cursor.getInt(4),
                                preview = cursor.getString(5) ?: "",
                                starred = cursor.getInt(6) != 0,
                                hasToolCalls = cursor.getInt(7) != 0,
                                hasVision = cursor.getInt(8) != 0,
                                archived = cursor.getInt(9) != 0
                            )
                        )
                    }
                }
            } catch (e: Exception) {
                Log.w(TAG, "Failed listing phone sessions: ${e.message}")
            }
            return out
        }
    }

    fun getSessionSummary(sessionId: String): PhoneSessionSummary? {
        if (sessionId.isBlank()) return null
        synchronized(lock) {
            return try {
                val db = dbHelper.readableDatabase
                db.rawQuery(
                    """
                    SELECT session_id, profile_name, started_at, updated_at, turn_count, preview,
                           starred, has_tool_calls, has_vision, archived
                    FROM sessions
                    WHERE session_id = ?
                    LIMIT 1
                    """.trimIndent(),
                    arrayOf(sessionId)
                ).use { cursor ->
                    if (cursor.moveToFirst()) {
                        PhoneSessionSummary(
                            sessionId = cursor.getString(0),
                            profileName = cursor.getString(1) ?: "",
                            startedAtMs = cursor.getLong(2),
                            updatedAtMs = cursor.getLong(3),
                            turnCount = cursor.getInt(4),
                            preview = cursor.getString(5) ?: "",
                            starred = cursor.getInt(6) != 0,
                            hasToolCalls = cursor.getInt(7) != 0,
                            hasVision = cursor.getInt(8) != 0,
                            archived = cursor.getInt(9) != 0
                        )
                    } else null
                }
            } catch (e: Exception) {
                Log.w(TAG, "Failed fetching session summary: ${e.message}")
                null
            }
        }
    }

    fun setStarred(sessionId: String, starred: Boolean): Boolean {
        if (sessionId.isBlank()) return false
        synchronized(lock) {
            return try {
                val db = dbHelper.writableDatabase
                val values = ContentValues().apply { put("starred", if (starred) 1 else 0) }
                db.update("sessions", values, "session_id = ?", arrayOf(sessionId)) > 0
            } catch (e: Exception) {
                Log.w(TAG, "Failed starring session: ${e.message}")
                false
            }
        }
    }

    fun markSessionFlags(
        sessionId: String,
        hasToolCalls: Boolean? = null,
        hasVision: Boolean? = null,
        archived: Boolean? = null
    ) {
        if (sessionId.isBlank()) return
        synchronized(lock) {
            try {
                val db = dbHelper.writableDatabase
                val values = ContentValues().apply {
                    if (hasToolCalls != null) put("has_tool_calls", if (hasToolCalls) 1 else 0)
                    if (hasVision != null) put("has_vision", if (hasVision) 1 else 0)
                    if (archived != null) put("archived", if (archived) 1 else 0)
                }
                if (values.size() > 0) {
                    db.update("sessions", values, "session_id = ?", arrayOf(sessionId))
                }
            } catch (e: Exception) {
                Log.w(TAG, "Failed updating session flags: ${e.message}")
            }
        }
    }

    /**
     * Returns turns for a specific session (supports "latest" or "previous" shorthand).
     */
    fun getSessionTranscript(
        sessionId: String,
        limit: Int = 60,
        activeSessionId: String? = null
    ): Pair<String?, List<PhoneTranscriptTurn>> {
        val safeLimit = limit.coerceIn(1, 200)
        synchronized(lock) {
            val resolvedId = resolveSessionIdLocked(sessionId, activeSessionId) ?: return Pair(null, emptyList())
            val turns = mutableListOf<PhoneTranscriptTurn>()
            try {
                val db = dbHelper.readableDatabase
                db.rawQuery(
                    """
                    SELECT id, session_id, speaker, text, created_at
                    FROM turns
                    WHERE session_id = ?
                    ORDER BY created_at ASC
                    LIMIT ?
                    """.trimIndent(),
                    arrayOf(resolvedId, safeLimit.toString())
                ).use { cursor ->
                    while (cursor.moveToNext()) {
                        turns.add(
                            PhoneTranscriptTurn(
                                id = cursor.getString(0),
                                sessionId = cursor.getString(1),
                                speaker = cursor.getString(2),
                                text = cursor.getString(3),
                                createdAtMs = cursor.getLong(4)
                            )
                        )
                    }
                }
            } catch (e: Exception) {
                Log.w(TAG, "Failed loading transcript for $resolvedId: ${e.message}")
            }
            return Pair(resolvedId, turns)
        }
    }

    /**
     * Hybrid semantic + lexical + character-trigram vector search across stored phone transcripts.
     */
    fun searchTranscripts(
        query: String,
        querySemanticVec: FloatArray? = null,
        limit: Int = 6,
        sessionId: String? = null,
        excludeSessionId: String? = null,
        activeSessionId: String? = null
    ): List<TranscriptSearchHit> {
        val cleanQuery = query.trim()
        if (cleanQuery.isEmpty()) return emptyList()
        val safeLimit = limit.coerceIn(1, 20)
        val queryLocalVec = LightVectorizer.embedLocal(cleanQuery)
        val nowMs = System.currentTimeMillis()

        synchronized(lock) {
            data class ScoredCandidate(
                val turn: PhoneTranscriptTurn,
                val score: Float,
                val usedSemantic: Boolean
            )

            val candidates = mutableListOf<ScoredCandidate>()
            try {
                val db = dbHelper.readableDatabase
                val whereClauses = mutableListOf<String>()
                val args = mutableListOf<String>()
                if (!sessionId.isNullOrBlank()) {
                    val resolvedFilter = resolveSessionIdLocked(sessionId, activeSessionId) ?: sessionId.trim()
                    whereClauses.add("session_id = ?")
                    args.add(resolvedFilter)
                } else if (!excludeSessionId.isNullOrBlank()) {
                    whereClauses.add("session_id != ?")
                    args.add(excludeSessionId.trim())
                }
                val whereSql = if (whereClauses.isNotEmpty()) "WHERE ${whereClauses.joinToString(" AND ")}" else ""
                args.add(SEARCH_SCAN_LIMIT.toString())

                db.rawQuery(
                    """
                    SELECT id, session_id, speaker, text, created_at, local_vec, semantic_vec
                    FROM turns
                    $whereSql
                    ORDER BY created_at DESC
                    LIMIT ?
                    """.trimIndent(),
                    args.toTypedArray()
                ).use { cursor ->
                    while (cursor.moveToNext()) {
                        val turn = PhoneTranscriptTurn(
                            id = cursor.getString(0),
                            sessionId = cursor.getString(1),
                            speaker = cursor.getString(2),
                            text = cursor.getString(3),
                            createdAtMs = cursor.getLong(4)
                        )
                        val localVec = LightVectorizer.fromBytes(cursor.getBlob(5))
                            ?: LightVectorizer.embedLocal(turn.text)
                        val semVec = if (querySemanticVec != null) {
                            LightVectorizer.fromBytes(cursor.getBlob(6))
                        } else null

                        val localSim = LightVectorizer.cosine(queryLocalVec, localVec).coerceAtLeast(0f)
                        val lexScore = LightVectorizer.lexicalScore(cleanQuery, turn.text)

                        // Gentle recency tie-breaker (max +0.06 for turns within the past few hours)
                        val ageHours = ((nowMs - turn.createdAtMs).coerceAtLeast(0L)) / 3_600_000.0
                        val recencyBonus = (0.06 * exp(-ageHours / 48.0)).toFloat()

                        val (combined, usedSem) = if (querySemanticVec != null && semVec != null) {
                            val semSim = LightVectorizer.cosine(querySemanticVec, semVec).coerceAtLeast(0f)
                            Pair(0.50f * semSim + 0.30f * lexScore + 0.20f * localSim + recencyBonus, true)
                        } else {
                            Pair(0.55f * lexScore + 0.45f * localSim + recencyBonus, false)
                        }

                        if (combined >= 0.14f) {
                            candidates.add(ScoredCandidate(turn, combined, usedSem))
                        }
                    }
                }

                val top = candidates
                    .sortedByDescending { it.score }
                    .take(safeLimit)

                return top.map { hit ->
                    val (before, after) = fetchAdjacentTurnsLocked(db, hit.turn.sessionId, hit.turn.createdAtMs, hit.turn.id)
                    TranscriptSearchHit(
                        turn = hit.turn,
                        score = hit.score,
                        usedSemanticVector = hit.usedSemantic,
                        contextBefore = before,
                        contextAfter = after
                    )
                }
            } catch (e: Exception) {
                Log.w(TAG, "Transcript search failed: ${e.message}")
                return emptyList()
            }
        }
    }

    /**
     * Compact recent transcript briefing injected at session start so Pax immediately
     * recalls the previous phone call even before running a search tool.
     */
    fun buildRecentBriefing(excludeSessionId: String? = null, maxChars: Int = 1200): String {
        synchronized(lock) {
            try {
                val db = dbHelper.readableDatabase
                val where = if (!excludeSessionId.isNullOrBlank()) "WHERE session_id != ?" else ""
                val args = if (!excludeSessionId.isNullOrBlank()) arrayOf(excludeSessionId, "12") else arrayOf("12")
                val recent = mutableListOf<PhoneTranscriptTurn>()
                db.rawQuery(
                    """
                    SELECT id, session_id, speaker, text, created_at
                    FROM turns
                    $where
                    ORDER BY created_at DESC
                    LIMIT ?
                    """.trimIndent(),
                    args
                ).use { cursor ->
                    while (cursor.moveToNext()) {
                        recent.add(
                            PhoneTranscriptTurn(
                                id = cursor.getString(0),
                                sessionId = cursor.getString(1),
                                speaker = cursor.getString(2),
                                text = cursor.getString(3),
                                createdAtMs = cursor.getLong(4)
                            )
                        )
                    }
                }
                if (recent.isEmpty()) return ""

                val timeFmt = SimpleDateFormat("MMM d HH:mm", Locale.US)
                val lines = recent.asReversed().map { t ->
                    val role = when (t.speaker) {
                        "user" -> "User"
                        "fleet_update" -> "Fleet"
                        else -> "Assistant"
                    }
                    "- [${timeFmt.format(Date(t.createdAtMs))}] $role: ${t.text.replace("\n", " ").take(200)}"
                }
                val joined = lines.joinToString("\n")
                return if (joined.length <= maxChars) joined else joined.takeLast(maxChars)
            } catch (e: Exception) {
                Log.w(TAG, "Failed building recent phone briefing: ${e.message}")
                return ""
            }
        }
    }

    fun getCounts(): Pair<Int, Int> {
        synchronized(lock) {
            return try {
                val db = dbHelper.readableDatabase
                val sessions = db.rawQuery("SELECT COUNT(*) FROM sessions WHERE turn_count > 0", null).use {
                    if (it.moveToFirst()) it.getInt(0) else 0
                }
                val turns = db.rawQuery("SELECT COUNT(*) FROM turns", null).use {
                    if (it.moveToFirst()) it.getInt(0) else 0
                }
                Pair(sessions, turns)
            } catch (_: Exception) {
                Pair(0, 0)
            }
        }
    }

    fun clearAll() {
        synchronized(lock) {
            try {
                val db = dbHelper.writableDatabase
                db.execSQL("DELETE FROM turns")
                db.execSQL("DELETE FROM sessions")
            } catch (e: Exception) {
                Log.w(TAG, "Failed clearing phone transcripts: ${e.message}")
            }
        }
    }

    /**
     * Produces a self-contained, integrity-verified SQLite snapshot at [targetFile].
     *
     * On API 30+ (SQLite 3.28+) this uses `VACUUM INTO ?` to atomically write a
     * compacted standalone database without WAL sidecars. On older Android versions
     * it acquires [lock], runs `PRAGMA wal_checkpoint(TRUNCATE)`, and copies the
     * database file. In both cases the resulting file is verified with
     * `PRAGMA integrity_check(1)` before returning success, and any partial or
     * invalid artifacts are deleted on failure.
     */
    fun createVerifiedSnapshot(targetFile: File): Result<DatabaseSnapshotResult> {
        synchronized(lock) {
            return try {
                targetFile.parentFile?.mkdirs()
                deleteSnapshotArtifacts(targetFile)

                val db = dbHelper.writableDatabase
                val method = snapshotMethodForSdk(Build.VERSION.SDK_INT)

                if (method == SNAPSHOT_METHOD_VACUUM_INTO) {
                    db.execSQL("VACUUM INTO ?", arrayOf(targetFile.absolutePath))
                } else {
                    db.rawQuery("PRAGMA wal_checkpoint(TRUNCATE)", null).use { cursor ->
                        cursor.moveToFirst()
                    }
                    val sourceFile = File(db.path)
                    if (!sourceFile.exists()) {
                        throw IllegalStateException("Source transcript database file not found at ${sourceFile.path}")
                    }
                    sourceFile.copyTo(targetFile, overwrite = true)
                }

                if (!targetFile.exists() || targetFile.length() <= 0L) {
                    throw IllegalStateException("Snapshot file was not created or is empty.")
                }

                val (integrityDetail, sessionCount, turnCount) = verifySnapshotFile(targetFile)
                val integrityOk = integrityDetail.equals("ok", ignoreCase = true)
                if (!integrityOk) {
                    throw IllegalStateException("SQLite integrity check failed: $integrityDetail")
                }

                // Clean up any journal/wal sidecars that may have been touched during verification
                deleteSnapshotSidecars(targetFile)

                Result.success(
                    DatabaseSnapshotResult(
                        file = targetFile,
                        sizeBytes = targetFile.length(),
                        method = method,
                        integrityOk = true,
                        integrityDetail = integrityDetail,
                        sessionCount = sessionCount,
                        turnCount = turnCount
                    )
                )
            } catch (e: Exception) {
                logWarn("Failed creating verified transcript DB snapshot: ${e.message}")
                deleteSnapshotArtifacts(targetFile)
                Result.failure(e)
            }
        }
    }

    private fun verifySnapshotFile(snapshotFile: File): Triple<String, Int, Int> {
        SQLiteDatabase.openDatabase(
            snapshotFile.absolutePath,
            null,
            SQLiteDatabase.OPEN_READONLY or SQLiteDatabase.NO_LOCALIZED_COLLATORS
        ).use { snapshotDb ->
            val integrity = snapshotDb.rawQuery("PRAGMA integrity_check(1)", null).use { c ->
                if (c.moveToFirst()) c.getString(0) ?: "unknown" else "empty"
            }
            val sessions = runCatching {
                snapshotDb.rawQuery("SELECT COUNT(*) FROM sessions WHERE turn_count > 0", null).use { c ->
                    if (c.moveToFirst()) c.getInt(0) else 0
                }
            }.getOrDefault(0)
            val turns = runCatching {
                snapshotDb.rawQuery("SELECT COUNT(*) FROM turns", null).use { c ->
                    if (c.moveToFirst()) c.getInt(0) else 0
                }
            }.getOrDefault(0)
            return Triple(integrity, sessions, turns)
        }
    }

    private fun deleteSnapshotSidecars(targetFile: File) {
        for (suffix in listOf("-wal", "-shm", "-journal")) {
            runCatching { File("${targetFile.path}$suffix").delete() }
        }
    }

    private fun deleteSnapshotArtifacts(targetFile: File) {
        runCatching { targetFile.delete() }
        deleteSnapshotSidecars(targetFile)
    }

    private fun resolveSessionIdLocked(requested: String, activeSessionId: String?): String? {
        val raw = requested.trim()
        if (raw.isEmpty()) return null
        val lower = raw.lowercase(Locale.US)
        if (lower == "current" || lower == "this" || lower == "active" || lower == "now") {
            if (!activeSessionId.isNullOrBlank()) {
                return activeSessionId
            }
            // Fall through to latest saved session when no active session id is supplied
        }
        if (lower == "current" || lower == "this" || lower == "active" || lower == "now" ||
            lower == "latest" || lower == "recent" || lower == "previous" || lower == "last"
        ) {
            val db = dbHelper.readableDatabase
            val excludeActive = (lower == "previous" || lower == "last") && !activeSessionId.isNullOrBlank()
            val sql = if (excludeActive) {
                "SELECT session_id FROM sessions WHERE turn_count > 0 AND session_id != ? ORDER BY updated_at DESC LIMIT 1"
            } else {
                "SELECT session_id FROM sessions WHERE turn_count > 0 ORDER BY updated_at DESC LIMIT 1"
            }
            val args = if (excludeActive) arrayOf(activeSessionId!!) else emptyArray()
            db.rawQuery(sql, args).use { c ->
                if (c.moveToFirst()) return c.getString(0)
            }
            return null
        }
        return raw
    }

    private fun fetchAdjacentTurnsLocked(
        db: SQLiteDatabase,
        sessionId: String,
        createdAtMs: Long,
        turnId: String
    ): Pair<PhoneTranscriptTurn?, PhoneTranscriptTurn?> {
        var before: PhoneTranscriptTurn? = null
        var after: PhoneTranscriptTurn? = null
        db.rawQuery(
            """
            SELECT id, session_id, speaker, text, created_at
            FROM turns
            WHERE session_id = ? AND created_at <= ? AND id != ?
            ORDER BY created_at DESC
            LIMIT 1
            """.trimIndent(),
            arrayOf(sessionId, createdAtMs.toString(), turnId)
        ).use { c ->
            if (c.moveToFirst()) {
                before = PhoneTranscriptTurn(c.getString(0), c.getString(1), c.getString(2), c.getString(3), c.getLong(4))
            }
        }
        db.rawQuery(
            """
            SELECT id, session_id, speaker, text, created_at
            FROM turns
            WHERE session_id = ? AND created_at >= ? AND id != ?
            ORDER BY created_at ASC
            LIMIT 1
            """.trimIndent(),
            arrayOf(sessionId, createdAtMs.toString(), turnId)
        ).use { c ->
            if (c.moveToFirst()) {
                after = PhoneTranscriptTurn(c.getString(0), c.getString(1), c.getString(2), c.getString(3), c.getLong(4))
            }
        }
        return Pair(before, after)
    }

    private fun pruneLocked(db: SQLiteDatabase, nowMs: Long) {
        val cutoff = nowMs - RETENTION_MS
        db.execSQL("DELETE FROM turns WHERE created_at < ?", arrayOf(cutoff))
        db.execSQL(
            """
            DELETE FROM turns WHERE id IN (
                SELECT id FROM turns ORDER BY created_at DESC LIMIT -1 OFFSET ?
            )
            """.trimIndent(),
            arrayOf(MAX_TURNS)
        )
        db.execSQL("DELETE FROM sessions WHERE session_id NOT IN (SELECT DISTINCT session_id FROM turns) AND updated_at < ?", arrayOf(cutoff))
    }
}
