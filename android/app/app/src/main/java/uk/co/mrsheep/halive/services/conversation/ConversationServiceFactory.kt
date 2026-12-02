package uk.co.mrsheep.halive.services.conversation

import android.content.Context
import android.util.Log
import uk.co.mrsheep.halive.core.ConversationLane
import uk.co.mrsheep.halive.core.LaneConfig
import uk.co.mrsheep.halive.services.geminidirect.DirectConversationService
import uk.co.mrsheep.halive.services.pipecat.PipecatWebRtcConversationService

/**
 * Factory for creating the active [ConversationService] implementation based on the user's
 * explicit session-level Lane selection ([LaneConfig]).
 *
 * - Default (`LANE_1_GEMINI_DIRECT`): [DirectConversationService] (unchanged).
 * - Opt-in (`LANE_2_PIPECAT` when configured): [PipecatWebRtcConversationService].
 */
object ConversationServiceFactory {

    private const val TAG = "ConversationServiceFactory"

    fun create(context: Context): ConversationService {
        return when (LaneConfig.getEffectiveLane(context)) {
            ConversationLane.LANE_2_PIPECAT -> {
                Log.i(TAG, "Using Lane 2 (Pipecat Multi-Model) WebRTC thin client")
                PipecatWebRtcConversationService(context)
            }
            ConversationLane.LANE_1_GEMINI_DIRECT -> {
                Log.d(TAG, "Using Lane 1 (Gemini Direct) Live API protocol")
                DirectConversationService(context)
            }
        }
    }
}
