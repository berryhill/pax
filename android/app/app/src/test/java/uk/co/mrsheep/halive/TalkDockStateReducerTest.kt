package uk.co.mrsheep.halive

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import uk.co.mrsheep.halive.ui.UiState
import uk.co.mrsheep.halive.ui.components.PaxOrbView
import uk.co.mrsheep.halive.ui.components.TalkDockStateReducer

class TalkDockStateReducerTest {

    @Test
    fun readyToTalkMapsToDormantOrbAndTalkLabel() {
        val model = TalkDockStateReducer.reduce(UiState.ReadyToTalk)
        assertEquals(PaxOrbView.VisualState.DORMANT, model.orbState)
        assertEquals("TALK", model.primaryButtonLabel)
        assertTrue(model.primaryButtonEnabled)
        assertFalse(model.isCallActive)
        assertFalse(model.showBargeIn)
        assertTrue(model.showVideoButton)
    }

    @Test
    fun chatActiveMapsToActiveOrbAndRespectsInterruptableFlag() {
        val interruptableModel = TalkDockStateReducer.reduce(UiState.ChatActive, interruptable = true, isCameraEnabled = true)
        assertEquals(PaxOrbView.VisualState.ACTIVE, interruptableModel.orbState)
        assertTrue(interruptableModel.isCallActive)
        assertTrue(interruptableModel.showBargeIn)
        assertTrue(interruptableModel.statusKicker.contains("VISION"))

        val nonInterruptableModel = TalkDockStateReducer.reduce(UiState.ChatActive, interruptable = false)
        assertFalse(nonInterruptableModel.showBargeIn)
    }

    @Test
    fun executingActionMapsToExecutingOrbWithBargeInEnabled() {
        val model = TalkDockStateReducer.reduce(UiState.ExecutingAction("dispatch_task"))
        assertEquals(PaxOrbView.VisualState.EXECUTING, model.orbState)
        assertEquals("dispatch_task", model.activeToolName)
        assertTrue(model.showBargeIn)
        assertTrue(model.statusKicker.contains("DISPATCH_TASK"))
    }

    @Test
    fun reconnectingMapsToExecutingOrbAndShowsAttemptCounter() {
        val model = TalkDockStateReducer.reduce(UiState.Reconnecting(attempt = 2, maxAttempts = 5, reason = "network"))
        assertEquals(PaxOrbView.VisualState.EXECUTING, model.orbState)
        assertEquals("RECONNECTING · 2/5", model.statusKicker)
        assertEquals("END", model.primaryButtonLabel)
        assertTrue(model.primaryButtonEnabled)
        assertTrue(model.isCallActive)
        assertFalse(model.showBargeIn)
        assertFalse(model.showRetryButton)
    }

    @Test
    fun errorMapsToDormantOrbAndShowsRetry() {
        val model = TalkDockStateReducer.reduce(UiState.Error("network down"))
        assertEquals(PaxOrbView.VisualState.DORMANT, model.orbState)
        assertTrue(model.showRetryButton)
        assertFalse(model.isCallActive)
    }

    @Test
    fun formatDurationPadsMinutesAndSeconds() {
        assertEquals("00:00", TalkDockStateReducer.formatDuration(0))
        assertEquals("00:09", TalkDockStateReducer.formatDuration(9))
        assertEquals("02:05", TalkDockStateReducer.formatDuration(125))
    }
}
