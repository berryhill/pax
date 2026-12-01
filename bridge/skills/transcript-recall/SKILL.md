---
name: transcript-recall
description: Recall past voice conversations, decisions, and topics directly from on-device vectorized phone transcripts.
tags: [voice, memory, transcripts, recall, vector-search, local]
---

# On-Device Phone Transcript Recall

Use this workflow whenever the user asks about a previous voice conversation, prior decision, earlier topic, or says *"where were we?"*, *"what did we decide about..."*, or *"find our call from earlier"*.

## Available On-Device Tools (Zero Bridge Round-Trip)
1. **`search_phone_transcripts(query, limit?, session_id?)`**
   - Runs hybrid **256-dim semantic + character-trigram/lexical vector search** directly across conversations stored on this phone.
   - Automatically returns matching turns along with surrounding context (`context_before` / `context_after`) and handles speech-to-text spelling variations cleanly.
2. **`list_phone_conversations(limit?)`**
   - Lists recent calls stored on this phone with timestamps, turn counts, and opening topic previews.
3. **`get_phone_transcript(session_id, limit?)`**
   - Reads the full turn-by-turn transcript of a saved call. Accepts an exact `session_id`, or `"previous"` (prior call) / `"latest"`.

## Recall Playbook
1. **Topic or question recall** (*"What did we say about Bluetooth?"*, *"Did we ship issue 5?"*):
   - Call `search_phone_transcripts(query="<key topic words>")` FIRST.
   - If a hit looks right and you need the full surrounding exchange, follow up with `get_phone_transcript(session_id="<id>")`.
2. **Time-based recall** (*"Where were we?"*, *"What was our last call about?"*, *"Earlier today"*):
   - Check `<recent_phone_conversations>` if already in context, or call `get_phone_transcript(session_id="previous")` / `list_phone_conversations(limit=5)`.
3. **Cross-check with bridge memory when needed:**
   - If the user asks about a pinned fact or a background fleet dispatch that ran on another device, also check `recall_memory(query="...")`.
4. **Spoken response style:**
   - Synthesize the answer naturally in **2–4 plain spoken sentences**.
   - Never read raw `session_id` UUIDs, similarity scores, JSON keys, or robotic ISO timestamps aloud — say natural time phrases like *"earlier today"* or *"in our last call"*.
   - If Incognito mode is active or no prior transcripts match, say so briefly without guessing or inventing past details.
