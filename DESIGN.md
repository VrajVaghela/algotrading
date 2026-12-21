---
name: AlgoTrader Studio
description: Survey Contour Desk — map-paper Operate shell for NL→Spec trading work
colors:
  pin: "#a8461f"
  pin-hover: "#8f3b18"
  pin-soft: "rgba(168, 70, 31, 0.14)"
  olive: "#3f5a32"
  olive-deep: "#2f4426"
  olive-soft: "#d5e0cf"
  olive-ink: "#f4f7f2"
  contour: "#2f4a6e"
  contour-soft: "rgba(47, 74, 110, 0.14)"
  paper: "#e6ebe6"
  paper-elev: "#f3f6f3"
  ink: "#1b2b24"
  ink-soft: "#3d5248"
  muted: "#3f5349"
  line: "#b7c4bb"
  line-strong: "#8fa093"
  surface-white: "#ffffff"
  spec-ink: "#d7e4db"
  ok: "#2f6b45"
  danger: "#a63d2f"
  warn: "#9a6b1f"
typography:
  display:
    fontFamily: "Barlow Semi Condensed, Barlow, sans-serif"
    fontSize: "1.35rem"
    fontWeight: 650
    lineHeight: 1.1
    letterSpacing: "0.02em"
  headline:
    fontFamily: "Barlow Semi Condensed, Barlow, sans-serif"
    fontSize: "1.35rem"
    fontWeight: 650
    lineHeight: 1.2
    letterSpacing: "0.01em"
  title:
    fontFamily: "Barlow Semi Condensed, Barlow, sans-serif"
    fontSize: "1.1rem"
    fontWeight: 650
    lineHeight: 1.25
    letterSpacing: "normal"
  body:
    fontFamily: "Barlow, Segoe UI, sans-serif"
    fontSize: "1rem"
    fontWeight: 400
    lineHeight: 1.45
    letterSpacing: "0.01em"
  label:
    fontFamily: "Barlow, Segoe UI, sans-serif"
    fontSize: "0.8rem"
    fontWeight: 600
    lineHeight: 1.3
    letterSpacing: "0.04em"
  metric:
    fontFamily: "Barlow Semi Condensed, Barlow, sans-serif"
    fontSize: "1.25rem"
    fontWeight: 650
    lineHeight: 1.2
    letterSpacing: "normal"
  mono:
    fontFamily: "Barlow Semi Condensed, ui-monospace, monospace"
    fontSize: "0.82rem"
    fontWeight: 500
    lineHeight: 1.45
    letterSpacing: "normal"
rounded:
  none: "0"
  tag: "3px"
  sm: "6px"
spacing:
  1: "0.25rem"
  2: "0.5rem"
  3: "0.75rem"
  4: "1rem"
  5: "1.5rem"
  6: "2rem"
components:
  button-primary:
    backgroundColor: "{colors.pin}"
    textColor: "{colors.surface-white}"
    rounded: "{rounded.sm}"
    padding: "0.6rem 0.95rem"
  button-primary-hover:
    backgroundColor: "{colors.pin-hover}"
    textColor: "{colors.surface-white}"
    rounded: "{rounded.sm}"
    padding: "0.6rem 0.95rem"
  button-secondary:
    backgroundColor: "{colors.surface-white}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    padding: "0.6rem 0.95rem"
  button-ghost:
    backgroundColor: "transparent"
    textColor: "{colors.ink-soft}"
    rounded: "{rounded.sm}"
    padding: "0.6rem 0.95rem"
  input-field:
    backgroundColor: "{colors.surface-white}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    padding: "0.65rem 0.75rem"
  panel:
    backgroundColor: "{colors.paper-elev}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    padding: "1.5rem 1.5rem 1rem"
  nav-tab-active:
    backgroundColor: "rgba(0, 0, 0, 0.18)"
    textColor: "{colors.surface-white}"
    rounded: "{rounded.sm}"
    padding: "0.55rem 0.85rem"
  metric-card:
    backgroundColor: "{colors.surface-white}"
    textColor: "{colors.ink}"
    rounded: "{rounded.none}"
    padding: "0.65rem 0.7rem"
  tag:
    backgroundColor: "transparent"
    textColor: "{colors.contour}"
    rounded: "{rounded.tag}"
    padding: "0.12rem 0.45rem"
  auth-card:
    backgroundColor: "{colors.paper-elev}"
    textColor: "{colors.ink}"
    rounded: "{rounded.none}"
    padding: "1.5rem"
---

# Design System: AlgoTrader Studio

## Overview

**Creative North Star: "Survey Contour Desk"**

AlgoTrader Studio’s Operate shell reads as a working survey desk, not a dashboard costume. Cool cartographic paper carries a quiet contour-blue hairline grid; a committed olive header band holds brand and wayfinding; vermillion appears only as the survey pin and pressable primary actions. Equity and related series are drawn as surveyed relief—stroke-led isolines and a true curve—never as decorative topography wallpaper.

Density stays desk-session calm: two work columns on Studio, shared chrome across Studio / Library / Classic / Paper, panels with hairline borders and restrained elevation. The system rejects teal glass, glow stacks, and AI-dashboard chrome; map metaphor serves encoding and wayfinding, not wilderness decoration.

**Key Characteristics:**
- Cool map-paper ground with 48px contour-blue hairline ticks
- Olive committed header chrome with diamond survey-pin brand mark
- Vermillion reserved for active-tab pin and primary buttons
- Barlow + Barlow Semi Condensed; tabular metric numerals
- Contour-blue equity isolines as the signature Results move
- Soft 6px corners on chrome; square metric survey cells and auth card

## Colors

The palette is cartographic paper, olive instrument chrome, contour encoding blue, and a single vermillion pin—status greens/reds stay secondary.

### Primary
- **Survey Pin** (`pin`): Primary actions and the active-nav diamond pin. Rarity is intentional—only pressable primary and the active survey mark.
- **Pin Hover** (`pin-hover`): Darker vermillion on primary hover.

### Secondary
- **Olive Chrome** (`olive`): Sticky header band, scrollbar hover, range accent. Deep edge (`olive-deep`) underlines the header and frames the Spec ink well.
- **Olive Soft** (`olive-soft`): Soft wash for table headers and selection.

### Tertiary
- **Contour Blue** (`contour`): Equity isolines, chart grid, focus border on fields, secondary-button hover, tags. Soft tint (`contour-soft`) for translucent contour ground.

### Neutral
- **Map Paper** (`paper`): Page ground under the hairline grid.
- **Elevated Sheet** (`paper-elev`): Panel and modal surfaces.
- **Ink** (`ink`): Body text; also Spec well background with soft Spec ink (`spec-ink`) glyphs.
- **Ink Soft / Muted** (`ink-soft`, `muted`): Labels, supporting copy, table headers.
- **Line / Line Strong** (`line`, `line-strong`): Hairline borders and field strokes.
- **Olive Ink** (`olive-ink`): Header text on olive.
- **Surface White** (`surface-white`): Fields, metric cells, chart frame fill, strategy cards.

### Semantic
- **Ok** (`ok`): Positive P&L / metric values.
- **Danger** (`danger`): Negative values, form errors, drawdown series.
- **Warn** (`warn`): Spec warnings list.

### Named Rules
**The Survey Pin Rule.** Vermillion appears only on the active-tab pin and primary pressable actions—never as large fills, hero washes, or decorative accents.

**The Contour Encodes Rule.** Contour blue marks data relief (equity isolines, chart ticks, field focus)—it does not wallpaper the shell as a costume topo map.

## Typography

**Display Font:** Barlow Semi Condensed (with Barlow, sans-serif)
**Body Font:** Barlow (with Segoe UI, sans-serif)
**Label/Mono Font:** Barlow Semi Condensed for Spec, NL textarea, and chart ticks

**Character:** Condensed survey-sheet numerals and titles over a clean technical body—tight desk hierarchy without display serif drama.

### Hierarchy
- **Display** (650, 1.35rem, 1.1): Brand name in the olive header.
- **Headline** (650, 1.35rem): Panel titles (Describe a strategy, Results, Library, Classic, Paper).
- **Title** (650, 1.1rem): Strategy card titles in Library.
- **Body** (400, 1rem, 1.45): Workspace copy; muted support capped ~62ch.
- **Label** (600, 0.8rem, 0.04em, uppercase): Form labels; metric labels slightly smaller (0.7rem, 0.05em).
- **Metric** (650, 1.25rem, tabular-nums): Survey cell values; cascade flap on update.
- **Mono** (Semi Condensed ~0.82–0.95rem): Spec JSON well and NL textarea.

### Named Rules
**The Condensed Numerals Rule.** Metric values and Spec/NL work text use Barlow Semi Condensed with tabular numbers so scanned figures stay aligned like a survey sheet.

## Layout

Operate shell: sticky olive topbar (brand | tabs | auth) over a centered workspace `min(1400px, 100%)` with 1.5rem padding (1rem below 960px).

Studio active view is two columns (~1.05fr / 1fr). Library collapses to one column; Classic uses ~300px controls + results. Below 960px, topbar and views stack to a single column.

Spacing rhythm uses `--space-1`…`--space-6` (0.25rem→2rem). Panels carry 1.5rem padding; action rows wrap with 0.5rem gaps. Metric grids auto-fit from 112px; library cards from 280px.

Body ground: dual 48px linear-gradient hairline ticks at contour blue ~3.5% opacity over map paper—not a photo map, not flat void.

## Elevation & Depth

Depth is mostly tonal: elevated sheets on paper, hairline borders, a single soft header/modal shadow. No multi-layer glow stacks.

### Shadow Vocabulary
- **Instrument lift** (`box-shadow: 0 10px 28px rgba(27, 43, 36, 0.10)`): Sticky topbar and auth card.
- **Sheet catchlight** (`box-shadow: 0 1px 0 rgba(255, 255, 255, 0.55) inset`): Panel inset highlight.
- **Focus pin** (`box-shadow: 0 0 0 3px rgba(196, 92, 42, 0.35)`): `:focus-visible` and field focus ring (warm vermillion halo; pin fill remains `#a8461f`).

### Named Rules
**The Restrained Elevation Rule.** One soft shadow for chrome/modal lift; panels stay hairline-edged sheets. No stacked glows or glass blur.

## Shapes

Default chrome radius is gently squared (`6px`). Metric survey cells and the auth card are deliberately square (`0`) so results read as a grid of survey tiles, not soft cards. Tags use a tighter `3px` pill-avoidant corner. Brand mark and active-tab pin are diamond clips (`polygon(50% 0%, 100% 50%, 50% 100%, 0% 50%)`)—the world signature silhouette.

Borders are 1px hairlines (`line` / `line-strong`); header bottom is a 3px `olive-deep` rule; auth card carries a 4px olive top rule. Metric cells keep a 1px contour top hairline.

## Components

### Buttons
- **Shape:** Soft square (6px)
- **Primary:** Survey pin fill, white type, 600 weight; hover deepens to pin-hover; active nudges 1px down
- **Secondary:** White sheet, ink type, strong line border; hover shifts border/text to contour
- **Ghost:** Transparent, soft ink, light line; used in auth and tertiary actions
- **Focus:** Shared vermillion halo focus ring

### Chips / Tags
- **Style:** Contour text, translucent contour border, 3px radius, compact uppercase-adjacent tracking—Library strategy tags only

### Cards / Containers
- **Panels:** Elevated paper, 1px line, 6px radius, inset catchlight—work containers, not marketing cards
- **Metric cards:** Square white cells, contour top hairline, cascade flap animation on live updates
- **Strategy cards:** White sheet, line border, 6px—allowed as Library interaction containers
- **Auth card:** Square elevated sheet, olive top rule, instrument shadow

### Inputs / Fields
- **Style:** White fill, strong line stroke, 6px radius; caret in pin; NL/Spec use Semi Condensed mono
- **Focus:** Contour border + vermillion halo
- **Labels:** Uppercase soft-ink micro labels above fields
- **File drop:** Dashed strong line; hover to contour

### Navigation
- Transparent tabs on olive; inactive olive-ink at ~78% opacity; hover light wash; active dark wash + diamond pin underlabel
- Auth cluster right-aligned with ghost button restyled for olive chrome

### Spec Ink Well (signature)
Dark ink well (`ink` ground, `spec-ink` type, olive-deep border) for compiled Strategy Spec JSON—inspectable contract, not chat chrome.

### Contour Equity Frame (signature)
White chart frame with contour tick lattice; empty state shows stroke-only isoline SVG; filled state uses Chart.js stroke-led isoline bands at 25/50/75% levels plus the true equity curve (contour by default; pin for paper equity; danger for drawdown). Light ground fill sits under the true curve only—bands stay transparent stroke.

## Do's and Don'ts

### Do:
- **Do** keep the olive header committed across Studio, Library, Classic, and Paper.
- **Do** reserve vermillion for the active survey pin and primary buttons.
- **Do** encode equity as contour isolines + true curve on map-paper Results.
- **Do** use Barlow Semi Condensed for brand, panel titles, and metric numerals with tabular figures.
- **Do** prefer hairline borders and tonal sheet elevation over heavy shadows.

### Don't:
- **Don't** dress the shell in teal glass, purple glow, or multi-layer neon dashboard chrome.
- **Don't** use contour blue as full-bleed decorative topography unrelated to data or focus.
- **Don't** scatter vermillion fills, badges, or promo chips outside pin + primary.
- **Don't** round metric survey cells or the auth card—those stay square by system.
- **Don't** invent capabilities (SSO, paid marketplace) in visual chrome the product does not ship; live broker mode must match real readiness status.
