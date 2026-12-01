package uk.co.mrsheep.halive.ui.pairing

import com.google.zxing.BarcodeFormat
import com.google.zxing.BinaryBitmap
import com.google.zxing.DecodeHintType
import com.google.zxing.MultiFormatReader
import com.google.zxing.NotFoundException
import com.google.zxing.PlanarYUVLuminanceSource
import com.google.zxing.common.HybridBinarizer

/**
 * Pure-JVM ZXing QR code decoder for CameraX YUV_420_888 luminance frames.
 *
 * Requires no Google Play Services and is directly unit-testable on the JVM.
 */
class QrCodeDecoder {

    private val reader = MultiFormatReader().apply {
        setHints(
            mapOf(
                DecodeHintType.POSSIBLE_FORMATS to listOf(BarcodeFormat.QR_CODE),
                DecodeHintType.TRY_HARDER to true,
                DecodeHintType.CHARACTER_SET to "UTF-8"
            )
        )
    }

    /**
     * Decodes a QR code from a tightly packed grayscale/luminance buffer ([width] x [height]).
     * Returns the decoded text or null if no QR code was found.
     */
    fun decodeLuminance(luminance: ByteArray, width: Int, height: Int): String? {
        if (width <= 0 || height <= 0 || luminance.size < width * height) {
            return null
        }
        val source = PlanarYUVLuminanceSource(
            luminance,
            width,
            height,
            0,
            0,
            width,
            height,
            false
        )
        return try {
            val bitmap = BinaryBitmap(HybridBinarizer(source))
            reader.decodeWithState(bitmap).text?.takeIf { it.isNotBlank() }
        } catch (_: NotFoundException) {
            // Try inverted (light-on-dark terminal QR codes!)
            try {
                val invertedBitmap = BinaryBitmap(HybridBinarizer(source.invert()))
                reader.decodeWithState(invertedBitmap).text?.takeIf { it.isNotBlank() }
            } catch (_: Exception) {
                null
            }
        } catch (_: Exception) {
            null
        } finally {
            reader.reset()
        }
    }

    /**
     * Decodes a QR code from a CameraX Y-plane buffer whose [rowStride] may be >= [width].
     */
    fun decodeYPlane(
        yPlaneBytes: ByteArray,
        width: Int,
        height: Int,
        rowStride: Int
    ): String? {
        if (width <= 0 || height <= 0 || rowStride < width) return null
        if (rowStride == width) {
            return decodeLuminance(yPlaneBytes, width, height)
        }
        if (yPlaneBytes.size < rowStride * (height - 1) + width) return null
        val packed = ByteArray(width * height)
        var dstOffset = 0
        var srcOffset = 0
        for (row in 0 until height) {
            System.arraycopy(yPlaneBytes, srcOffset, packed, dstOffset, width)
            srcOffset += rowStride
            dstOffset += width
        }
        return decodeLuminance(packed, width, height)
    }
}
