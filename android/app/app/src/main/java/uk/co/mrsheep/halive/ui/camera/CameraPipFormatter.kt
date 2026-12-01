package uk.co.mrsheep.halive.ui.camera

import uk.co.mrsheep.halive.core.CameraFrameRate
import uk.co.mrsheep.halive.core.CameraResolution
import uk.co.mrsheep.halive.core.CameraSettings
import uk.co.mrsheep.halive.services.CameraEntity
import uk.co.mrsheep.halive.services.camera.CameraFacing
import uk.co.mrsheep.halive.services.camera.VideoSourceType

/**
 * Pure formatting and voice-command parsing helpers for the PiP camera overlay
 * and Video Source Picker bottom sheet.
 */
object CameraPipFormatter {

    fun shortResolutionLabel(resolution: CameraResolution): String = "${resolution.maxDimension}p"

    fun shortFpsLabel(frameRate: CameraFrameRate): String = when (frameRate) {
        CameraFrameRate.VERY_SLOW -> "0.2fps"
        CameraFrameRate.SLOW -> "0.5fps"
        CameraFrameRate.NORMAL -> "1fps"
    }

    fun sourceShortLabel(sourceType: VideoSourceType): String = when (sourceType) {
        is VideoSourceType.None -> "Off"
        is VideoSourceType.DeviceCamera -> if (sourceType.facing == CameraFacing.FRONT) "Front" else "Rear"
        is VideoSourceType.HACamera -> sourceType.friendlyName.ifBlank { sourceType.entityId }
    }

    /**
     * Compact label for the floating PiP header, e.g. "Front · 1024p · 1fps".
     */
    fun formatPipMeta(sourceType: VideoSourceType, settings: CameraSettings): String {
        val source = sourceShortLabel(sourceType)
        val res = shortResolutionLabel(settings.resolution)
        val fps = shortFpsLabel(settings.frameRate)
        return "$source · $res · $fps"
    }

    /**
     * Summary line for the Video Source Picker sheet.
     */
    fun formatPickerSummary(settings: CameraSettings): String {
        return "Stream: ${settings.resolution.displayName} · ${settings.frameRate.displayName}"
    }

    /**
     * Parses a voice or UI command string into a [VideoSourceType].
     * Supports: "off"/"none", "front"/"device_front", "rear"/"back"/"device_back",
     * or a matching Home Assistant camera entityId / friendlyName.
     */
    fun parseVideoSourceCommand(
        rawSource: String,
        availableHACameras: List<CameraEntity> = emptyList()
    ): VideoSourceType? {
        val normalized = rawSource.trim().lowercase()
        if (normalized.isEmpty()) return null

        return when (normalized) {
            "off", "none", "stop", "disable", "disabled" -> VideoSourceType.None
            "front", "device_front", "selfie", "front_camera" -> VideoSourceType.DeviceCamera(CameraFacing.FRONT)
            "rear", "back", "device_back", "rear_camera", "back_camera" -> VideoSourceType.DeviceCamera(CameraFacing.BACK)
            else -> {
                val match = availableHACameras.find { cam ->
                    cam.entityId.equals(normalized, ignoreCase = true) ||
                        cam.friendlyName.equals(normalized, ignoreCase = true) ||
                        cam.friendlyName.lowercase().contains(normalized)
                }
                match?.let { VideoSourceType.HACamera(it.entityId, it.friendlyName) }
            }
        }
    }

    /**
     * Pure clamping + edge-docking math for the draggable floating PiP card so it
     * stays strictly within the transcript bounds (never overlapping the talk dock)
     * and snaps cleanly to the nearest horizontal edge on release.
     */
    fun clampPipTranslation(
        rawTx: Float,
        rawTy: Float,
        minTx: Float,
        maxTx: Float,
        minTy: Float,
        maxTy: Float
    ): Pair<Float, Float> {
        val safeMaxTx = maxTx.coerceAtLeast(minTx)
        val safeMaxTy = maxTy.coerceAtLeast(minTy)
        return rawTx.coerceIn(minTx, safeMaxTx) to rawTy.coerceIn(minTy, safeMaxTy)
    }

    fun snapPipHorizontalEdge(
        viewLeft: Float,
        currentTx: Float,
        viewWidth: Float,
        parentWidth: Float,
        minTx: Float,
        maxTx: Float
    ): Float {
        val center = viewLeft + currentTx + viewWidth / 2f
        return if (center < parentWidth / 2f) minTx else maxTx.coerceAtLeast(minTx)
    }
}
