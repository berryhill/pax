package uk.co.mrsheep.halive.services.glasses

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothManager
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import android.util.Log
import androidx.core.content.ContextCompat
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

/**
 * Adapter interface to the official Meta Wearables / Camera Access SDK surface.
 *
 * Kept behind an interface so:
 * 1. Offline/CI builds compile cleanly even when the private Meta Wearables Maven
 *    artifact is not configured in the build environment.
 * 2. When the Meta Wearables SDK classes are present on the runtime classpath,
 *    [ReflectionMetaCameraAccessBridge] invokes the official single-still capture API.
 * 3. Unit tests can inject deterministic fakes without physical glasses hardware.
 */
interface MetaCameraAccessSdkBridge {
    fun isSdkPresent(): Boolean
    suspend fun captureSingleStill(device: PairedGlassesDevice): ByteArray?
}

/**
 * Reflection bridge to the official Meta Wearables / Camera Access Android SDK.
 *
 * Probed entry points:
 * - `com.meta.wearable.dat.camera.CameraAccessClient` / `capturePhoto(Context)`
 * - `com.meta.wearable.dat.core.Wearables` / `captureStill(Context)`
 *
 * When the Meta Wearables SDK AAR is added to `app/build.gradle.kts`, this bridge
 * invokes it directly without requiring compile-time private repository credentials
 * for open-source or CI builds.
 */
class ReflectionMetaCameraAccessBridge(
    private val context: Context
) : MetaCameraAccessSdkBridge {

    companion object {
        private const val TAG = "MetaCameraSdkBridge"
        private val CANDIDATE_CLASSES = listOf(
            "com.meta.wearable.dat.camera.CameraAccessClient",
            "com.meta.wearable.dat.camera.MetaCameraAccess",
            "com.meta.wearable.dat.core.Wearables"
        )
    }

    override fun isSdkPresent(): Boolean {
        return resolveSdkClass() != null
    }

    override suspend fun captureSingleStill(device: PairedGlassesDevice): ByteArray? =
        withContext(Dispatchers.IO) {
            val sdkClass = resolveSdkClass() ?: return@withContext null
            try {
                // Attempt static/companion capturePhoto(Context) or captureStill(Context)
                val method = sdkClass.methods.firstOrNull { m ->
                    (m.name == "capturePhoto" || m.name == "captureStill") &&
                        m.parameterCount == 1 &&
                        Context::class.java.isAssignableFrom(m.parameterTypes[0])
                }
                if (method != null) {
                    val result = method.invoke(null, context.applicationContext)
                    return@withContext extractBytes(result)
                }
                Log.w(TAG, "Meta SDK class ${sdkClass.name} found but no matching capture method")
                null
            } catch (e: Exception) {
                Log.e(TAG, "Meta Camera Access SDK capture failed for ${device.name}", e)
                throw e
            }
        }

    private fun resolveSdkClass(): Class<*>? {
        for (className in CANDIDATE_CLASSES) {
            val found = runCatching { Class.forName(className) }.getOrNull()
            if (found != null) return found
        }
        return null
    }

    private fun extractBytes(result: Any?): ByteArray? {
        return when (result) {
            is ByteArray -> result
            null -> null
            else -> {
                val getter = result.javaClass.methods.firstOrNull {
                    (it.name == "getBytes" || it.name == "getJpegBytes" || it.name == "toByteArray") &&
                        it.parameterCount == 0
                }
                getter?.invoke(result) as? ByteArray
            }
        }
    }
}

/**
 * Android implementation of [GlassesEnvironmentChecker] that checks real Android
 * Bluetooth/Camera permissions and inspects bonded Bluetooth devices for paired
 * Ray-Ban Meta glasses.
 */
class AndroidGlassesEnvironmentChecker(
    private val context: Context
) : GlassesEnvironmentChecker {

    companion object {
        private val META_GLASSES_NAME_TOKENS = listOf(
            "ray-ban meta",
            "rayban meta",
            "rb meta",
            "meta glasses",
            "meta smart glasses",
            "ray-ban stories"
        )
    }

    override fun hasBluetoothPermission(): Boolean {
        val perm = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            Manifest.permission.BLUETOOTH_CONNECT
        } else {
            Manifest.permission.BLUETOOTH
        }
        return ContextCompat.checkSelfPermission(context, perm) == PackageManager.PERMISSION_GRANTED
    }

    override fun hasCameraPermission(): Boolean {
        return ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.CAMERA
        ) == PackageManager.PERMISSION_GRANTED
    }

    @SuppressLint("MissingPermission")
    override fun findMetaGlassesDevice(): PairedGlassesDevice? {
        if (!hasBluetoothPermission()) return null
        val btManager = context.getSystemService(Context.BLUETOOTH_SERVICE) as? BluetoothManager
            ?: return null
        val adapter = btManager.adapter ?: return null
        if (!adapter.isEnabled) return null

        val bonded = runCatching { adapter.bondedDevices }.getOrNull().orEmpty()
        val match = bonded.firstOrNull { device ->
            val name = runCatching { device.name }.getOrNull().orEmpty().lowercase()
            META_GLASSES_NAME_TOKENS.any { token -> name.contains(token) }
        } ?: return null

        val connected = isBluetoothDeviceConnected(match)
        return PairedGlassesDevice(
            name = runCatching { match.name }.getOrNull() ?: "Meta Glasses",
            address = match.address ?: "",
            isConnected = connected
        )
    }

    private fun isBluetoothDeviceConnected(device: BluetoothDevice): Boolean {
        return try {
            val method = device.javaClass.getMethod("isConnected")
            (method.invoke(device) as? Boolean) == true
        } catch (_: Exception) {
            false
        }
    }
}

/**
 * Production [GlassesCameraProvider] backed by Android Bluetooth/Camera permission checks
 * and [MetaCameraAccessSdkBridge] for single-still capture from paired Ray-Ban Meta glasses.
 */
class MetaGlassesCameraProvider(
    private val environmentChecker: GlassesEnvironmentChecker,
    private val sdkBridge: MetaCameraAccessSdkBridge
) : GlassesCameraProvider {

    constructor(context: Context) : this(
        environmentChecker = AndroidGlassesEnvironmentChecker(context.applicationContext),
        sdkBridge = ReflectionMetaCameraAccessBridge(context.applicationContext)
    )

    override suspend fun checkReadiness(): GlassesCaptureResult.Failure? {
        if (!environmentChecker.hasBluetoothPermission()) {
            return GlassesCaptureResult.Failure(
                code = GlassesCaptureErrorCode.BLUETOOTH_PERMISSION_DENIED,
                message = "Bluetooth permission is not granted.",
                recoveryInstruction = "No photo was taken. Grant Bluetooth permission for Pax in Android Settings so it can connect to your Meta glasses, then try again."
            )
        }
        if (!environmentChecker.hasCameraPermission()) {
            return GlassesCaptureResult.Failure(
                code = GlassesCaptureErrorCode.CAMERA_PERMISSION_DENIED,
                message = "Camera permission is not granted.",
                recoveryInstruction = "No photo was taken. Grant Camera permission for Pax in Android Settings and try again."
            )
        }
        val device = environmentChecker.findMetaGlassesDevice()
            ?: return GlassesCaptureResult.Failure(
                code = GlassesCaptureErrorCode.GLASSES_NOT_PAIRED,
                message = "No paired Meta glasses found.",
                recoveryInstruction = "No photo was taken. Pair your Ray-Ban Meta glasses with this Pixel via Bluetooth and the Meta AI app, then try again."
            )
        if (!device.isConnected) {
            return GlassesCaptureResult.Failure(
                code = GlassesCaptureErrorCode.GLASSES_DISCONNECTED,
                message = "Paired glasses '${device.name}' are currently disconnected.",
                recoveryInstruction = "No photo was taken. Turn on your ${device.name}, confirm they are connected to this Pixel, and try again."
            )
        }
        return null
    }

    override suspend fun captureStill(): GlassesCaptureResult {
        checkReadiness()?.let { return it }

        val device = environmentChecker.findMetaGlassesDevice()
            ?: return GlassesCaptureResult.Failure(
                code = GlassesCaptureErrorCode.GLASSES_DISCONNECTED,
                message = "Meta glasses disconnected before capture.",
                recoveryInstruction = "No photo was taken. Reconnect your Meta glasses to this Pixel and try again."
            )

        if (!sdkBridge.isSdkPresent()) {
            return GlassesCaptureResult.Failure(
                code = GlassesCaptureErrorCode.SDK_UNAVAILABLE,
                message = "Meta Camera Access SDK runtime is not bundled in this build.",
                recoveryInstruction = "No photo was taken. Install a Pax build with the official Meta Wearables Camera Access SDK enabled."
            )
        }

        return try {
            val bytes = sdkBridge.captureSingleStill(device)
            if (bytes == null || bytes.isEmpty()) {
                GlassesCaptureResult.Failure(
                    code = GlassesCaptureErrorCode.CAPTURE_FAILED,
                    message = "Meta glasses returned an empty still frame.",
                    recoveryInstruction = "No photo was taken. Make sure your glasses camera is unobstructed and connected, then try again."
                )
            } else {
                GlassesCaptureResult.Success(
                    rawJpegBytes = bytes,
                    deviceName = device.name
                )
            }
        } catch (e: Exception) {
            GlassesCaptureResult.Failure(
                code = GlassesCaptureErrorCode.CAPTURE_FAILED,
                message = "Glasses capture failed: ${e.message ?: "unknown error"}",
                recoveryInstruction = "No photo was taken. Check your Meta glasses connection and try again."
            )
        }
    }
}
