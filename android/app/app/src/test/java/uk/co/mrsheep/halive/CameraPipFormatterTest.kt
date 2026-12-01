package uk.co.mrsheep.halive

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import uk.co.mrsheep.halive.core.CameraFrameRate
import uk.co.mrsheep.halive.core.CameraResolution
import uk.co.mrsheep.halive.core.CameraSettings
import uk.co.mrsheep.halive.services.CameraEntity
import uk.co.mrsheep.halive.services.camera.CameraFacing
import uk.co.mrsheep.halive.services.camera.VideoSourceType
import uk.co.mrsheep.halive.ui.camera.CameraPipFormatter

class CameraPipFormatterTest {

    @Test
    fun formatPipMetaReflectsLiveResolutionAndFrameRate() {
        val settings = CameraSettings(
            resolution = CameraResolution.HIGH,
            frameRate = CameraFrameRate.NORMAL
        )
        assertEquals(
            "Front · ${CameraResolution.HIGH.maxDimension}p · 1fps",
            CameraPipFormatter.formatPipMeta(VideoSourceType.DeviceCamera(CameraFacing.FRONT), settings)
        )
        assertEquals(
            "Rear · ${CameraResolution.HIGH.maxDimension}p · 1fps",
            CameraPipFormatter.formatPipMeta(VideoSourceType.DeviceCamera(CameraFacing.BACK), settings)
        )

        val slowLow = CameraSettings(
            resolution = CameraResolution.LOW,
            frameRate = CameraFrameRate.VERY_SLOW
        )
        assertEquals(
            "Porch Cam · ${CameraResolution.LOW.maxDimension}p · 0.2fps",
            CameraPipFormatter.formatPipMeta(
                VideoSourceType.HACamera("camera.porch", "Porch Cam"),
                slowLow
            )
        )
    }

    @Test
    fun formatPickerSummaryIncludesDisplayNames() {
        val settings = CameraSettings(
            resolution = CameraResolution.MEDIUM,
            frameRate = CameraFrameRate.SLOW
        )
        val summary = CameraPipFormatter.formatPickerSummary(settings)
        assertEquals(
            "Stream: ${CameraResolution.MEDIUM.displayName} · ${CameraFrameRate.SLOW.displayName}",
            summary
        )
    }

    @Test
    fun parseVideoSourceCommandHandlesDeviceOffAndHomeAssistantCameras() {
        val haCams = listOf(
            CameraEntity("camera.front_door", "Front Door", "idle"),
            CameraEntity("camera.driveway", "Driveway North", "idle")
        )

        assertEquals(VideoSourceType.None, CameraPipFormatter.parseVideoSourceCommand("off", haCams))
        assertEquals(VideoSourceType.None, CameraPipFormatter.parseVideoSourceCommand("disable", haCams))
        assertEquals(
            VideoSourceType.DeviceCamera(CameraFacing.FRONT),
            CameraPipFormatter.parseVideoSourceCommand("front", haCams)
        )
        assertEquals(
            VideoSourceType.DeviceCamera(CameraFacing.BACK),
            CameraPipFormatter.parseVideoSourceCommand("rear", haCams)
        )
        assertEquals(
            VideoSourceType.HACamera("camera.front_door", "Front Door"),
            CameraPipFormatter.parseVideoSourceCommand("camera.front_door", haCams)
        )
        assertEquals(
            VideoSourceType.HACamera("camera.driveway", "Driveway North"),
            CameraPipFormatter.parseVideoSourceCommand("driveway", haCams)
        )
        assertNull(CameraPipFormatter.parseVideoSourceCommand("", haCams))
        assertNull(CameraPipFormatter.parseVideoSourceCommand("nonexistent_cam", haCams))
    }

    @Test
    fun clampAndSnapKeepPipInsideTranscriptBoundsAndDockToNearestEdge() {
        val (clampedX, clampedY) = CameraPipFormatter.clampPipTranslation(
            rawTx = 500f,
            rawTy = 900f,
            minTx = -240f,
            maxTx = 0f,
            minTy = 0f,
            maxTy = 320f
        )
        assertEquals(0f, clampedX, 0.001f)
        assertEquals(320f, clampedY, 0.001f)

        // Left half snaps to minTx, right half snaps to maxTx
        assertEquals(
            -240f,
            CameraPipFormatter.snapPipHorizontalEdge(
                viewLeft = 260f,
                currentTx = -200f,
                viewWidth = 120f,
                parentWidth = 400f,
                minTx = -240f,
                maxTx = 0f
            ),
            0.001f
        )
        assertEquals(
            0f,
            CameraPipFormatter.snapPipHorizontalEdge(
                viewLeft = 260f,
                currentTx = -20f,
                viewWidth = 120f,
                parentWidth = 400f,
                minTx = -240f,
                maxTx = 0f
            ),
            0.001f
        )
    }
}
