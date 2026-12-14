# Web app plan: onboarding + Scrape→Rank→Apply→Interview→Outcome

Status: proposed, not yet built (as of this file's commit). Update this file's
Status line as phases ship.

## Why

The web app currently has no onboarding and no job discovery - just a blank
"paste your profile" box and a manual "add a job" form. The rest of this repo
(`/setup`, `/scrape`, `/rank`, `/apply`, `/interview`, `/outcome`) already
covers that whole flow, but those are Claude Code agent commands (prompts
that need an interactive tool loop - WebSearch, Bash, Read/Write) and can't
be called from a Flask request handler. This plan ports each stage's *logic*
into real backend code the web app can run per-request, rather than trying
to invoke the commands themselves.

## Phase 1 - Onboarding

Replaces the blank profile textarea with a short wizard (modeled on
`/setup`'s path structure, simplified for web):
1. **Basics** - name, location, work auth, languages
2. **Background** - paste CV text (as now) + structured fields: target
   roles, target sectors, deal-breakers, salary floor
3. **Confirm** - show the parsed summary back, let them edit before saving

Storage: `users.profile` (exists) plus new structured fields (JSON column or
separate columns) so later phases can query without re-parsing free text.

## Phase 2 - Scrape (job discovery)

Port `/scrape`'s approach: build search queries from the structured profile
fields, run them via the Anthropic web-search tool server-side, dedupe
(reuse `tools/job_key.py`'s logic), store results in a new `postings` table.

UI: "Find jobs" button -> list of candidates (title, company, snippet, link)
with "Add to tracker" per row.

**Decision, recommended default:** on-demand (button-triggered) for v1, not
a scheduler - no new infra, ships faster. Scheduled background search is a
clean v2 addition on the same code later.

## Phase 3 - Rank (triage score)

Port `/rank`'s triage scoring: posting + profile only (no company research),
run automatically on every scraped batch, shown as a sort/filter on the
discovery list before the user commits to anything.

## Phase 4 - Apply (deepen what exists)

Current Evaluate/Tailor actions are already a lighter version of this.
Upgrade to match `/apply`'s depth: add a company-research step (web-search
the company) before scoring; keep CV bullets + cover letter generation.

## Phase 5 - Interview

New: once an application's status flips to "interview," surface a "Prep for
interview" action generating STAR-style talking points + likely questions
from the posting + profile, ported from `/interview`'s framework. No live
mock-interview chat in v1 - separate, bigger feature.

## Phase 6 - Outcome

Mostly exists (status field covers drafted -> offer/rejected). Add: a "log
outcome" note field + optional follow-up draft when an application goes
quiet, ported from `/outcome`'s Step 2b idea.

## Frontend shape

Sidebar grows from 3 tabs to: **Onboarding** (first-run only) -> **Discover**
(Scrape+Rank list) -> **Applications** (existing tracker, extended with
interview-prep and outcome-note actions per row) -> **Profile**. Discover
feeds Applications via "Add to tracker."

## Build order

Independently shippable/testable in this order:
1. Onboarding
2. Scrape + Rank
3. Interview + Outcome polish
4. Apply upgrade (company research)
