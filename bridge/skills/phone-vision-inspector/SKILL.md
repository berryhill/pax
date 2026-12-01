---
name: phone-vision-inspector
description: Guide live phone camera and screen-share inspection during voice calls with clear framing cues, concise spoken descriptions, and battery-aware teardown.
tags:
  - vision
  - camera
  - screen-share
  - on-device
  - voice
locality: on-device
default_active: false
required_local_tools:
  - toggle_camera
  - flip_camera
  - select_video_source
required_mcp: []
prompt_budget_tier: on-demand
---

# Phone Vision Inspector

Use this workflow when the user asks you to look at something through the phone camera, switch between front/rear lenses, or inspect their screen.

## Tools
- `toggle_camera(enabled?)`: Turn live video capture on or off.
- `flip_camera()`: Switch between rear and front camera lenses.
- `select_video_source(source)`: Choose between `"camera"` and `"screen"` capture.

## Playbook
1. **Pick the right source**:
   - Physical objects, documents, hardware, or surroundings → `select_video_source("camera")`, then `toggle_camera(true)` (default to rear camera; call `flip_camera()` if facing the wrong way).
   - App screens, error dialogs, or mobile UI → `select_video_source("screen")`.
2. **Guide framing briefly**:
   - If the view is blurry, dark, or cropped, give one short cue (*"Hold steady and move a bit closer"* or *"Tilt slightly to reduce glare"*).
3. **Describe concisely for voice**:
   - Lead with the key finding in 2–4 plain spoken sentences. Read out exact error codes or key text only when relevant.
   - Never guess illegible text—ask the user to zoom in or move closer.
4. **Save battery & privacy**:
   - Once the inspection is done, offer or call `toggle_camera(false)` so the phone does not stream video unnecessarily.
