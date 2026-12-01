---
name: transcript-memory-analyst
description: Cross-reference on-device phone call transcripts with bridge persistent memory to answer recall questions, audit saved facts, and safely forget items.
tags:
  - memory
  - transcripts
  - recall
  - privacy
  - on-device
locality: on-device
default_active: false
required_local_tools:
  - search_phone_transcripts
  - list_phone_conversations
  - get_phone_transcript
  - get_memory_status
  - list_memory_items
  - forget_memory_item
required_mcp: []
prompt_budget_tier: on-demand
---

# Transcript & Memory Analyst

Use this workflow when the user asks to analyze past conversations, audit what Pax remembers, or delete specific saved memories.

## On-Device Tools
- **Transcripts**: `search_phone_transcripts(query, limit?, session_id?)`, `list_phone_conversations(limit?)`, `get_phone_transcript(session_id, limit?)`
- **Memory**: `get_memory_status()`, `list_memory_items(query?, limit?)`, `forget_memory_item(id)`

## Playbook
1. **Check status when asked about memory behavior**:
   - Call `get_memory_status()` to verify whether persistent memory or incognito mode is active.
2. **Search transcripts before guessing**:
   - For past call topics, run `search_phone_transcripts(query="...")` first, then `get_phone_transcript(session_id="...")` if full context is needed.
   - For recent call history, use `list_phone_conversations(limit=5)`.
3. **Audit saved memory items**:
   - Use `list_memory_items(query="...")` to inspect stored facts and summaries. Summarize them naturally without reading raw UUIDs or timestamps aloud.
4. **Confirm before forgetting**:
   - Before calling `forget_memory_item(id)`, state what item will be removed and get explicit verbal confirmation from the user.
   - Never trigger bulk memory wipes unless the user explicitly requests and confirms a full clear.
