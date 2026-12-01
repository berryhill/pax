package uk.co.mrsheep.halive.ui

import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import android.widget.Toast
import androidx.recyclerview.widget.RecyclerView
import com.google.android.material.chip.Chip
import com.google.android.material.chip.ChipGroup
import uk.co.mrsheep.halive.R
import uk.co.mrsheep.halive.core.TranscriptDisplayItem
import uk.co.mrsheep.halive.core.TranscriptDisplayItem.SpeechTurn
import uk.co.mrsheep.halive.core.TranscriptDisplayItem.ToolCallItem
import uk.co.mrsheep.halive.core.TranscriptDisplayItem.VisionFrameItem
import uk.co.mrsheep.halive.core.TranscriptionSpeaker
import uk.co.mrsheep.halive.services.control.PhoneUrlLauncher

class TranscriptionAdapter : RecyclerView.Adapter<TranscriptionAdapter.TranscriptionViewHolder>() {

    private val items = mutableListOf<TranscriptDisplayItem>()
    private val expandedThoughts = mutableSetOf<Int>()
    private val expandedToolCalls = mutableSetOf<Int>()

    companion object {
        private const val VIEW_TYPE_USER = 1
        private const val VIEW_TYPE_MODEL = 2
        private const val VIEW_TYPE_MODEL_THOUGHT = 3
        private const val VIEW_TYPE_TOOL_CALL = 4
        private const val VIEW_TYPE_VISION_FRAME = 5
    }

    abstract class TranscriptionViewHolder(itemView: View) : RecyclerView.ViewHolder(itemView) {
        abstract fun bind(item: TranscriptDisplayItem, position: Int)
    }

    class UserViewHolder(itemView: View) : TranscriptionViewHolder(itemView) {
        private val messageText: TextView = itemView.findViewById(R.id.messageText)

        override fun bind(item: TranscriptDisplayItem, position: Int) {
            val speechTurn = item as SpeechTurn
            messageText.text = speechTurn.fullText
        }
    }

    class ModelViewHolder(itemView: View) : TranscriptionViewHolder(itemView) {
        private val messageText: TextView = itemView.findViewById(R.id.messageText)

        override fun bind(item: TranscriptDisplayItem, position: Int) {
            val speechTurn = item as SpeechTurn
            val prefix = speechTurn.skillBadge?.takeIf { it.isNotBlank() }?.let { "[$it] " } ?: ""
            messageText.text = "$prefix${speechTurn.fullText}"
        }
    }

    class VisionFrameViewHolder(itemView: View) : TranscriptionViewHolder(itemView) {
        private val sourceText: TextView = itemView.findViewById(R.id.visionSourceText)
        private val metaText: TextView = itemView.findViewById(R.id.visionMetaText)
        private val captionText: TextView = itemView.findViewById(R.id.visionCaptionText)

        override fun bind(item: TranscriptDisplayItem, position: Int) {
            val frame = item as VisionFrameItem
            sourceText.text = frame.sourceLabel
            metaText.text = "${frame.resolutionLabel} · ${frame.fpsLabel} · ${frame.timestamp}"
            captionText.text = frame.caption
        }
    }

    inner class ModelThoughtViewHolder(itemView: View) : TranscriptionViewHolder(itemView) {
        private val messageText: TextView = itemView.findViewById(R.id.messageText)

        override fun bind(item: TranscriptDisplayItem, position: Int) {
            val speechTurn = item as SpeechTurn
            val isExpanded = expandedThoughts.contains(position)

            messageText.text = if (isExpanded) {
                speechTurn.fullText.trim()
            } else {
                "(thinking... tap to expand)"
            }

            itemView.setOnClickListener {
                if (expandedThoughts.contains(position)) {
                    expandedThoughts.remove(position)
                } else {
                    expandedThoughts.add(position)
                }
                notifyItemChanged(position)
            }
        }
    }

    inner class ToolCallViewHolder(itemView: View) : TranscriptionViewHolder(itemView) {
        private val card: View = itemView.findViewById(R.id.toolCallCard)
        private val toolNameText: TextView = itemView.findViewById(R.id.toolNameText)
        private val statusIcon: TextView = itemView.findViewById(R.id.statusIcon)
        private val actualToolNameText: TextView = itemView.findViewById(R.id.actualToolNameText)
        private val parametersText: TextView = itemView.findViewById(R.id.parametersText)
        private val resultText: TextView = itemView.findViewById(R.id.resultText)
        private val detailsSection: View = itemView.findViewById(R.id.detailsSection)
        private val expandIndicator: TextView = itemView.findViewById(R.id.expandIndicator)
        private val linksContainer: ChipGroup = itemView.findViewById(R.id.toolCallLinksContainer)

        override fun bind(item: TranscriptDisplayItem, position: Int) {
            val toolCall = item as ToolCallItem
            val isExpanded = expandedToolCalls.contains(position)

            val humanizedName = humanizeToolName(toolCall.toolName)
            val displayName = if (toolCall.targetName != null) {
                "$humanizedName ${toolCall.targetName}"
            } else {
                humanizedName
            }
            toolNameText.text = displayName
            actualToolNameText.text = toolCall.toolName

            if (toolCall.success) {
                statusIcon.text = "\u2713"
                statusIcon.setTextColor(itemView.context.getColor(R.color.tool_call_success))
            } else {
                statusIcon.text = "\u2717"
                statusIcon.setTextColor(itemView.context.getColor(R.color.tool_call_failure))
            }

            parametersText.text = toolCall.parameters
            resultText.text = toolCall.result

            linksContainer.removeAllViews()
            if (toolCall.links.isNotEmpty()) {
                linksContainer.visibility = View.VISIBLE
                for (link in toolCall.links) {
                    val chip = Chip(itemView.context).apply {
                        text = "\uD83D\uDD17 ${link.displayLabel()}"
                        isClickable = true
                        isCheckable = false
                        setEnsureMinTouchTargetSize(false)
                        textSize = 12f
                        setOnClickListener {
                            PhoneUrlLauncher.open(itemView.context, link.url).onFailure { err ->
                                Toast.makeText(
                                    itemView.context,
                                    "Could not open link: ${err.message ?: "unknown error"}",
                                    Toast.LENGTH_SHORT
                                ).show()
                            }
                        }
                    }
                    linksContainer.addView(chip)
                }
            } else {
                linksContainer.visibility = View.GONE
            }

            detailsSection.visibility = if (isExpanded) View.VISIBLE else View.GONE
            expandIndicator.text = if (isExpanded) "\u25B2" else "\u25BC"  // ▲ or ▼

            card.setOnClickListener {
                if (expandedToolCalls.contains(position)) {
                    expandedToolCalls.remove(position)
                } else {
                    expandedToolCalls.add(position)
                }
                notifyItemChanged(position)
            }
        }

        private fun humanizeToolName(toolName: String): String {
            // Remove Hass prefix if present
            var name = toolName
            if (name.startsWith("Hass")) {
                name = name.removePrefix("Hass")
            }

            // Split into words based on format
            val words = when {
                name.contains("_") -> name.split("_")  // snake_case
                name.contains("-") -> name.split("-")  // kebab-case
                else -> {
                    // PascalCase/camelCase - split before uppercase followed by lowercase
                    // This preserves acronyms like "XML" and handles "ALLCAPS" as single word
                    name.split(Regex("(?=[A-Z][a-z])")).filter { it.isNotEmpty() }
                }
            }

            // Join with spaces: capitalize first word, lowercase the rest
            return words.mapIndexed { index, word ->
                if (index == 0) word.replaceFirstChar { it.uppercaseChar() }
                else word.lowercase()
            }.joinToString(" ")
        }
    }

    override fun getItemViewType(position: Int): Int {
        return when (val item = items[position]) {
            is SpeechTurn -> when (item.speaker) {
                TranscriptionSpeaker.USER -> VIEW_TYPE_USER
                TranscriptionSpeaker.MODEL -> VIEW_TYPE_MODEL
                TranscriptionSpeaker.MODELTHOUGHT -> VIEW_TYPE_MODEL_THOUGHT
            }
            is ToolCallItem -> VIEW_TYPE_TOOL_CALL
            is VisionFrameItem -> VIEW_TYPE_VISION_FRAME
        }
    }

    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): TranscriptionViewHolder {
        val inflater = LayoutInflater.from(parent.context)
        return when (viewType) {
            VIEW_TYPE_USER -> {
                val view = inflater.inflate(R.layout.item_transcription_user, parent, false)
                UserViewHolder(view)
            }
            VIEW_TYPE_MODEL -> {
                val view = inflater.inflate(R.layout.item_transcription_model, parent, false)
                ModelViewHolder(view)
            }
            VIEW_TYPE_MODEL_THOUGHT -> {
                val view = inflater.inflate(R.layout.item_transcription_model_thought, parent, false)
                ModelThoughtViewHolder(view)
            }
            VIEW_TYPE_TOOL_CALL -> {
                val view = inflater.inflate(R.layout.item_transcription_tool_call, parent, false)
                ToolCallViewHolder(view)
            }
            VIEW_TYPE_VISION_FRAME -> {
                val view = inflater.inflate(R.layout.item_transcription_vision_frame, parent, false)
                VisionFrameViewHolder(view)
            }
            else -> throw IllegalArgumentException("Unknown view type: $viewType")
        }
    }

    override fun onBindViewHolder(holder: TranscriptionViewHolder, position: Int) {
        holder.bind(items[position], position)
    }

    override fun getItemCount(): Int = items.size

    fun updateItems(newItems: List<TranscriptDisplayItem>) {
        items.clear()
        items.addAll(newItems)
        expandedThoughts.clear()
        expandedToolCalls.clear()
        notifyDataSetChanged()
    }
}
