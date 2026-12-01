package uk.co.mrsheep.halive.services.glasses

import android.Manifest
import android.annotation.SuppressLint
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothManager
import android.content.Context
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.Build
import android.util.Log
import androidx.core.content.ContextCompat
import com.meta.wearable.dat.camera.Camera
import com.meta.wearable.dat.camera.Stream
import com.meta.wearable.dat.camera.addCamera
import com.meta.wearable.dat.camera.types.PhotoData
import com.meta.wearable.dat.camera.types.StreamConfiguration
import com.meta.wearable.dat.camera.types.StreamState
import com.meta.wearable.dat.camera.types.VideoQuality
import com.meta.wearable.dat.core.Wearables
import com.meta.wearable.dat.core.selectors.AutoDeviceSelector
import com.meta.wearable.dat.core.session.DeviceSessionState
import com.meta.wearable.dat.core.types.RegistrationState
import uk.co.mrsheep.halive.ui.settings.MetaGlassesUiFormatter
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Adapter interface to the official Meta Wearables Device Access Toolkit (DAT) SDK.
 *
 * Kept behind an interface so unit tests can inject deterministic fakes without
 * physical glasses hardware while production builds use [MetaWearablesSdkCameraBridge].
 */
interface MetaCameraAccessSdkBridge {
    fun isSdkPresent(): Boolean
    suspend fun captureSingleStill(device: PairedGlassesDevice): ByteArray?
}

/**
 * Production bridge to the official Meta Wearables Device Access Toolkit (DAT) SDK
 * (`com.meta.wearable:mwdat-core` + `com.meta.wearable:mwdat-camera`).
 *
 * Uses `Wearables.initialize`, `Wearables.createSession`, `DeviceSession.addCamera`,
 * `Stream.start`, and `Stream.capturePhoto` to capture a single still frame from
 * paired Ray-Ban Meta glasses and cleanly tears down the session afterward.
 */
class MetaWearablesSdkCameraBridge(
    private val context: Context
) : MetaCameraAccessSdkBridge {

    companion object {
        private const val TAG = "MetaWearablesSdkBridge"
        private const val SESSION_START_TIMEOUT_MS = 10_000L
        private const val STREAM_START_TIMEOUT_MS = 10_000L
        private const val CAPTURE_TIMEOUT_MS = 10_000L
        private const val JPEG_ENCODE_QUALITY = 92

        private val initialized = AtomicBoolean(false)

        fun ensureInitialized(context: Context): Boolean {
            if (initialized.get()) return true
            val result = Wearables.initialize(context.applicationContext)
            if (result.isSuccess) {
                initialized.set(true)
                return true
            }
            val err = result.errorOrNull()?.description ?: result.exceptionOrNull()?.message ?: "unknown error"
            Log.w(TAG, "Wearables.initialize failed: $err")
            return false
        }

        internal fun encodePhotoDataToJpeg(photoData: PhotoData): ByteArray? {
            return when (photoData) {
                is PhotoData.Bitmap -> compressBitmapToJpeg(photoData.bitmap)
                is PhotoData.HEIC -> decodeHeicBufferToJpeg(photoData.data)
                else -> null
            }
        }

        internal fun compressBitmapToJpeg(bitmap: Bitmap): ByteArray {
            val out = ByteArrayOutputStream()
            bitmap.compress(Bitmap.CompressFormat.JPEG, JPEG_ENCODE_QUALITY, out)
            return out.toByteArray()
        }

        internal fun extractByteBuffer(buffer: ByteBuffer): ByteArray {
            val dup = buffer.duplicate()
            val bytes = ByteArray(dup.remaining())
            dup.get(bytes)
            return bytes
        }

        private fun decodeHeicBufferToJpeg(buffer: ByteBuffer): ByteArray? {
            val raw = extractByteBuffer(buffer)
            if (raw.isEmpty()) return null
            val bitmap = BitmapFactory.decodeByteArray(raw, 0, raw.size)
            if (bitmap != null) {
                return try {
                    compressBitmapToJpeg(bitmap)
                } finally {
                    bitmap.recycle()
                }
            }
            return raw
        }
    }

    override fun isSdkPresent(): Boolean = true

    override suspend fun captureSingleStill(device: PairedGlassesDevice): ByteArray? =
        withContext(Dispatchers.IO) {
            if (!ensureInitialized(context)) {
                throw IllegalStateException("Meta Wearables SDK failed to initialize")
            }

            val regState = Wearables.registrationState.value
            if (regState != RegistrationState.REGISTERED) {
                throw IllegalStateException(
                    "Meta glasses device is unregistered (state=$regState). Open Pax Settings and tap 'Register Meta Glasses'."
                )
            }

            val sessionResult = Wearables.createSession(AutoDeviceSelector())
            val session = sessionResult.getOrNull() ?: throw IllegalStateException(
                "Failed to create Meta Wearables session: " +
                    (sessionResult.errorOrNull()?.description ?: sessionResult.exceptionOrNull()?.message ?: "unknown error")
            )

            var camera: Camera? = null
            var stream: Stream? = null
            try {
                session.start()
                val sessionState = withTimeout(SESSION_START_TIMEOUT_MS) {
                    session.state.first { state ->
                        state == DeviceSessionState.STARTED || state == DeviceSessionState.STOPPED
                    }
                }
                if (sessionState != DeviceSessionState.STARTED) {
                    throw IllegalStateException("Meta Wearables device session ended in state $sessionState for ${device.name}")
                }

                val cameraResult = session.addCamera(
                    StreamConfiguration(
                        videoQuality = VideoQuality.HIGH,
                        frameRate = 24
                    )
                )
                camera = cameraResult.getOrNull() ?: throw IllegalStateException(
                    "Failed to attach Meta Wearables camera: " +
                        (cameraResult.errorOrNull()?.description ?: cameraResult.exceptionOrNull()?.message ?: "unknown error")
                )

                stream = camera.stream
                val startResult = stream.start()
                if (startResult.isFailure) {
                    throw IllegalStateException(
                        "Failed to start Meta Wearables camera stream: " +
                            (startResult.errorOrNull()?.description ?: startResult.exceptionOrNull()?.message ?: "unknown error")
                    )
                }

                val streamState = withTimeout(STREAM_START_TIMEOUT_MS) {
                    stream.state.first { state ->
                        state == StreamState.STREAMING ||
                            state == StreamState.STOPPED ||
                            state == StreamState.CLOSED
                    }
                }
                if (streamState != StreamState.STREAMING) {
                    throw IllegalStateException("Meta Wearables camera stream entered state $streamState before capture")
                }

                val photoResult = withTimeout(CAPTURE_TIMEOUT_MS) {
                    stream.capturePhoto()
                }
                val photoData = photoResult.getOrNull() ?: throw IllegalStateException(
                    "Meta Wearables capturePhoto failed: " +
                        (photoResult.errorOrNull()?.description ?: photoResult.exceptionOrNull()?.message ?: "unknown error")
                )

                encodePhotoDataToJpeg(photoData)
            } catch (e: Exception) {
                Log.e(TAG, "Meta Wearables SDK capture failed for ${device.name}", e)
                throw e
            } finally {
                runCatching { stream?.stop() }
                runCatching { stream?.close() }
                runCatching { camera?.stop() }
                runCatching { camera?.close() }
                runCatching { session.stop() }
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
        sdkBridge = MetaWearablesSdkCameraBridge(context.applicationContext)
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
            val recovery = if (MetaGlassesUiFormatter.isUnregisteredErrorMessage(e.message)) {
                "No photo was taken. Your Meta glasses are not registered yet. Open Pax Settings and tap 'Register Meta Glasses' to link them in the Meta AI app, then try again."
            } else {
                "No photo was taken. Check your Meta glasses connection and try again."
            }
            GlassesCaptureResult.Failure(
                code = GlassesCaptureErrorCode.CAPTURE_FAILED,
                message = "Glasses capture failed: ${e.message ?: "unknown error"}",
                recoveryInstruction = recovery
            )
        }
    }
}
