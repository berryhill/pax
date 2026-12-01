package uk.co.mrsheep.halive.ui.pairing

import android.Manifest
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Bundle
import android.util.Log
import android.view.View
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.Toolbar
import androidx.camera.core.CameraSelector
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageProxy
import androidx.camera.core.Preview
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import com.google.android.material.button.MaterialButton
import com.google.android.material.textfield.TextInputEditText
import com.google.android.material.textfield.TextInputLayout
import kotlinx.coroutines.launch
import uk.co.mrsheep.halive.HAGeminiApp
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.services.bridge.BridgePairingClient
import uk.co.mrsheep.halive.services.bridge.PairingResult
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * In-app QR code scanner and manual pairing URI fallback screen for mutual Ed25519 bridge pairing.
 *
 * Uses CameraX + offline ZXing [QrCodeDecoder] (no Play Services required) and always keeps
 * the manual `pax://pair?d=...` URI paste fallback accessible if camera permission is denied
 * or unavailable.
 */
class QrScannerActivity : AppCompatActivity() {

    companion object {
        private const val TAG = "QrScannerActivity"

        const val EXTRA_TITLE = "extra_title"
        const val EXTRA_SUBTITLE = "extra_subtitle"
        const val EXTRA_SET_ACTIVE = "extra_set_active"
        const val EXTRA_FOCUS_PASTE = "extra_focus_paste"

        const val RESULT_BRIDGE_ID = "result_bridge_id"
        const val RESULT_BRIDGE_NAME = "result_bridge_name"
        const val RESULT_BRIDGE_URL = "result_bridge_url"
        const val RESULT_RUNTIMES = "result_runtimes"
        const val RESULT_PROFILES = "result_profiles"
        const val RESULT_BOOTSTRAP_KEY_SAVED = "result_bootstrap_key_saved"
        const val RESULT_ACTIVATED = "result_activated"

        fun createIntent(
            context: Context,
            title: String = "Scan Bridge QR Code",
            subtitle: String? = null,
            setActive: Boolean = true,
            focusPaste: Boolean = false
        ): Intent = Intent(context, QrScannerActivity::class.java).apply {
            putExtra(EXTRA_TITLE, title)
            if (subtitle != null) putExtra(EXTRA_SUBTITLE, subtitle)
            putExtra(EXTRA_SET_ACTIVE, setActive)
            putExtra(EXTRA_FOCUS_PASTE, focusPaste)
        }
    }

    private lateinit var toolbar: Toolbar
    private lateinit var subtitleText: TextView
    private lateinit var cameraPreview: PreviewView
    private lateinit var cameraErrorContainer: LinearLayout
    private lateinit var cameraErrorText: TextView
    private lateinit var cameraPermissionButton: MaterialButton
    private lateinit var progressBar: ProgressBar
    private lateinit var statusText: TextView
    private lateinit var pairingUriLayout: TextInputLayout
    private lateinit var pairingUriInput: TextInputEditText
    private lateinit var pasteClipboardButton: MaterialButton
    private lateinit var pairUriButton: MaterialButton

    private val qrDecoder = QrCodeDecoder()
    private val isPairingInProgress = AtomicBoolean(false)
    private lateinit var cameraExecutor: ExecutorService
    private var cameraProvider: ProcessCameraProvider? = null
    private var setActiveOnPair: Boolean = true

    private val requestCameraPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            startCameraScanner()
        } else {
            showCameraError(
                "Camera permission denied. Tap 'Enable Camera' to retry, or paste the pairing URI printed by 'pax-bridge pair' below."
            )
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_qr_scanner)

        cameraExecutor = Executors.newSingleThreadExecutor()
        setActiveOnPair = intent.getBooleanExtra(EXTRA_SET_ACTIVE, true)

        initViews()

        if (intent.getBooleanExtra(EXTRA_FOCUS_PASTE, false)) {
            pairingUriInput.requestFocus()
        }

        ensureCameraPermissionAndStart()
    }

    override fun onDestroy() {
        super.onDestroy()
        cameraProvider?.unbindAll()
        cameraExecutor.shutdown()
    }

    override fun onSupportNavigateUp(): Boolean {
        finish()
        return true
    }

    private fun initViews() {
        toolbar = findViewById(R.id.qrToolbar)
        subtitleText = findViewById(R.id.qrSubtitleText)
        cameraPreview = findViewById(R.id.qrCameraPreview)
        cameraErrorContainer = findViewById(R.id.cameraErrorContainer)
        cameraErrorText = findViewById(R.id.cameraErrorText)
        cameraPermissionButton = findViewById(R.id.cameraPermissionButton)
        progressBar = findViewById(R.id.qrProgressBar)
        statusText = findViewById(R.id.qrStatusText)
        pairingUriLayout = findViewById(R.id.pairingUriLayout)
        pairingUriInput = findViewById(R.id.pairingUriInput)
        pasteClipboardButton = findViewById(R.id.pasteClipboardButton)
        pairUriButton = findViewById(R.id.pairUriButton)

        toolbar.title = intent.getStringExtra(EXTRA_TITLE) ?: "Scan Bridge QR Code"
        setSupportActionBar(toolbar)
        supportActionBar?.setDisplayHomeAsUpEnabled(true)

        intent.getStringExtra(EXTRA_SUBTITLE)?.let { subtitleText.text = it }

        cameraPermissionButton.setOnClickListener {
            ensureCameraPermissionAndStart()
        }

        pasteClipboardButton.setOnClickListener {
            val clipboard = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            val clipText = clipboard.primaryClip?.getItemAt(0)?.coerceToText(this)?.toString()?.trim()
            if (clipText.isNullOrBlank()) {
                Toast.makeText(this, "Clipboard is empty", Toast.LENGTH_SHORT).show()
            } else {
                pairingUriInput.setText(clipText)
                pairingUriLayout.error = null
            }
        }

        pairUriButton.setOnClickListener {
            val raw = pairingUriInput.text?.toString()?.trim().orEmpty()
            if (raw.isBlank()) {
                pairingUriLayout.error = "Paste a pax://pair?d=... URI from 'pax-bridge pair'"
                return@setOnClickListener
            }
            pairingUriLayout.error = null
            submitPairingPayload(raw)
        }
    }

    private fun ensureCameraPermissionAndStart() {
        val hasCamera = packageManager.hasSystemFeature(PackageManager.FEATURE_CAMERA_ANY)
        if (!hasCamera) {
            showCameraError("No camera detected on this device. Paste the pairing URI below to pair.")
            cameraPermissionButton.visibility = View.GONE
            return
        }
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            startCameraScanner()
        } else {
            requestCameraPermissionLauncher.launch(Manifest.permission.CAMERA)
        }
    }

    private fun startCameraScanner() {
        cameraErrorContainer.visibility = View.GONE
        cameraPreview.visibility = View.VISIBLE

        val providerFuture = ProcessCameraProvider.getInstance(this)
        providerFuture.addListener({
            try {
                val provider = providerFuture.get()
                cameraProvider = provider

                val preview = Preview.Builder().build().also {
                    it.setSurfaceProvider(cameraPreview.surfaceProvider)
                }

                val analysis = ImageAnalysis.Builder()
                    .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
                    .build()
                    .also { useCase ->
                        useCase.setAnalyzer(cameraExecutor) { imageProxy ->
                            analyzeImageProxy(imageProxy)
                        }
                    }

                provider.unbindAll()
                val selector = if (provider.hasCamera(CameraSelector.DEFAULT_BACK_CAMERA)) {
                    CameraSelector.DEFAULT_BACK_CAMERA
                } else {
                    CameraSelector.DEFAULT_FRONT_CAMERA
                }
                provider.bindToLifecycle(this, selector, preview, analysis)
            } catch (e: Exception) {
                Log.e(TAG, "Failed to bind CameraX QR scanner", e)
                showCameraError("Camera unavailable (${e.message ?: "unknown error"}). Paste the pairing URI below.")
            }
        }, ContextCompat.getMainExecutor(this))
    }

    private fun analyzeImageProxy(imageProxy: ImageProxy) {
        try {
            if (isPairingInProgress.get()) return
            val yPlane = imageProxy.planes.firstOrNull() ?: return
            val buffer = yPlane.buffer
            val bytes = ByteArray(buffer.remaining())
            buffer.get(bytes)
            val decoded = qrDecoder.decodeYPlane(
                yPlaneBytes = bytes,
                width = imageProxy.width,
                height = imageProxy.height,
                rowStride = yPlane.rowStride
            )
            if (decoded != null && isPairingInProgress.compareAndSet(false, true)) {
                runOnUiThread {
                    pairingUriInput.setText(decoded)
                    executePairing(decoded)
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Frame QR decode error", e)
        } finally {
            imageProxy.close()
        }
    }

    private fun submitPairingPayload(raw: String) {
        if (!isPairingInProgress.compareAndSet(false, true)) return
        executePairing(raw)
    }

    private fun executePairing(rawPayload: String) {
        setPairingLoading(true, "Verifying QR code & completing mutual Ed25519 pairing...")
        val app = application as HAGeminiApp
        val pairingClient = BridgePairingClient(app.sharedHttpClient)

        lifecycleScope.launch {
            val result = pairingClient.pairWithPayload(
                context = this@QrScannerActivity,
                rawPayload = rawPayload,
                setActive = setActiveOnPair,
                discoverProfiles = true
            )
            result.onSuccess { pairingResult ->
                setPairingLoading(false, null)
                showPairingSuccessDialog(pairingResult)
            }.onFailure { err ->
                Log.e(TAG, "Bridge pairing failed", err)
                setPairingLoading(false, PairingUiFormatter.formatPairingError(err))
                isPairingInProgress.set(false)
            }
        }
    }

    private fun showPairingSuccessDialog(result: PairingResult) {
        val summary = PairingUiFormatter.formatPairingConfirmation(result)
        AlertDialog.Builder(this)
            .setTitle("Machine Paired")
            .setMessage(summary)
            .setCancelable(false)
            .setPositiveButton("Done") { _, _ ->
                val data = Intent().apply {
                    putExtra(RESULT_BRIDGE_ID, result.bridge.bridgeId)
                    putExtra(RESULT_BRIDGE_NAME, result.bridge.name)
                    putExtra(RESULT_BRIDGE_URL, result.bridge.url)
                    putStringArrayListExtra(
                        RESULT_RUNTIMES,
                        ArrayList(result.bridge.enabledRuntimes.ifEmpty { result.bridge.runtimes })
                    )
                    putStringArrayListExtra(
                        RESULT_PROFILES,
                        ArrayList(result.bridge.discoveredProfiles)
                    )
                    putExtra(RESULT_BOOTSTRAP_KEY_SAVED, result.bootstrapGeminiKeySaved)
                    putExtra(RESULT_ACTIVATED, setActiveOnPair)
                }
                setResult(RESULT_OK, data)
                finish()
            }
            .show()
    }

    private fun showCameraError(message: String) {
        cameraPreview.visibility = View.GONE
        cameraErrorContainer.visibility = View.VISIBLE
        cameraErrorText.text = message
    }

    private fun setPairingLoading(loading: Boolean, status: String?) {
        progressBar.visibility = if (loading) View.VISIBLE else View.GONE
        pairUriButton.isEnabled = !loading
        pasteClipboardButton.isEnabled = !loading
        if (status.isNullOrBlank()) {
            statusText.visibility = View.GONE
        } else {
            statusText.visibility = View.VISIBLE
            statusText.text = status
        }
    }
}
