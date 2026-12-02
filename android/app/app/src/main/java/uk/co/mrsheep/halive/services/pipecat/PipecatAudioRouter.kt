package uk.co.mrsheep.halive.services.pipecat

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.util.Log

/**
 * Manages Android communication audio mode, hardware AEC/Bluetooth SCO & BLE headset routing,
 * and Wi-Fi / cellular network transition observation for Lane 2 WebRTC sessions.
 */
class PipecatAudioRouter(
    private val context: Context,
    private val onNetworkChanged: ((String) -> Unit)? = null
) {
    private val audioManager = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
    private val connectivityManager =
        context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager

    private var previousAudioMode: Int = AudioManager.MODE_NORMAL
    private var previousSpeakerphone: Boolean = false
    private var audioFocusRequest: AudioFocusRequest? = null
    private var networkCallback: ConnectivityManager.NetworkCallback? = null
    private var started = false
    private var lastNetworkId: String? = null

    fun start() {
        if (started) return
        started = true
        configureCommunicationAudio()
        registerNetworkMonitor()
    }

    fun stop() {
        if (!started) return
        started = false
        unregisterNetworkMonitor()
        restoreAudio()
    }

    private fun configureCommunicationAudio() {
        val am = audioManager ?: return
        try {
            previousAudioMode = am.mode
            @Suppress("DEPRECATION")
            previousSpeakerphone = am.isSpeakerphoneOn

            val focusAttrs = AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build()
            val focusReq = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_EXCLUSIVE)
                .setAudioAttributes(focusAttrs)
                .setAcceptsDelayedFocusGain(false)
                .setOnAudioFocusChangeListener { change ->
                    Log.d(TAG, "Audio focus changed: $change")
                }
                .build()
            audioFocusRequest = focusReq
            am.requestAudioFocus(focusReq)

            am.mode = AudioManager.MODE_IN_COMMUNICATION

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                val devices = am.availableCommunicationDevices
                val preferred = devices.firstOrNull {
                    it.type == AudioDeviceInfo.TYPE_BLE_HEADSET
                } ?: devices.firstOrNull {
                    it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO
                } ?: devices.firstOrNull {
                    it.type == AudioDeviceInfo.TYPE_WIRED_HEADSET ||
                        it.type == AudioDeviceInfo.TYPE_USB_HEADSET
                } ?: devices.firstOrNull {
                    it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER
                }

                if (preferred != null) {
                    val ok = am.setCommunicationDevice(preferred)
                    Log.i(TAG, "Selected communication device type=${preferred.type} ok=$ok")
                }
            } else {
                @Suppress("DEPRECATION")
                if (am.isBluetoothScoAvailableOffCall) {
                    @Suppress("DEPRECATION")
                    am.startBluetoothSco()
                    @Suppress("DEPRECATION")
                    am.isBluetoothScoOn = true
                } else {
                    @Suppress("DEPRECATION")
                    am.isSpeakerphoneOn = true
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Failed configuring communication audio routing: ${e.message}")
        }
    }

    private fun restoreAudio() {
        val am = audioManager ?: return
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                am.clearCommunicationDevice()
            } else {
                @Suppress("DEPRECATION")
                if (am.isBluetoothScoOn) {
                    @Suppress("DEPRECATION")
                    am.isBluetoothScoOn = false
                    @Suppress("DEPRECATION")
                    am.stopBluetoothSco()
                }
                @Suppress("DEPRECATION")
                am.isSpeakerphoneOn = previousSpeakerphone
            }
            am.mode = previousAudioMode
            audioFocusRequest?.let { am.abandonAudioFocusRequest(it) }
            audioFocusRequest = null
        } catch (e: Exception) {
            Log.w(TAG, "Failed restoring audio routing: ${e.message}")
        }
    }

    private fun registerNetworkMonitor() {
        val cm = connectivityManager ?: return
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                val id = network.toString()
                val prev = lastNetworkId
                lastNetworkId = id
                if (prev != null && prev != id) {
                    val caps = cm.getNetworkCapabilities(network)
                    val label = when {
                        caps?.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) == true -> "wifi"
                        caps?.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) == true -> "cellular"
                        caps?.hasTransport(NetworkCapabilities.TRANSPORT_VPN) == true -> "vpn"
                        else -> "network"
                    }
                    Log.i(TAG, "Active network switched ($prev -> $id, transport=$label)")
                    onNetworkChanged?.invoke(label)
                }
            }

            override fun onLost(network: Network) {
                Log.w(TAG, "Network lost: $network")
            }
        }
        try {
            cm.registerDefaultNetworkCallback(callback)
            networkCallback = callback
        } catch (e: SecurityException) {
            Log.w(TAG, "ACCESS_NETWORK_STATE unavailable for network transition callback: ${e.message}")
        } catch (e: Exception) {
            Log.w(TAG, "Failed registering network monitor: ${e.message}")
        }
    }

    private fun unregisterNetworkMonitor() {
        val cm = connectivityManager ?: return
        val cb = networkCallback ?: return
        networkCallback = null
        lastNetworkId = null
        runCatching { cm.unregisterNetworkCallback(cb) }
    }

    companion object {
        private const val TAG = "PipecatAudioRouter"
    }
}
