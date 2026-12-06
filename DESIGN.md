---
name: AlgoTrader Board
description: Split-flap concourse departure board for backtest results — dense ruled rows, amber delay lamps, cascading KPI digits.
colors:
  board-void: "#0D0D0D"
  board-face: "#141414"
  board-raised: "#1A1A1A"
  board-rule: "#2A2A2A"
  board-rule-strong: "#3A3A3A"
  ink: "#F5F5F0"
  ink-dim: "#C2C2B8"
  ink-mute: "#9A9A90"
  lamp-amber: "#F5A623"
  lamp-amber-dim: "rgba(245, 166, 35, 0.14)"
  lamp-green: "#2ECC71"
  lamp-green-dim: "rgba(46, 204, 113, 0.14)"
  lamp-red: "#E23B3B"
  lamp-red-dim: "rgba(226, 59, 59, 0.14)"
  flap-cell: "#111111"
  flap-edge: "#0A0A0A"
typography:
  display:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "1.5rem"
    fontWeight: 700
    lineHeight: 1
    letterSpacing: "0.04em"
  headline:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "clamp(1.35rem, 2.2vw, 1.85rem)"
    fontWeight: 700
    lineHeight: 1
    letterSpacing: "0.02em"
  title:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "0.85rem"
    fontWeight: 700
    lineHeight: 1.2
    letterSpacing: "0.1em"
  body:
    fontFamily: "Barlow, system-ui, sans-serif"
    fontSize: "0.85rem"
    fontWeight: 500
    lineHeight: 1.45
    letterSpacing: "normal"
  label:
    fontFamily: "Barlow Condensed, Arial Narrow, sans-serif"
    fontSize: "0.7rem"
    fontWeight: 700
    lineHeight: 1.2
    letterSpacing: "0.14em"
  mono:
    fontFamily: "JetBrains Mono, ui-monospace, SFMono-Regular, Menlo, monospace"
    fontSize: "0.8rem"
    fontWeight: 500
    lineHeight: 1.4
    letterSpacing: "normal"
rounded:
  none: "0"
  flap: "1px"
  sm: "2px"
  full: "9999px"
spacing:
  xs: "0.3rem"
  sm: "0.55rem"
  md: "0.85rem"
  lg: "1rem"
  xl: "1.25rem"
  rail: "300px"
  header: "52px"
components:
  button-primary:
    backgroundColor: "{colors.lamp-amber}"
    textColor: "{colors.board-void}"
    typography: "{typography.title}"
    rounded: "{rounded.sm}"
    padding: "0.75rem 1rem"
    width: "100%"
  button-primary-hover:
    backgroundColor: "{colors.lamp-amber}"
    textColor: "{colors.board-void}"
    rounded: "{rounded.sm}"
  button-secondary:
    backgroundColor: "transparent"
    textColor: "{colors.ink-dim}"
    typography: "{typography.label}"
    rounded: "{rounded.sm}"
    padding: "0.45rem 0.75rem"
  button-secondary-hover:
    backgroundColor: "transparent"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
  input-field:
    backgroundColor: "{colors.board-void}"
    textColor: "{colors.ink}"
    typography: "{typography.mono}"
    rounded: "{rounded.sm}"
    padding: "0.5rem 0.65rem"
  kpi-flap-cell:
    backgroundColor: "{colors.board-face}"
    textColor: "{colors.ink}"
    typography: "{typography.headline}"
    rounded: "{rounded.none}"
    padding: "0.85rem 0.9rem 0.95rem"
  trade-side-long:
    backgroundColor: "{colors.lamp-green-dim}"
    textColor: "{colors.lamp-green}"
    typography: "{typography.label}"
    rounded: "{rounded.sm}"
    padding: "0.12rem 0.4rem"
  trade-side-short:
    backgroundColor: "{colors.lamp-red-dim}"
    textColor: "{colors.lamp-red}"
    typography: "{typography.label}"
    rounded: "{rounded.sm}"
    padding: "0.12rem 0.4rem"
---

# Design System: AlgoTrader Board

## Overview

**Creative North Star: "Split-Flap Concourse"**

AlgoTrader’s operate surface reads as an airport departure board, not a SaaS dashboard. Matte black plates, condensed uppercase board type, and hairline rules carry density; when a backtest lands, KPI numerals cascade digit-by-digit like mechanical flaps settling into place. Status is lamp language — amber for delay/stress, green for on-time wins, red for cancels and losses — never decorative chrome.

The world lends palette, type, density, and cascade only. Form controls stay ordinary web controls (inputs, selects, ranges) seated in the same matte plates. Surfaces abut through 1px rule gaps rather than floating glass cards or soft shadows.

**Key Characteristics:**
- Matte black ground with off-white flap type and amber delay accent
- Barlow Condensed for board headlines and KPI cascade; JetBrains Mono for prices and blotter cells
- Hairline-ruled rows and 1px gap grids instead of card chrome
- Split-flap digit cascade as the signature motion when a run completes
- Lamp colors encode P&L and feed state; rarity keeps amber sharp

## Colors

A concourse board palette: deep matte plates, warm off-white ink, and three lamp colors for delay, on-time, and cancel.

### Primary
- **Delay Amber** (`{colors.lamp-amber}`): Primary action, focus ring, range thumbs, cascade-in-flight digits, drawdown stress highlights, and feed-running state. Used sparingly so lamps stay legible.

### Secondary
- **On-Time Green** (`{colors.lamp-green}`): Positive P&L, ready feed, long side tags, win indicators. Paired with dim wash (`{colors.lamp-green-dim}`) behind chips and status rings.
- **Cancel Red** (`{colors.lamp-red}`): Negative P&L, short side tags, errors, failed uploads. Paired with dim wash (`{colors.lamp-red-dim}`).

### Neutral
- **Board Void** (`{colors.board-void}`): Page ground and recessed field wells.
- **Board Face** (`{colors.board-face}`): Header, config rail, KPI cells, chart plates, blotter body.
- **Board Raised** (`{colors.board-raised}`): Hover lift and blotter header — one step lighter than face, never a shadow.
- **Hairline Rule / Strong Rule** (`{colors.board-rule}`, `{colors.board-rule-strong}`): Row dividers and plate seams.
- **Flap Ink / Dim / Mute** (`{colors.ink}`, `{colors.ink-dim}`, `{colors.ink-mute}`): Primary type, secondary labels, and section captions.
- **Flap Cell / Edge** (`{colors.flap-cell}`, `{colors.flap-edge}`): Split-flap digit tile body and border.

### Named Rules
**The Lamp Rarity Rule.** Amber is the delay lamp and the primary CTA — not a wash across the UI. Keep large amber fills to Run/Upload actions and cascading digits; everywhere else amber is a stroke, caret, or status lamp.

**The No Glass Rule.** Plates are opaque matte blacks. No translucent glass cards, purple gradients, or multi-layer drop shadows as depth.

## Typography

**Display Font:** Barlow Condensed (with Arial Narrow)
**Body Font:** Barlow (with system-ui)
**Label/Mono Font:** JetBrains Mono (with ui-monospace)

**Character:** Condensed uppercase board headlines feel like destination codes; tabular mono keeps prices and blotter columns locked in columns. UI body stays Barlow at desk weight — readable, not decorative.

### Hierarchy
- **Display** (700, 1.5rem, lh 1, +0.04em, uppercase): Sticky header product name.
- **Headline** (700, clamp 1.35–1.85rem, lh 1): KPI cascade numerals and chart-page title.
- **Title** (700, 0.85–0.95rem, +0.08–0.1em, uppercase): Panel, chart, and blotter section heads; primary button label at 1rem.
- **Body** (500, ~0.78–0.85rem, lh 1.45): Form labels and helper copy in Barlow.
- **Label** (700, 0.65–0.7rem, +0.1–0.14em, uppercase): Section kickers in the rail, metric labels, table headers, badges.
- **Mono** (500–600, 0.72–0.85rem, tabular-nums): Inputs, prices, blotter cells, header feed value, metric sublines.

### Named Rules
**The Two-Voice Rule.** Board Condensed owns headlines, KPI flaps, and uppercase chrome. JetBrains Mono owns every number a trader might compare. Do not set KPI cascade values in mono or blotter prices in Condensed.

## Layout

Root font size is 14px. Shell is a sticky board header (`52px`) over a two-column grid: sticky strategy rail (`300px`) + fluid results workspace. Rail padding ~1rem; results pad 1–1.25rem. KPI strip is a six-column 1px-gap grid; charts sit 1.6fr / 1fr in the same seam language; blotter is a full-width ruled plate with sticky column headers and max-height scroll (~380px).

Breakpoints observed: ≤1200px KPI → 3 columns and charts stack; ≤900px rail stacks above results and header stats hide; ≤600px KPI → 2 columns, brand type tightens, Board badge hides. Chart analysis page mirrors the rail width with a 300px overlay sidebar that stacks under 800px.

### Named Rules
**The Ruled Seam Rule.** Sibling plates share a 1px `{colors.board-rule-strong}` gap or border — never a gutter of empty void or a floating margin card.

## Elevation & Depth

Depth is tonal, not shadowed. Face → raised → void steps replace drop shadows. The only intentional inset light is on flap digit tiles (split-flap bevel). Status dots use a soft 3px lamp-dim ring as a lit bezel, not ambient page glow. Primary button presses with a 1px translate, not a shadow lift.

### Named Rules
**The Flat Plate Rule.** Surfaces stay flat at rest. Do not invent offset box-shadows for cards, charts, or the rail.

## Shapes

Near-square geometry: global radius is `2px` (`{rounded.sm}`). Flap digits use `1px`. Status lamps and range thumbs are full circles. Range track is a 3px hard bar with no radius. Scrollbar thumbs are square (`0`). Corners never read as soft SaaS pills.

### Named Rules
**The Hard Edge Rule.** Prefer `2px` or sharper. No `rounded-full` pills for buttons, badges, or chips — trade-side tags stay tight `2px` capsules.

## Components

### Buttons
- **Shape:** Near-square (`2px`); full-width on the rail.
- **Primary:** Amber fill, void ink, Barlow Condensed uppercase +0.1em, sticky at rail bottom for Run. Hover brightens (~1.08); active nudges down 1px; disabled at 0.45 opacity. Loading swaps label for a void-ring spinner.
- **Secondary / Ghost:** Transparent with strong-rule stroke; Condensed uppercase; hover warms border to amber and ink to full.

### Chips
- **Trade side tags:** Condensed uppercase micro-labels on green/red dim washes — long/short only.
- **Board badge / trades count:** Mute ink, strong-rule stroke, `2px` radius — destination tags, not filters.

### Cards / Containers
- **Not floating cards.** KPI cells, chart plates, and blotter are board faces separated by hairline seams. Hover lifts cell background to `{colors.board-raised}` only.
- **KPI flap strip:** Six equal cells; label mute Condensed; value Condensed cascade; subline mono. Cascading values light amber until settled; positive/negative settle green/red. Drawdown highlight cell uses raised face + amber value.
- **Internal padding:** ~0.85–1rem on plates; table cells ~0.55 × 0.85rem.

### Inputs / Fields
- **Style:** Void well, strong-rule stroke, `2px` radius, JetBrains Mono tabular (selects use Barlow UI). Amber caret; focus swaps border to amber (no glow ring beyond `:focus-visible` outline).
- **Upload well:** Dashed strong-rule on void; hover/drag paints amber border + amber-dim wash.
- **Range:** 3px strong-rule track, 14px amber circular thumb; live value in amber mono beside the label.
- **Error / success:** Status text flips to cancel red or on-time green; no extra chrome.

### Navigation
- Sticky header: amber 28px mark tile + Condensed product name + optional Board badge; right feed lamp + mono status.
- Chart page: Condensed “Back to Board” ghost link above title; overlay toggles in a 1px-gap list with amber-checked square boxes.

### Split-Flap Digit (signature)
Mechanical digit tiles inside KPI values: gradient flap face, 1px edge, center hairline, inset bevel. Cascade scrambles characters (~560–780ms) then settles; mid-cascade ink is amber.

## Do's and Don'ts

### Do:
- **Do** cascade KPI numerals with flap tiles when a backtest completes — that motion is the brand beat.
- **Do** keep prices, blotter cells, and numeric inputs in JetBrains Mono with tabular nums.
- **Do** separate plates with 1px rules or gap grids on `{colors.board-rule-strong}`.
- **Do** encode win/loss and feed state with green / red / amber lamps only.

### Don't:
- **Don't** introduce floating glass metric cards, soft multi-shadow elevation, or purple-gradient chrome.
- **Don't** set board headlines or KPI cascade values in Inter, Roboto, system-ui display, or other default stacks.
- **Don't** use large rounded pills or card radii — stay at `2px` or sharper.
- **Don't** flood the UI with amber fills; reserve amber for CTA, focus, cascade, and delay stress.
