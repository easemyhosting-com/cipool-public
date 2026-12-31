# CIPool design system

Proposed dashboard design. See [BRAND.md](BRAND.md) for product terminology and copy.

Palette: **Harbor Navy**. Type: **Bricolage Grotesque + Red Hat Mono**. The sidebar Theme control defaults to System and remembers an explicit Light or Dark choice in this browser.

## Color tokens
| Token | Role | Light | Dark |
|---|---|---|---|
| bg | Page | #F1F4F8 | #0E1621 |
| surface | Cards, sidebar | #FFFFFF | #152231 |
| line | Borders, dividers | #D8DFE8 | #243447 |
| ink | Text | #131F2C | #E6EDF5 |
| ink-muted | Secondary text | #566474 | #93A3B5 |
| brand | Primary actions, busy slots, quota in the safe zone | #1E4E8C | #6FA3F0 |
| on-brand | Text on brand | #FFFFFF | #0A1626 |
| ok | Online, healthy | #2B8A57 | #5BD08A |
| warn | Backoff, low remaining hosted minutes | #B06A00 | #F0A93B |
| danger | Failed, critical hosted usage | #C03A33 | #FF7B72 |
| dry-run | Dry-run mode indicator and banner only | #7048B8 | #B79BF2 |

Tints: banners and strips use `color-mix(in srgb, <color> 12%, surface)` with a 40% border mix.

## State vocabulary
| State | Color | Icon | Label |
|---|---|---|---|
| Hosted, safe | brand | ● | On hosted runners |
| Low remaining hosted minutes | warn | ▲ | Getting close |
| Critical hosted usage | danger | ✕ | Hosted minutes low |
| Connection check passed | ok | ✓ | Passed |
| Worker online | ok | ● | Online |
| Worker backing off | warn | ▲ | Backoff |
| Dry run | dry-run | ◇ | Dry run |

Use **Would switch to pool** for a routing preview and **Switched to pool** after a confirmed routing write. Live mode by itself confirms only the mode. Usage warning levels remain open.

## Typography
- Sans: **Bricolage Grotesque** (400, 600, 800). UI text and headings.
- Mono: **Red Hat Mono** (400, 600, 700). Every number, including the hero number, repo name, timestamp and CLI command, with `font-variant-numeric: tabular-nums`.
- Scale (px): 13 / 15 / 18 / 24 / 36. 36 is the hero number only.
- Weights: 400 body, 600 labels and names, 800 for the page title and 700 for the hero number.
- Line height 1.5 for body, 1.1 for 36px. Line length under 70 characters.
- Sentence case. No all caps.

## Spacing and shape
- Spacing scale: 4, 8, 12, 16, 24, 36.
- Radius: 6 for dots and slots, 10 for buttons and strips, 14 for cards. Pills only for chips.
- Borders over shadows. Cards are surface plus a 1px line. No shadows.

## Overview layout
Both layouts start with:
1. Status sentence as the page title, with slots in use and jobs waiting below it.
2. Persistent dry-run banner (dry-run color), only in Dry run mode.
3. "What must I do?": every item has a link to where it is done. It stays visible when there is nothing to do.

**Slot board** (default):

4. Quota gauges, one per GitHub account, with the effective reserve marked. Show the routing decision separately from gauge severity.
5. Queue in dispatch order, split into jobs with a runner assigned or starting, jobs that can start and jobs that are not starting yet, each with its reason.
6. One lane per worker and one box per slot (more than four free slots share one box with a count): brand border and tint for a runner, dashed dry-run color for a planned job, dashed gray for free. Workers that need a look come first, with a warn border.

**Briefing**: "What is waiting, and why?", "Who is working?" and "What am I saving?", as plain rows without cards.

Disabled workers fold into one row in both.

Sidebar 232px on desktop. Below 760px, the sidebar collapses to a top bar and cards stack to one column.

The light theme uses darker text shades for healthy, warning, and error labels. See the dashboard stylesheet for the implemented foregrounds and field boundaries.

## Components
- **Gauge:** 16px high pill track, fill colored by state, ticks 2px ink at 55% opacity, labels in mono 13px under the track. Always shows "used of limit" and "left."
- **Slot dot:** 22px square, radius 6. Empty is a 2px line border, busy is filled brand.
- **Headroom bar:** 6px high. Fill is ok above 30% free, warn at 10 to 30%, danger below 10%. Value in mono beside it.
- **Button:** primary is brand fill, secondary is surface with a line border. 10px radius, 600 weight.
- **Strip (attention):** warn tint, bold warn title, one sentence, one or two buttons.
- **Banner (dry run):** dry-run tint, bold label, one sentence on what is and is not happening.

## Rules
1. Warn is never used for dry run. The dry-run color is reserved for it.
2. State is never color alone: color plus icon plus label.
3. Numbers are always mono and tabular.
4. Disabled items collapse by default.
5. Body text meets 4.5:1 contrast against its surface in both themes.
6. Motion only answers an action (expand, copy, toggle). Respect `prefers-reduced-motion`.
