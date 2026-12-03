# Pax Design System & Brand Assets

Canonical brand identity, design tokens, SVG logo masters, exported icons, social preview artwork, and visual guidelines for **Pax**.

## Visual Direction — Calm Nocturnal Precision

Pax is dark-first (`#0B0F17`), aligning the brand website with the Pax v3 Android client (`android/app/app/src/main/res/values-night/colors.xml`) and Chrome Side Panel (`browser-extension/extension/sidepanel/sidepanel.css`).

### Core Palette

| Token | Dark (Default) | Light | Role |
|---|---|---|---|
| `--pax-bg` | `#0B0F17` | `#F8FAFC` | Primary canvas |
| `--pax-surface` | `#131A26` | `#FFFFFF` | Cards, panels, docks |
| `--pax-surface-elevated` | `#1C2536` | `#F1F5F9` | Raised controls, code panels |
| `--pax-border` | `#263348` | `#E2E8F0` | Structural hairlines |
| `--pax-accent` | `#2DD4BF` | `#0D9488` | Signature Pax teal |
| `--pax-live` | `#34D399` | `#10B981` | Live listening / healthy bridge |
| `--pax-thought` | `#A78BFA` | `#7C3AED` | Speaking / reasoning halo |
| `--pax-executing` | `#FBBF24` | `#D97706` | Async agent dispatch |
| `--pax-idle` | `#38BDF8` | `#0891B2` | Ready / connected idle state |

### Logo Symbolism

The **Pax Resonant Aperture** combines three minimal geometric elements:
1. **Open-aperture `P` monogram** — clean architectural letterform with an open acoustic counter.
2. **Luminous resonance core** — live emerald-teal node centered inside the counter representing full-duplex speech-to-speech voice.
3. **Open orbital ring + satellite node** — continuous voice channel and paired multi-machine fleet orbiting the core.

## Directory Layout

- `tokens/` — `tokens.json` and `tokens.css` (shared color, voice-orb, radius, and typography tokens).
- `logos/` — Precision SVG masters:
  - `pax-mark.svg` / `pax-mark-light.svg`
  - `pax-mark-mono-light.svg` / `pax-mark-mono-dark.svg`
  - `pax-wordmark-dark.svg` / `pax-wordmark-light.svg`
  - `pax-app-icon.svg`
- `icons/` — `favicon.svg` plus rasterized PNG exports (`16`, `32`, `48`, `128`, `192`, `512`, `apple-touch-icon.png`).
- `social/` — `og-card.svg` and `og-card.png` (`1200x630` Open Graph / GitHub social preview).
- `diagrams/` — `pax-current-setup.svg` and `pax-current-setup.png` (current end-to-end Pax topology across Android, Chrome, Dual-Lane Voice, `pax-fleet-bridge`, and agents).
- `artwork/` — Atmospheric hero and backdrop visuals.
- `scripts/export-assets.mjs` — Reproducible script to re-render PNG icons and `og-card.png` from SVG masters and sync website public assets.

## Regenerating Raster Assets

```bash
cd website
npm run export-assets
```
