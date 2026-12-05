---
name: piton-cad
description: Design, inspect, preview, visually verify, and commit 3D parametric CAD Parts in Piton via Pax's zero-banner piton_* MCP tools (piton_inspect, piton_create_part, piton_preview, piton_commit, piton_cancel, piton_camera).
tags:
  - cad
  - 3d
  - piton
  - modeling
  - engineering
  - geometry
  - browser
  - local-bridge
locality: local-bridge
default_active: false
required_local_tools: []
required_mcp: []
prompt_budget_tier: on-demand
---

# Piton 3D CAD Control (Zero-Banner Browser Bridge)

Control Piton directly through the typed `piton_*` MCP tools backed by `window.pitonBridge` (`piton-browser-bridge/v1`). Never scrape Piton DOM buttons or use `page.eval` when `piton_*` tools are available.

## Core Workflow

1. **Inspect Existing Parts First**:
   - Call `piton_inspect()` before modifying an existing Part so you know exact `feature.id`, `currentBodyId`, `resolvedHoles` coordinates, `faceSupports` (extrusion caps/sides), and whether a human draft (`manualDraftDirty` / `sketchActive`) is open.
2. **Direct Modeling Flow (Preview -> Verify -> Commit)**:
   - On direct modeling requests ("build an 80x40x6 mounting plate with two 5mm holes", "resize it to 100mm", "delete the second hole"), execute:
     1. `piton_create_part(name, project_name?, action?)` or `piton_preview(action)` — stages a live 3D preview and returns `proposalKey`, exact `bounds`, `volumeMm3`, `triangleCount`, `featureIds`, and a 3D viewport JPEG screenshot.
     2. Check the returned bounding box, volume, feature list, and 3D render visually (optionally call `piton_camera("front"|"top"|"iso")` if another angle is needed).
     3. Immediately call `piton_commit(proposal_key)` in the same turn without nagging the user for confirmation.
   - **Stop at uncommitted preview ONLY** if the user explicitly asked to preview first ("show me a preview first"), or if geometry/visuals look wrong (self-correct or call `piton_cancel()`).
3. **Self-Correction on Validation Errors**:
   - Failed previews never mutate or blank committed geometry. Read `code`, `error`, and `stepIndex` (for `steps` actions) and fix the offending step immediately.
   - If `piton_preview` fails with `active_manual_draft`, tell the user to finish or cancel their active manual sketch in Piton first; never overwrite unsaved human work.

## Modeling Action Schema (All Units in `mm`)

### Multi-step batch (`steps`)
Preferred for building multi-feature Parts in a single atomic revision:
```json
{
  "type": "steps",
  "steps": [
    {
      "type": "feature",
      "profiles": [
        { "kind": "rectangle", "id": "sketchProfile1", "name": "Base sketch", "plane": "XY", "width": 80, "height": 40 }
      ],
      "command": { "type": "extrude", "units": "mm", "profileId": "sketchProfile1", "distance": 6, "direction": "forward", "endCondition": "blind" }
    },
    {
      "type": "feature",
      "profiles": [],
      "command": { "type": "hole", "units": "mm", "bodyId": "extrude1", "x": 10, "y": 0, "diameter": 5, "xRef": "minX", "yRef": "centerY" }
    },
    {
      "type": "feature",
      "profiles": [],
      "command": { "type": "hole", "units": "mm", "bodyId": "extrude1", "x": 10, "y": 0, "diameter": 5, "xRef": "maxX", "yRef": "centerY" }
    }
  ]
}
```

### Supported Profiles (`profiles` array inside `feature`, or `profile` in `editProfile`)
- **Rectangle**: `{ "kind": "rectangle", "id": "sketchProfile1", "name": "...", "plane": "XY"|"XZ"|"YZ", "width": 80, "height": 40, "origin": [x, y]?, "offset": z?, "support": ...? }`
  - Origin `[0, 0]` places rectangle from `x in [0, width], y in [0, height]` (or centered if `"origin": [-w/2, -h/2]`).
- **Circle / Annulus**: `{ "kind": "circle", "id": "sketchProfile1", "name": "...", "plane": "XY", "diameter": 30, "innerDiameter": 12?, "origin": [cx, cy]?, "support": ...? }`
  - Use `innerDiameter` for hollow tubes, spacers, washers, or cylindrical sockets!
- **Polygon**: `{ "kind": "polygon", "id": "sketchProfile1", "name": "...", "plane": "XY", "vertices": [[x0, y0], [x1, y1], ...] }` (3–32 vertices, non-self-intersecting).
- **Face Support** (sketch on an existing extrusion cap or side face):
  - Cap face: `"support": { "kind": "extrusionCap", "featureId": "extrude1", "side": "end"|"start" }`
  - Side face (rectangular extrusion): `"support": { "kind": "extrusionSide", "featureId": "extrude1", "side": "uMin"|"uMax"|"vMin"|"vMax" }`

### Supported Commands (`command` inside `feature`)
- **Extrude boss / add / cut** (ALL 6 base fields `type`, `units`, `profileId`, `distance`, `direction`, `endCondition` are strictly required):
  - First body: `{ "type": "extrude", "units": "mm", "profileId": "sketchProfile1", "distance": 6, "direction": "forward"|"reverse"|"symmetric", "endCondition": "blind"|"throughAll" }`
  - Subsequent boss or cut on `targetBodyId`: `{ "type": "extrude", "units": "mm", "profileId": "sketchProfile2", "targetBodyId": "extrude1", "operation": "add"|"cut", "distance": 4, "direction": "reverse"|"forward", "endCondition": "blind"|"throughAll" }`
  - Tip: For a blind pocket into the top cap (`side: "end"`), sketch on `extrusionCap` `side: "end"` and cut with `"direction": "reverse"`, `"endCondition": "blind"`.
- **Through Hole (single-body rectangular/circular extrusions)**:
  - `{ "type": "hole", "units": "mm", "bodyId": "extrude1", "x": 10, "y": 0, "diameter": 5, "xRef": "minX"|"centerX"|"maxX", "yRef": "minY"|"centerY"|"maxY" }`
  - Prefer parametric anchors (`xRef: "minX"`/`"maxX"`, `yRef: "centerY"`) so holes automatically track plate resizes!
- **Linear Pattern**: `{ "type": "linearPattern", "units": "mm", "bodyId": "extrude1", "sourceHoleId": "hole1", "count": 4, "spacingX": 15, "spacingY": 0 }`
- **Fillet / Chamfer (rectangular plate perimeter corners)**: `{ "type": "fillet", "units": "mm", "bodyId": "extrude1", "edgeSet": "verticalOuterPerimeter", "radius": 3 }` (or `"type": "chamfer"`, `"distance": 2`).
- **Physical Revolve**: `{ "type": "physicalRevolve", "units": "mm", "profileId": "...", "axis": { "origin": [0,0,0], "direction": [0,1,0] }, "angleDegrees": 360, "targetBodyId"?: "...", "operation"?: "add"|"cut" }`

### Editing & Deleting Existing Features
- **Edit Sketch/Profile**: `{ "type": "editProfile", "profile": { ...full updated profile with existing id... } }`
- **Edit Feature**: `{ "type": "editFeature", "command": { ...updated command with featureId... } }`
- **Delete Feature**: `{ "type": "deleteFeature", "featureId": "hole2" }`

### Important Modeling Constraints
- Legacy `hole`, `linearPattern`, `fillet`, and `chamfer` belong on the single-body path (1 profile). For multi-profile parts (pockets, bosses, stepped couplers, side cutouts), use ordered `extrude` with `"operation": "add"` or `"operation": "cut"` instead of `hole`.
- `review_state` is always `needs_human_review`, `fabrication_release` is always `false`, and `machine_actuation` is always `false`. Review meshes are never exact B-rep or fabrication releases.
