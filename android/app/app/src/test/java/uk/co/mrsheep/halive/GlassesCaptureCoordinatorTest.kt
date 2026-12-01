package uk.co.mrsheep.halive

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.async
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.boolean
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import uk.co.mrsheep.halive.core.AppLogger
import uk.co.mrsheep.halive.core.LogEntry
import uk.co.mrsheep.halive.core.Profile
import uk.co.mrsheep.halive.core.control.UiCommandBus
import uk.co.mrsheep.halive.services.AppToolExecutor
import uk.co.mrsheep.halive.services.ToolExecutor
import uk.co.mrsheep.halive.services.bridge.BridgeHealthResult
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryItem
import uk.co.mrsheep.halive.services.bridge.BridgeMemoryStatus
import uk.co.mrsheep.halive.services.bridge.BridgeSkillDetail
import uk.co.mrsheep.halive.services.bridge.BridgeSkillSummary
import uk.co.mrsheep.halive.services.control.AppControlRuntime
import uk.co.mrsheep.halive.services.control.LocalUiControlToolProvider
import uk.co.mrsheep.halive.services.control.RedactedSettingsSnapshot
import uk.co.mrsheep.halive.services.glasses.CaptureDeliveryStatus
import uk.co.mrsheep.halive.services.glasses.GlassesCameraProvider
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureCoordinator
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureErrorCode
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureFeedback
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureOutcome
import uk.co.mrsheep.halive.services.glasses.GlassesCapturePhase
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureResult
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureStore
import uk.co.mrsheep.halive.services.glasses.GlassesDeliveryScheduler
import uk.co.mrsheep.halive.services.glasses.GlassesEnvironmentChecker
import uk.co.mrsheep.halive.services.glasses.GlassesFrameCompressor
import uk.co.mrsheep.halive.services.glasses.GlassesLocalProcessor
import uk.co.mrsheep.halive.services.glasses.GlassesVoiceTrigger
import uk.co.mrsheep.halive.services.glasses.MetaCameraAccessSdkBridge
import uk.co.mrsheep.halive.services.glasses.MetaGlassesCameraProvider
import uk.co.mrsheep.halive.services.glasses.MetaWearablesSdkCameraBridge
import uk.co.mrsheep.halive.services.glasses.PairedGlassesDevice
import uk.co.mrsheep.halive.services.mcp.McpTool
import uk.co.mrsheep.halive.services.mcp.ToolCallResult
import java.io.File
import java.nio.charset.StandardCharsets
import java.util.concurrent.atomic.AtomicInteger

class GlassesCaptureCoordinatorTest {

    @get:Rule
    val tempFolder = TemporaryFolder()

    private class FakeGlassesCameraProvider(
        var nextResult: GlassesCaptureResult = GlassesCaptureResult.Success(
            rawJpegBytes = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 1, 2, 3, 0xFF.toByte(), 0xD9.toByte()),
            deviceName = "Ray-Ban Meta"
        ),
        var gate: CompletableDeferred<Unit>? = null
    ) : GlassesCameraProvider {
        val captureCalls = AtomicInteger(0)

        override suspend fun checkReadiness(): GlassesCaptureResult.Failure? {
            return nextResult as? GlassesCaptureResult.Failure
        }

        override suspend fun captureStill(): GlassesCaptureResult {
            captureCalls.incrementAndGet()
            gate?.await()
            return nextResult
        }
    }

    private class RecordingFeedback : GlassesCaptureFeedback {
        val acknowledged = mutableListOf<String>()
        val capturedLocally = mutableListOf<Pair<String, String>>()
        val deliveredToFleet = mutableListOf<Pair<String, String>>()
        val failures = mutableListOf<Pair<GlassesCaptureErrorCode, String>>()

        override fun onCaptureAcknowledged(captureId: String) {
            acknowledged.add(captureId)
        }

        override fun onCapturedLocally(captureId: String, spokenStatus: String) {
            capturedLocally.add(captureId to spokenStatus)
        }

        override fun onDeliveredToFleet(captureId: String, spokenStatus: String) {
            deliveredToFleet.add(captureId to spokenStatus)
        }

        override fun onCaptureFailed(code: GlassesCaptureErrorCode, recoveryInstruction: String) {
            failures.add(code to recoveryInstruction)
        }
    }

    private class RecordingScheduler(
        var throwOnEnqueue: Boolean = false
    ) : GlassesDeliveryScheduler {
        val enqueuedIds = mutableListOf<String>()
        override fun enqueueDelivery(captureId: String) {
            if (throwOnEnqueue) throw IllegalStateException("Fleet/scheduler unreachable")
            enqueuedIds.add(captureId)
        }

        override fun enqueuePendingDrain() {}
    }

    @Test
    fun `voice trigger matches Pax take a look and natural variations with optional caption`() {
        val m1 = GlassesVoiceTrigger.match("Pax, take a look")
        assertTrue(m1.matched)
        assertEquals(null, m1.spokenCaption)

        val m2 = GlassesVoiceTrigger.match("Hey Pax take a look at this landing page.")
        assertTrue(m2.matched)
        assertEquals("this landing page", m2.spokenCaption)

        val m3 = GlassesVoiceTrigger.match("take a look at the wiring diagram")
        assertTrue(m3.matched)
        assertEquals("the wiring diagram", m3.spokenCaption)

        val m4 = GlassesVoiceTrigger.match("take a photo with my glasses of this whiteboard")
        assertTrue(m4.matched)
        assertEquals("this whiteboard", m4.spokenCaption)

        assertFalse(GlassesVoiceTrigger.match("what is the weather today").matched)
        assertFalse(GlassesVoiceTrigger.match("").matched)
    }

    @Test
    fun `deduplicates concurrent in-flight ASR finals and repeated triggers within cooldown`() = runBlocking {
        val cacheDir = tempFolder.newFolder("cache")
        val store = GlassesCaptureStore(cacheDir)
        val gate = CompletableDeferred<Unit>()
        val camera = FakeGlassesCameraProvider(gate = gate)
        val feedback = RecordingFeedback()
        val scheduler = RecordingScheduler()
        var nowMs = 1_000_000L
        val seq = AtomicInteger(1)

        val coordinator = GlassesCaptureCoordinator(
            cameraProvider = camera,
            localProcessor = GlassesLocalProcessor(store = store, compressor = GlassesFrameCompressor { bytes, _, _, _ -> bytes }),
            outboxScheduler = scheduler,
            store = store,
            feedback = feedback,
            cooldownMs = 4_000L,
            clockMs = { nowMs },
            idGenerator = { "cap_${seq.getAndIncrement()}" }
        )

        // Start first capture (blocked on gate)
        val firstJob = async { coordinator.requestCapture(spokenCaption = "check this design", source = "voice_transcript") }
        // Yield until first capture enters cameraProvider
        while (camera.captureCalls.get() == 0) {
            kotlinx.coroutines.yield()
        }

        // Duplicate concurrent trigger while in-flight
        val dupInFlight = coordinator.requestCapture(spokenCaption = "check this design", source = "local_tool")
        assertTrue(dupInFlight is GlassesCaptureOutcome.DeduplicatedInFlight)
        assertTrue(dupInFlight.deduplicated)
        assertEquals("cap_1", dupInFlight.captureId)
        assertEquals(1, camera.captureCalls.get())

        // Release first capture
        gate.complete(Unit)
        val firstOutcome = firstJob.await()
        assertTrue(firstOutcome is GlassesCaptureOutcome.CapturedLocally)
        assertEquals("cap_1", firstOutcome.captureId)
        assertEquals("captured_locally", firstOutcome.localStatus)
        assertEquals("pending_fleet_delivery", firstOutcome.deliveryStatus)
        assertTrue(firstOutcome.spokenFeedback.contains("Captured locally", ignoreCase = true))
        assertTrue(firstOutcome.spokenFeedback.contains("not yet delivered", ignoreCase = true))

        // Duplicate trigger within 4s cooldown window (nowMs + 2500ms)
        nowMs += 2_500L
        val dupCooldown = coordinator.requestCapture(spokenCaption = "check this design", source = "voice_transcript")
        assertTrue(dupCooldown is GlassesCaptureOutcome.DeduplicatedRecent)
        assertTrue(dupCooldown.deduplicated)
        assertEquals("cap_1", dupCooldown.captureId)
        assertEquals(1, camera.captureCalls.get())
        assertEquals(listOf("cap_1"), scheduler.enqueuedIds)

        // Delivery confirmation updates status to delivered_to_fleet
        coordinator.notifyDeliveryConfirmed("cap_1")
        assertEquals(GlassesCapturePhase.DELIVERED_TO_FLEET, coordinator.statusFlow.value?.phase)
        assertEquals(1, feedback.deliveredToFleet.size)

        // After cooldown expires (nowMs + 5000ms), a new capture succeeds with a new captureId
        nowMs += 5_000L
        camera.gate = null
        val secondOutcome = coordinator.requestCapture(spokenCaption = "second angle", source = "voice_transcript")
        assertTrue(secondOutcome is GlassesCaptureOutcome.CapturedLocally)
        assertEquals("cap_2", secondOutcome.captureId)
        assertNotEquals(firstOutcome.captureId, secondOutcome.captureId)
        assertEquals(2, camera.captureCalls.get())
    }

    @Test
    fun `local tool capture_glasses_photo executes locally with syncToBridge false when fleet is unreachable`() = runBlocking {
        val cacheDir = tempFolder.newFolder("offline_cache")
        val store = GlassesCaptureStore(cacheDir)
        val camera = FakeGlassesCameraProvider()
        val feedback = RecordingFeedback()
        // Simulate offline/broken scheduler so we verify local capture still completes
        val offlineScheduler = RecordingScheduler(throwOnEnqueue = true)

        val coordinator = GlassesCaptureCoordinator(
            cameraProvider = camera,
            localProcessor = GlassesLocalProcessor(store = store, compressor = GlassesFrameCompressor { bytes, _, _, _ -> bytes }),
            outboxScheduler = offlineScheduler,
            store = store,
            feedback = feedback,
            idGenerator = { "cap_offline_1" }
        )

        val runtime = object : AppControlRuntime {
            override val uiCommandBus = UiCommandBus()
            override fun getKnownSecrets() = emptyList<String>()
            override fun getLogs() = emptyList<LogEntry>()
            override fun triggerBargeIn() = true
            override fun sendQuickMessage(text: String) = true
            override fun archiveTranscript() = true
            override suspend fun captureGlassesPhoto(caption: String?) = coordinator.requestCapture(caption, "local_tool")
            override suspend fun getMemoryStatus() = Result.failure<BridgeMemoryStatus>(IllegalStateException("offline"))
            override suspend fun setBridgeMemoryEnabled(enabled: Boolean) = Result.failure<BridgeMemoryStatus>(IllegalStateException("offline"))
            override suspend fun listMemoryItems(query: String, limit: Int) = Result.failure<List<BridgeMemoryItem>>(IllegalStateException("offline"))
            override suspend fun forgetMemoryItem(itemId: String) = Result.failure<Boolean>(IllegalStateException("offline"))
            override suspend fun listSkills(query: String?, locality: String?) = Result.failure<List<BridgeSkillSummary>>(IllegalStateException("offline"))
            override suspend fun inspectSkill(skillName: String) = Result.failure<BridgeSkillDetail>(IllegalStateException("offline"))
            override fun listProfiles() = emptyList<Profile>()
            override fun getActiveProfileId(): String? = null
            override suspend fun createProfile(name: String, voice: String?, model: String?, systemPrompt: String?, thinkingLevel: String?) = Profile(id = "1", name = name)
            override suspend fun updateProfile(profile: Profile, name: String?, voice: String?, model: String?, systemPrompt: String?, thinkingLevel: String?, allowInterruptions: Boolean?, transcriptionLogging: Boolean?, autoStartChat: Boolean?, toolFilterMode: uk.co.mrsheep.halive.core.ToolFilterMode?, skillActivationMode: uk.co.mrsheep.halive.core.SkillActivationMode?) = profile
            override suspend fun duplicateProfile(profileId: String, newName: String) = Profile(id = "2", name = newName)
            override suspend fun deleteProfile(profileId: String) = false
            override suspend fun toggleProfileSkill(profile: Profile, skillName: String, mode: String) = profile
            override fun getSettingsSnapshot() = RedactedSettingsSnapshot("dark", 1, 1, listOf("ws1"), false, true, false, false, "balanced", "high", "normal", false, false, false, 0)
            override fun updateWakeWordSettings(enabled: Boolean?, mode: String?) = ""
            override fun updateCameraSettings(resolution: String?, frameRate: String?) = ""
            override fun manageQuickMessages(action: String, label: String?, message: String?, id: String?) = Result.success("")
            override suspend fun testBridgeConnection() = Result.failure<BridgeHealthResult>(IllegalStateException("offline"))
            override fun toggleDebugOption(option: String, enabled: Boolean) = Result.success("")
        }

        val localTools = LocalUiControlToolProvider.buildAll(runtime)
        assertTrue(localTools.containsKey("capture_glasses_photo"))

        var observedSyncToBridge: Boolean? = null
        val fakeLogger = object : AppLogger {
            override fun addLogEntry(entry: LogEntry) {}
            override fun addToolCallToTranscript(toolName: String, targetName: String?, parameters: String, success: Boolean, result: String) {}
            override fun addUserTranscription(chunk: String) {}
            override fun addModelTranscription(chunk: String, isThought: Boolean) {}
            override suspend fun flushPendingVoiceTurnAndSync(syncToBridge: Boolean, timeoutMs: Long) {
                observedSyncToBridge = syncToBridge
            }
        }
        val unreachableBridgeExecutor = object : ToolExecutor {
            override suspend fun callTool(name: String, arguments: Map<String, kotlinx.serialization.json.JsonElement>): ToolCallResult {
                throw AssertionError("Remote bridge executor must not be called for local glasses capture")
            }
            override suspend fun getTools(): List<McpTool> = emptyList()
        }

        val appExecutor = AppToolExecutor(
            toolExecutor = unreachableBridgeExecutor,
            logger = fakeLogger,
            setUIState = {},
            localTools = localTools
        )

        val result = appExecutor.callTool(
            "capture_glasses_photo",
            mapOf("caption" to JsonPrimitive("checkout page header"))
        )
        assertFalse(result.isError == true)
        assertEquals(false, observedSyncToBridge)

        val json = Json.parseToJsonElement(result.content.first().text!!).jsonObject
        assertTrue(json["ok"]!!.jsonPrimitive.boolean)
        assertEquals("cap_offline_1", json["capture_id"]!!.jsonPrimitive.content)
        assertEquals("captured_locally", json["local_status"]!!.jsonPrimitive.content)
        assertEquals("pending_fleet_delivery", json["delivery_status"]!!.jsonPrimitive.content)

        // Verify local files exist in app-private cache under matching captureId
        assertTrue(store.imageFile("cap_offline_1").exists())
        assertTrue(store.captionFile("cap_offline_1").exists())
        assertEquals("checkout page header", store.captionFile("cap_offline_1").readText(StandardCharsets.UTF_8))
    }

    @Test
    fun `pre-flight failures return recovery instructions and write zero files to disk`() = runBlocking {
        val cacheDir = tempFolder.newFolder("preflight_cache")
        val store = GlassesCaptureStore(cacheDir)

        fun buildProvider(
            btPerm: Boolean = true,
            camPerm: Boolean = true,
            device: PairedGlassesDevice? = PairedGlassesDevice("Ray-Ban Meta", "AA:BB:CC:DD:EE:FF", isConnected = true),
            sdkPresent: Boolean = true,
            sdkBytes: ByteArray? = byteArrayOf(1, 2, 3)
        ): MetaGlassesCameraProvider {
            val checker = object : GlassesEnvironmentChecker {
                override fun hasBluetoothPermission() = btPerm
                override fun hasCameraPermission() = camPerm
                override fun findMetaGlassesDevice() = device
            }
            val bridge = object : MetaCameraAccessSdkBridge {
                override fun isSdkPresent() = sdkPresent
                override suspend fun captureSingleStill(device: PairedGlassesDevice) = sdkBytes
            }
            return MetaGlassesCameraProvider(checker, bridge)
        }

        val cases = listOf(
            buildProvider(btPerm = false) to GlassesCaptureErrorCode.BLUETOOTH_PERMISSION_DENIED,
            buildProvider(camPerm = false) to GlassesCaptureErrorCode.CAMERA_PERMISSION_DENIED,
            buildProvider(device = null) to GlassesCaptureErrorCode.GLASSES_NOT_PAIRED,
            buildProvider(device = PairedGlassesDevice("Ray-Ban Meta", "AA:BB", isConnected = false)) to GlassesCaptureErrorCode.GLASSES_DISCONNECTED,
            buildProvider(sdkPresent = false) to GlassesCaptureErrorCode.SDK_UNAVAILABLE
        )

        for ((provider, expectedCode) in cases) {
            val coordinator = GlassesCaptureCoordinator(
                cameraProvider = provider,
                localProcessor = GlassesLocalProcessor(store = store),
                outboxScheduler = RecordingScheduler(),
                store = store,
                feedback = RecordingFeedback()
            )
            val outcome = coordinator.requestCapture(spokenCaption = "test")
            assertTrue(outcome is GlassesCaptureOutcome.Failed)
            val failed = outcome as GlassesCaptureOutcome.Failed
            assertEquals(expectedCode, failed.code)
            assertTrue(failed.recoveryInstruction.contains("No photo was taken", ignoreCase = true))
            assertTrue("No files should be written on pre-flight failure", store.rootDir.listFiles().isNullOrEmpty())
        }

        // Happy path with fake MetaCameraAccessSdkBridge
        val expectedBytes = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0x42, 0xFF.toByte(), 0xD9.toByte())
        val happyProvider = buildProvider(sdkBytes = expectedBytes)
        val happyResult = happyProvider.captureStill()
        assertTrue(happyResult is GlassesCaptureResult.Success)
        assertArrayEquals(expectedBytes, (happyResult as GlassesCaptureResult.Success).rawJpegBytes)
    }

    @Test
    fun `local processor compresses JPEG, pairs UTF-8 caption with matching captureId, and persists CAPTURED metadata`() = runBlocking {
        val cacheDir = tempFolder.newFolder("proc_cache")
        val store = GlassesCaptureStore(cacheDir)
        val rawBytes = ByteArray(4096) { 0x5A }
        val compressedBytes = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0x11, 0x22, 0xFF.toByte(), 0xD9.toByte())

        var compressorInvoked = false
        var observedRotation = -1
        val processor = GlassesLocalProcessor(
            store = store,
            compressor = GlassesFrameCompressor { input, maxDim, rot, quality ->
                compressorInvoked = true
                observedRotation = rot
                assertArrayEquals(rawBytes, input)
                assertEquals(1280, maxDim)
                assertEquals(82, quality)
                compressedBytes
            },
            retryTtlMs = 3_600_000L
        )

        val nowMs = 1_700_000_000_000L
        val utf8Caption = "Diseño de interfaz — 日本語テスト 🚀"
        val processed = processor.processAndStore(
            captureId = "cap_utf8_42",
            rawJpegBytes = rawBytes,
            rotationDegrees = 90,
            spokenPrompt = utf8Caption,
            nowMs = nowMs
        )

        assertTrue(compressorInvoked)
        assertEquals(90, observedRotation)
        assertEquals("cap_utf8_42.jpg", processed.imageFile.name)
        assertEquals("cap_utf8_42.txt", processed.captionFile.name)
        assertTrue(processed.imageFile.canonicalPath.startsWith(File(cacheDir, "glasses_captures").canonicalPath))
        assertArrayEquals(compressedBytes, processed.imageFile.readBytes())
        assertEquals(utf8Caption, processed.captionFile.readText(StandardCharsets.UTF_8))

        val persisted = store.readRecord("cap_utf8_42")
        assertNotNull(persisted)
        assertEquals(CaptureDeliveryStatus.CAPTURED, persisted!!.status)
        assertEquals(nowMs, persisted.createdAtMs)
        assertEquals(nowMs + 3_600_000L, persisted.expiresAtMs)
        assertEquals(0, persisted.retryCount)

        // Fallback caption when no spoken prompt is provided
        val fallback = processor.processAndStore(
            captureId = "cap_fallback_43",
            rawJpegBytes = rawBytes,
            spokenPrompt = null,
            nowMs = nowMs
        )
        assertTrue(fallback.captionFile.readText(StandardCharsets.UTF_8).contains("Meta glasses snapshot"))
    }

    @Test
    fun `MetaWearablesSdkCameraBridge bundles real Wearables SDK and extracts ByteBuffer safely`() {
        val mockContext = org.mockito.Mockito.mock(android.content.Context::class.java)
        val bridge = MetaWearablesSdkCameraBridge(mockContext)
        assertTrue(bridge.isSdkPresent())

        val source = byteArrayOf(0x01, 0x02, 0x03, 0x04)
        val buffer = java.nio.ByteBuffer.wrap(source)
        val extracted = MetaWearablesSdkCameraBridge.extractByteBuffer(buffer)
        assertArrayEquals(source, extracted)
        assertEquals(0, buffer.position())
    }
}
