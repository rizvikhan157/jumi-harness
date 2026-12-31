# Jumi Harness logo (31 Dec 2026)

**Concept (3 lines):** One abstract geometric mark — a confident rounded J
stroke carrying a single connected node — refining the existing
J-shaped connected-node/shield idea into clean, generous negative space.
Pure black (#000) background with a white mark as the primary lockup; a
monochrome black-on-white variant is provided. No character, mascot, face,
animal, alien, gloss, gradient or borrowed brand shape (no Vercel / Manus /
Claude / Zozo reference); product name stays Jumi Harness.

## Geometry

- ViewBox `0 0 108 108`. Mark safe zone ≈ `x 24.5–71.5`, `y 23–79.5`.
- J stem: vertical round-cap stroke `M66,26 V54` width 11.
- J hook: lower semicircle `A18 18 0 0 1 30 54` width 11 (round joins).
- Connected node: filled circle `(34,30) r=7`; link stroke `M40,32.2 L62,39` width 4.4.
- Hand-built vector paths only — committed master SVG is the source of truth
  (`docs/logo/jumi-logo-master-white-on-black.svg`); raster exports are
  rendered from the same geometric equations (no generated/clipart art).

## Clear space and minimum size

- Clear space: keep at least **12 units** (≈ 11% of the 108 canvas) around the
  mark on every side; never crop, rotate, stretch, outline, add glow or shadow.
- Minimum size: **16dp** (favicon / tab); launcher and adaptive icon use the
  108dp canvas (foreground inside the 66dp safe zone). Below 16dp the node and
  link visually merge — do not use.
- At 16–24dp the node and link remain distinct; do not remove the node to
  "simplify" at small sizes.

## Variants (files)

| File | Use |
| --- | --- |
| `docs/logo/jumi-logo-master-white-on-black.svg` | Primary master, white mark on #000 |
| `docs/logo/jumi-logo-black-on-white.svg` | Monochrome black-on-white variant |
| `docs/logo/jumi-logo-mark.svg` | Transparent-background white mark |
| `docs/logo/jumi-logo-1024-white-on-black.png` | 1024px app icon (primary) |
| `docs/logo/jumi-logo-1024-black-on-white.png` | 1024px black-on-white |
| `docs/logo/jumi-logo-adaptive-foreground-432.png` | Adaptive foreground layer (transparent) |
| `docs/logo/jumi-logo-adaptive-background-432.png` | Adaptive background layer (pure #000) |
| `docs/logo/jumi-favicon-32.png`, `jumi-favicon-64.png`, `jumi-apple-touch-180.png` | Small/favicon exports |

Android wiring (launcher + splash icon only; no chat-screen clutter):

- `app/src/main/res/drawable/ic_launcher_foreground.xml` — vector foreground
  with the exact mark paths (white).
- `app/src/main/res/drawable/ic_launcher.xml` — legacy full-square icon
  (pure black background + white mark).
- `app/src/main/res/values/colors.xml` — `ic_launcher_background = #FF000000`.
- Adaptive icon manifests (`mipmap-anydpi-v26/ic_launcher*.xml`) pick up the
  foreground/background layers; Android 12+ splash uses the launcher icon.
- The chat header keeps its plain text wordmark (no logo added to the chat
  screen; existing zero-mascot guard remains).

## Do / Don't

Do: use the master SVG scaled uniformly; keep pure black or pure white
backgrounds; preserve clear space; use white-on-black as primary.
Don't: recolor with gradients or extra hues; add a face/character/mascot;
place the mark inside another logo or badge; distort, rotate, crop, outline
or add drop shadows; reuse any third-party brand shape or copy.
