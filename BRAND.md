# CIPool brand

## What CIPool is

CIPool is a self-hosted controller that tracks GitHub Actions hosted minutes by account. It can route jobs from opted-in private repositories to one-job runners on your own workers when an account approaches its allowance.

**Core job.** Keep opted-in CI running by using hosted minutes first and switching eligible work to the pool as the account approaches its allowance.

## Audience

A solo developer or small team runs CIPool on machines they manage. They may glance at the dashboard from across a room or open it during an incident. They need to see the controller mode, minutes left, work running or waiting, and the next action they can take.

## Personality

- **Dependable.** Keep mode, usage, and job state in predictable places and label estimates and previews.
- **Frugal.** Give measurements a unit and remove copy that repeats a visible heading, status, or control.
- **Quietly playful.** Allow one short, light line after a clear empty or success message, such as "No jobs waiting for the pool. A quiet spell."

Keep warnings, errors, permission requests, live-mode confirmations, and diagnostic logs literal.

## Voice and tone

| Rule | Say this | Avoid |
|---|---|---|
| Use a verb that names the action. | Preview routing | Preview now |
| Name the resource and the condition. | No compatible worker has a free slot. | No free slot on a compatible machine |
| State the effect of the current mode. | Dry run. CIPool starts no runners and writes no GitHub variables. | No live changes |
| Give the observed cause and a recovery step. | Port 22 did not answer. Check the worker address and whether the worker is online. | SSH check failed. Try again. |
| Confirm the outcome that actually happened. | Routing preview complete for 2 repositories. | ok |
| Use sentence case in UI, CLI, and logs. Preserve acronyms and exact identifiers. | Live, SSH login, `CI_RUNNER` | LIVE |

| Moment | Tone | Example |
|---|---|---|
| Normal | State the fact in one line. | 580 min left this billing month. |
| Warning | Name the risk and its effect. | worker-1 is backing off. CIPool skips it until the retry. |
| Error | Name the failed action, give the known cause, and offer a fix. | Could not check worker-1. Port 22 did not answer. |
| Success | Confirm the completed action. | worker-1 enabled. |

## Naming and terminology

Write **CIPool** as one word with capitals C, I, and P. Use lowercase `cipool` for the executable, service identifier, or login where that is its literal name.

| Term | Meaning |
|---|---|
| Pool | The shared self-hosted capacity available across participating accounts and repositories. |
| Hosted | GitHub-hosted runners and the minutes those runners consume. |
| Worker | A configured execution target that supplies slots. It can be a Docker host or a Kubernetes namespace. |
| Runner | A one-job execution process registered with GitHub. In CIPool it runs in a container or pod on a worker. |
| Slot | One worker capacity unit occupied by one runner at a time, including a runner that is starting. |
| Queue | Jobs waiting for pool capacity. CIPool considers priority first, then the oldest job at that priority. |
| Dry run | Controller mode that reads usage, checks workers, and records previews. Local settings can be saved. No runners start and no GitHub routing variables are written. |
| Live | Controller mode that permits runner launches and GitHub routing writes for eligible work. |
| Backoff | A temporary retry delay after a worker check or runner launch fails. Use **Backoff** as a short label and explain the effect alongside it. |
| Reserve | The effective number of hosted minutes held back as a buffer for an account. The router uses it when deciding whether to switch to the pool. |

Avoid *machine*, *node*, and *fleet* as synonyms for worker or pool. Call the dashboard landing page **Overview**. Keep literal commands, config keys, and labels such as `fleet` unchanged. Prefer *repository* in prose and `owner/repo` for the identifier. Use *included hosted minutes* when the allowance is known to be included in the plan.

## Copy patterns

| Pattern | Template and example |
|---|---|
| Primary button | Verb + object. **Preview routing**, **Register and check**, **Enable worker**. |
| Status label | Name the actual state. **Dry run**, **Live**, **Backoff**, **Would switch to pool**, **Switched to pool**. Use the last label only after a confirmed routing write. |
| Error | Failed action. Observed cause. Recovery instruction and button. **Could not check worker-1. Port 22 did not answer. Check the worker address.** Button **Check again**. If the cause is unknown, describe the failed step and give the next check. |
| Empty state | Say what is absent, then give the next step or explain what will appear. **No accounts yet. Connect GitHub to see hosted minutes.** **No jobs waiting for the pool. Jobs that request pool runners appear here.** |
| Confirmation | Repeat the action and state the consequence. **Go live? CIPool can start runners on enabled workers and update routing variables for eligible repositories.** Buttons **Go live** and **Cancel**. Explain the owner approval and dry-run checks before confirmation. |
| Toast or inline feedback | Confirm the completed action. **Routing preview complete for 2 repositories. No GitHub variables changed.** |
| Numbers and units | Format counts with thousands separators and put a space before units. **1,420 of 2,000 min used**, **580 min left**, **200 min reserved**, **2 of 4 slots in use**, **7 GiB free**. Label estimated usage and show **Usage unknown** when unavailable. |

Keep the action name across the flow. Use **Preview routing**, **Previewing routing…**, and **Routing preview complete**. Use **Check again** for a completed or failed connection check that can be repeated.

## Logo and wordmark

Proposed direction (assumed). Set **CIPool** in the design system's bold sans face with tight tracking. Pair it with two stacked, rounded horizontal strokes. Center the shorter lower stroke below the longer one. Start with the proportions in the supplied 26 px mockup.

- **Clear space.** Leave at least one stroke thickness around the full mark or lockup (assumed).
- **Minimum size.** Start at 24 px for the symbol and 16 px type for the wordmark on screen (assumed). Check legibility at 100% zoom.
- **One color.** Use solid fills for both strokes and preserve the gap.
- **Dark backgrounds.** Use the contrast-safe light mark and wordmark. Preserve the same proportions.
- **Misuse.** Keep the stroke order, alignment, and relative widths fixed. Avoid stretched marks, glows, gradients, and a lowercase product wordmark.

## Color meaning

| Color role | Meaning |
|---|---|
| Brand navy | Primary actions, occupied slots, and hosted usage within its safe range. |
| Green | A verified healthy state or a check that passed. |
| Amber | Attention or degraded operation, including backoff and low remaining minutes. Reserve it for warnings. |
| Red | Failure or a critical resource condition. A red usage gauge alone says nothing about whether routing changed. |
| Dry-run purple | Reserved exclusively for the dry-run mode indicator and banner. |
| Neutrals | Text, dividers, inactive states, and supporting information. Label **Offline**, **Disabled**, and **Unknown** explicitly. |

Pair every status color with a written label and a recognizable icon or shape. See [DESIGN.md](DESIGN.md) for palette and component values.

## Typography principles

Use sans for headings, labels, and sentences. Always use tabular mono for displayed numbers, including the largest usage figure, plus timestamps, durations, repository identifiers, CLI commands and output, and config literals. Use sentence case and preserve exact names such as GitHub, SSH, and `CI_RUNNER`. See [DESIGN.md](DESIGN.md) for the type scale.

## Iconography and imagery

Use simple outline icons with a consistent stroke weight. Pair a circle with **Online**, a check with **Passed**, a triangle with **Backoff** or another warning, a cross with **Failed**, a hollow circle with **Offline**, and a diamond with **Dry run**. Use a visible label with each status. Hide accompanying decorative icons from assistive technology.

Use gauges and slot indicators to show real values. Keep mascots, stock illustration, gradients, glassmorphism, and celebratory effects out of the dashboard.

## Principles

1. Make the hosted-minutes gauge the largest routine metric. Show used, allowance, left, and effective reserve for each account with available data.
2. Keep the controller mode visible. Distinguish expected routing, applied routing, and jobs actually running.
3. Put actionable attention items before worker and queue details. Hide the strip when it is empty.
4. Collapse disabled workers by default under a labeled count. Keep draining workers and their tracked runners visible until drain completes.
5. Keep the queue in priority order, then oldest first. Show why each waiting job is blocked or which worker the preview selected.

## References and anti-references

| Reference | What to use |
|---|---|
| Tailscale admin console | A scannable list of devices and connection states. |
| Vercel deployments list | Short status labels that stay aligned across rows. |
| GitHub Actions run list | Familiar job states and a clear route to details. |
| Harbor Navy overview mockup | Hierarchy for mode, hosted minutes, workers, and queue. Validate all sample behavior against CIPool. |

| Anti-reference | What to avoid |
|---|---|
| Grafana-style panel walls | Equal visual weight for routine metrics and urgent items. |
| Glass and gradient-heavy dashboards | Surface effects that compete with readings and status colors. |
| Mascot-led interfaces | Character art that takes space from operational information. |

## Do and don't

| Do | Don't |
|---|---|
| **CIPool** in the sidebar | `cipool` as the product wordmark |
| **Would start a runner on worker-1** | `Dry-run candidate` |
| **No compatible worker allows this repository** | `No compatible machine allows this repository` |
| **Could not preview routing** | `Not saved` for a preview failure |
| **200 min reserved** | `reserve 200` |
| **Live** | `LIVE` |

## Accessibility commitments

- Meet WCAG AA contrast in each supported theme. Use at least 4.5:1 for normal text, 3:1 for large text, and 3:1 for essential non-text indicators and control boundaries.
- Give every state a visible label. Provide accessible names for icon-only controls and text equivalents for gauges and slot counts.
- Keep focus visible and unobscured. Verify keyboard access to primary actions, confirmations, and collapsed worker groups.
- Honor `prefers-reduced-motion`. Show the same progress and outcome in text when animation is reduced.
- Check the overview at 100% zoom from the agreed viewing distance. The mode, usage and units, queue count, and first attention item must be readable without hover. Check at 200% zoom that the same information and controls remain available.

## Open questions

- What display size and viewing distance should the overview support? The logo minimum and clear space need visual validation at those sizes.
- Should an early usage warning use a fixed percentage or a reserve-relative rule? It must remain distinct from the controller's routing decision.
- Which additional recovery actions can the dashboard support with existing endpoints? Use **Check again** where a repeat check is already available.
