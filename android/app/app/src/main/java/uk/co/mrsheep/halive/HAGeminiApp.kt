package uk.co.mrsheep.halive

import android.app.Application
import android.util.Log
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import uk.co.mrsheep.halive.core.CrashLogger
import uk.co.mrsheep.halive.core.DeviceIdentity
import uk.co.mrsheep.halive.core.DeviceIdentityStore
import uk.co.mrsheep.halive.core.FleetConfig
import uk.co.mrsheep.halive.core.GeminiConfig
import uk.co.mrsheep.halive.core.LocalProfileRepository
import uk.co.mrsheep.halive.core.ProfileService
import uk.co.mrsheep.halive.core.control.UiCommandBus
import uk.co.mrsheep.halive.services.SharedConfig
import uk.co.mrsheep.halive.services.bridge.FleetBridgeClient
import uk.co.mrsheep.halive.services.bridge.PaxRequestSigner
import uk.co.mrsheep.halive.services.glasses.AndroidGlassesCaptureFeedback
import uk.co.mrsheep.halive.services.glasses.GlassesBridgeTarget
import uk.co.mrsheep.halive.services.glasses.GlassesBridgeUploader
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
    var deviceIdentity: DeviceIdentity? = null
        private set

    private val _pairedBridges = MutableStateFlow<List<FleetConfig.PairedBridge>>(emptyList())
    val pairedBridges: StateFlow<List<FleetConfig.PairedBridge>> = _pairedBridges.asStateFlow()

    private val _enabledBridges = MutableStateFlow<List<FleetConfig.PairedBridge>>(emptyList())
    val enabledBridges: StateFlow<List<FleetConfig.PairedBridge>> = _enabledBridges.asStateFlow()

    /**
     * Convenience properties returning the primary (first enabled) bridge's URL/token
     * for single-endpoint fallbacks; prefer [enabledBridges] and [createBridgeClient].
     */
    val fleetBaseUrl: String?
        get() = _enabledBridges.value.firstOrNull()?.url
            ?: _pairedBridges.value.firstOrNull()?.url
    val fleetBearerToken: String?
        get() = _enabledBridges.value.firstOrNull()?.bearerToken?.takeIf { it.isNotBlank() }
            ?: _pairedBridges.value.firstOrNull()?.bearerToken?.takeIf { it.isNotBlank() }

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
            uploader = GlassesBridgeUploader(sharedHttpClient),
            targetsProvider = { getGlassesUploadTargets() },
            onDeliveryConfirmed = { captureId, _, _ ->
                glassesCaptureCoordinator.notifyDeliveryConfirmed(captureId)
            }
        )
    }

    fun getGlassesUploadTargets(): List<GlassesBridgeTarget> {
        return FleetConfig.getEnabledBridges(this).map { bridge ->
            GlassesBridgeTarget(
                bridgeId = bridge.bridgeId,
                bridgeName = bridge.name.ifBlank { bridge.bridgeId },
                baseUrl = bridge.url,
                bearerToken = bridge.bearerToken.takeIf { it.isNotBlank() },
                requestSigner = getFleetRequestSigner(bridge)
            )
        }
    }

    override fun onCreate() {
        super.onCreate()

        try {
            // Initialize crash logger FIRST to catch any initialization crashes
            CrashLogger.initialize(this)
            CrashLogger.clearLog(this)

            // Generate or restore persistent Android Ed25519 identity on first startup
            deviceIdentity = DeviceIdentityStore.getOrCreate(this)

            // Restore encrypted Fleet MCP bridge registry & Gemini API key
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
                    "enabledBridges=${_enabledBridges.value.size}, " +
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
        val paired = FleetConfig.getPairedBridges(this)
        val enabled = paired.filter { it.enabled && it.url.isNotBlank() }
        _pairedBridges.value = paired
        _enabledBridges.value = enabled
        val enabledNames = enabled.map { it.name.ifBlank { it.bridgeId } }
        uiCommandBus.updateState { snap ->
            snap.copy(
                enabledBridgesCount = enabled.size,
                enabledBridgeNames = enabledNames
            )
        }
    }

    fun updateFleetConfig(baseUrl: String, bearerToken: String?) {
        FleetConfig.saveConfig(this, baseUrl, bearerToken)
        reloadFleetConfig()
    }

    fun isFleetConfigured(): Boolean = FleetConfig.isConfigured(this)

    fun isHomeAssistantConfigured(): Boolean = isFleetConfigured()

    /**
     * Creates a [FleetBridgeClient] bound specifically to [bridge] with per-bridge Ed25519/Bearer auth.
     */
    fun createBridgeClient(bridge: FleetConfig.PairedBridge): FleetBridgeClient {
        val token = bridge.bearerToken.takeIf { it.isNotBlank() }
        return FleetBridgeClient(
            sharedHttpClient = sharedHttpClient,
            baseUrlProvider = { bridge.url },
            bearerTokenProvider = { token },
            incognitoProvider = { FleetConfig.incognito(this) },
            geminiApiKeyProvider = { GeminiConfig.getApiKey(this) },
            requestSignerProvider = { getFleetRequestSigner(bridge) },
            bridgeId = bridge.bridgeId,
            bridgeName = bridge.name.ifBlank { bridge.bridgeId }
        )
    }

    /**
     * Returns `(PairedBridge, FleetBridgeClient)` pairs for all currently enabled bridges.
     */
    fun getEnabledBridgeClients(): List<Pair<FleetConfig.PairedBridge, FleetBridgeClient>> {
        val enabled = FleetConfig.getEnabledBridges(this)
        return enabled.map { bridge -> bridge to createBridgeClient(bridge) }
    }

    /**
     * Returns a [FleetBridgeClient] for a specific [bridgeId], or null if not found.
     */
    fun getBridgeClientById(bridgeId: String): FleetBridgeClient? {
        val bridge = FleetConfig.getPairedBridge(this, bridgeId) ?: return null
        return createBridgeClient(bridge)
    }

    /**
     * Returns an Ed25519 [PaxRequestSigner] for outgoing HTTP/MCP requests to [bridge].
     */
    fun getFleetRequestSigner(bridge: FleetConfig.PairedBridge): PaxRequestSigner? {
        val shouldSign = bridge.bridgePubkey.isNotBlank() || bridge.bearerToken.isBlank()
        if (!shouldSign) return null
        val identity = deviceIdentity ?: DeviceIdentityStore.getOrCreate(this).also {
            deviceIdentity = it
        }
        return PaxRequestSigner(
            deviceId = identity.deviceId,
            seedBytes = identity.seedBytes
        )
    }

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
        if (pairedBridge != null) {
            return getFleetRequestSigner(pairedBridge)
        }
        val shouldSign = legacyBearerToken.isNullOrBlank()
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
