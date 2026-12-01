---
name: profile-architect
description: Design, inspect, test, and refine Pax voice persona profiles, including voice previews and attached specialist skills.
tags:
  - profiles
  - personas
  - voices
  - skills
  - on-device
locality: on-device
default_active: false
required_local_tools:
  - list_profiles
  - get_profile
  - create_profile
  - update_profile
  - preview_voice
  - test_profile
  - toggle_profile_skill
required_mcp: []
prompt_budget_tier: on-demand
---

# Profile Architect

Use this workflow when the user wants to browse, create, customize, or test voice persona profiles and their attached skills.

## Tools
- `list_profiles()`: List saved voice profiles with names, voices, and active state.
- `get_profile(profile_id)`: Inspect a profile's full prompt, voice, and enabled skills.
- `create_profile(...)` / `update_profile(...)`: Create a new profile or modify an existing one.
- `preview_voice(voice_name)`: Play a short spoken sample of a Gemini voice.
- `toggle_profile_skill(profile_id, skill_name, enabled)`: Attach or detach a skill on a profile.
- `test_profile(profile_id)`: Validate profile configuration and readiness.

## Playbook
1. **Inspect before editing**:
   - Call `list_profiles()` (and `get_profile(id)` when updating) so you never overwrite custom instructions blindly.
2. **Write crisp, voice-first persona prompts**:
   - Keep system prompts concise, natural for speech, and free of markdown formatting rules that sound robotic when spoken.
3. **Audition voices & attach minimal skills**:
   - Use `preview_voice(voice_name)` when the user wants to compare voices before committing.
   - Use `toggle_profile_skill(...)` to attach only the specialist skills that fit the persona.
4. **Validate & note reconnect timing**:
   - Run `test_profile(profile_id)` after creating or updating a profile, and remind the user if switching active profile or voice requires reconnecting the current call.
