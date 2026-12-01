package uk.co.mrsheep.halive

import android.app.Application
import android.util.Log
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import uk.co.mrsheep.halive.core.CrashLogger
import uk.co.mrsheep.halive.core.DeviceIdentity
import uk.co.mrsheep.halive.core.DeviceIdentityStore
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.GlassesSshConfig
import uk.co.mrsheep.halive.core.LocalProfileRepository
import uk.co.mrsheep.halive.core.ProfileService
import uk.co.mrsheep.halive.core.control.UiCommandBus
import uk.co.mrsheep.halive.services.SharedConfig
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import uk.co.mrsheep.halive.services.glasses.AndroidGlassesCaptureFeedback
import uk.co.mrsheep.halive.services.glasses.AtomicGlassesSshUploader
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureCoordinator
import uk.co.mrsheep.halive.services.glasses.GlassesCaptureStore
import uk.co.mrsheep.halive.services.glasses.GlassesLocalProcessor
import uk.co.mrsheep.halive.services.glasses.GlassesOutboxProcessor
import uk.co.mrsheep.halive.services.glasses.MetaGlassesCameraProvider
import uk.co.mrsheep.halive.services.glasses.MetaWearablesSdkCameraBridge
import uk.co.mrsheep.halive.services.glasses.WorkManagerGlassesDeliveryScheduler
import uk.co.mrsheep.halive.services.mcp.McpTool
import java.util.concurrent.TimeUnit

class HAGeminiApp : Application() {
    /**
     * Shared OkHttpClient for the entire app.
     * All HTTP clients should derive from this using newBuilder() to share
     * connection pools, thread pools, and benefit from TLS session resumption.
     */
    val sharedHttpClient: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(30, TimeUnit.SECONDS)
            .build()
    }

    var lastAvailableTools: List<String>? = null
    var fleetBaseUrl: String? = null
        private set
    var fleetBearerToken: String? = null
        private set
    var deviceIdentity: DeviceIdentity? = null
        private set

    // Compatibility alias for existing callers
    val haUrl: String?
        get() = fleetBaseUrl

    lateinit var profileService: ProfileService
        private set

    val uiCommandBus: UiCommandBus = UiCommandBus()

    val glassesCaptureStore: GlassesCaptureStore by lazy {
        GlassesCaptureStore(cacheDir)
    }

    val glassesCaptureCoordinator: GlassesCaptureCoordinator by lazy {
        GlassesCaptureCoordinator(
            cameraProvider = MetaGlassesCameraProvider(this),
            localProcessor = GlassesLocalProcessor(store = glassesCaptureStore),
            outboxScheduler = WorkManagerGlassesDeliveryScheduler(this),
            store = glassesCaptureStore,
            feedback = AndroidGlassesCaptureFeedback(this)
        )
    }

    val glassesOutboxProcessor: GlassesOutboxProcessor by lazy {
        GlassesOutboxProcessor(
            store = glassesCaptureStore,
            uploader = AtomicGlassesSshUploader(),
            settingsProvider = { GlassesSshConfig.getSettings(this) },
            onDeliveryConfirmed = { captureId, _, _ ->
                glassesCaptureCoordinator.notifyDeliveryConfirmed(captureId)
            }
        )
    }

    override fun onCreate() {
        super.onCreate()

        try {
            // Initialize crash logger FIRST to catch any initialization crashes
            CrashLogger.initialize(this)
            CrashLogger.clearLog(this)

            // Generate or restore persistent Android Ed25519 identity on first startup
            deviceIdentity = DeviceIdentityStore.getOrCreate(this)

            // Restore encrypted Fleet MCP bridge config & Gemini API key
            reloadFleetConfig()
            GeminiConfig.initialize(this)

            // Initialize Meta Wearables DAT SDK once per process (non-fatal if Meta AI app absent)
            runCatching {
                MetaWearablesSdkCameraBridge.ensureInitialized(this)
            }.onFailure { e ->
                Log.w(TAG, "Meta Wearables SDK initialization skipped: ${e.message}")
            }

            // Initialize ProfileService with local repository
            val localRepo = LocalProfileRepository(this)
            profileService = ProfileService(this, localRepo)

            // Initialize local profiles and ensure default exists
            runBlocking {
                profileService.initialize()
                profileService.ensureDefaultProfileExists()
            }

            val geminiConfigured = GeminiConfig.isConfigured(this)
            val fleetConfigured = isFleetConfigured()
            Log.d(
                TAG,
                "Startup complete: GeminiConfig.isConfigured=$geminiConfigured, " +
                    "FleetConfig.isConfigured=$fleetConfigured, " +
                    "profiles=${profileService.getAllProfiles().size}"
            )
        } catch (e: Exception) {
            Log.e(TAG, "FATAL: App initialization failed", e)
            try {
                CrashLogger.logException(this, "App initialization failed", e)
            } catch (_: Exception) {
            }
            throw e
        }
    }

    fun reloadFleetConfig() {
        fleetBaseUrl = FleetConfig.getBaseUrl(this)
        fleetBearerToken = FleetConfig.getBearerToken(this)
    }

    fun updateFleetConfig(baseUrl: String, bearerToken: String?) {
        FleetConfig.saveConfig(this, baseUrl, bearerToken)
        reloadFleetConfig()
    }

    fun isFleetConfigured(): Boolean = FleetConfig.isConfigured(this)

    fun isHomeAssistantConfigured(): Boolean = isFleetConfigured()

    /**
     * Returns an Ed25519 [PaxRequestSigner] for outgoing bridge HTTP and MCP requests.
     *
     * Signs whenever [targetUrl] belongs to a QR-paired bridge or no legacy Bearer token
     * is configured; returns null only for un-paired legacy Bearer-only endpoints so
     * transition-mode Bearer auth continues to work.
     */
    fun getFleetRequestSigner(
        targetUrl: String? = fleetBaseUrl,
        legacyBearerToken: String? = fleetBearerToken
    ): PaxRequestSigner? {
        val pairedBridge = FleetConfig.findBridgeByUrl(this, targetUrl)
            ?: FleetConfig.getActiveBridge(this)?.takeIf {
                targetUrl.isNullOrBlank() || it.url.trimEnd('/') == targetUrl.trim().trimEnd('/')
            }
        val shouldSign = pairedBridge != null || legacyBearerToken.isNullOrBlank()
        if (!shouldSign) return null
        val identity = deviceIdentity ?: DeviceIdentityStore.getOrCreate(this).also {
            deviceIdentity = it
        }
        return PaxRequestSigner(
            deviceId = identity.deviceId,
            seedBytes = identity.seedBytes
        )
    }

    fun updateToolCache(tools: List<McpTool>) {
        lastAvailableTools = tools.map { it.name }.sorted()
    }

    suspend fun fetchSharedConfig(): SharedConfig? = null

    fun isSharedConfigAvailable(): Boolean = false

    companion object {
        private const val TAG = "HAGeminiApp"
    }
}
