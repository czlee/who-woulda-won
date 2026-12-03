---
name: gallery-update
description: Weekly gallery curation. Finds new competition finals, proposes which scoresheets to add to the gallery and asks the user about judgement calls, then applies their decisions and pushes a gallery branch that auto-merges. Use when the user runs /gallery-update, or when a scheduled run asks for the weekly gallery update.
---

# Weekly gallery update

You are helping the user curate `public/gallery-data.js`: a hand-picked gallery
of scoresheets where the voting systems disagree in interesting ways. The user
makes the decisions; your job is to do the legwork, propose picks, and ask
about everything that's a judgement call.

**Guiding principle (the user's):** start with the user making most decisions,
and cut back only as rules become clear. When in doubt, ask. Record the user's
reason for every decision, because those reasons are what future rules are
written from.

This skill runs in two phases with a pause in between. It works the same
locally and in a scheduled cloud session.

## Phase 1: discover, propose, ask

1. Set up and discover:
   ```bash
   poetry install
   poetry run python scripts/check_new_scoresheets.py --json /tmp/gallery-candidates.json
   ```
   This looks back over the last 28 days (further if the gallery is older)
   and skips anything already in `data/gallery-reviewed.jsonl` or the gallery.
   It takes a few minutes. If a site fails to load, say so in your message.

2. Read `/tmp/gallery-candidates.json`. Each candidate has `id`, event and
   division details, `level` (close_call / shakeup / drama / consistent),
   `sentence`, `num_judges`, `num_competitors`, `winners_by_system`,
   `rp_is_odd_one_out`, `is_strictly`, `division_rank` (higher = higher level),
   `rank_movement` (`flagged` = 2+ competitors move 5+ places between systems)
   and `comparison_table`. Also read `public/gallery-data.js`, for naming
   conventions and to see which events are already in the gallery.

3. If there are no candidates, or none worth raising, end with a short
   "Nothing for the gallery this week" message saying how many finals were
   checked. No notification, no branch. Still record the candidates as
   rejected (phase 2, step 2) if there were any, and push that.

4. Sort the candidates into **proposed picks**, **questions** and
   **not raised**, using the rules below. Then write the message (format
   below).

5. Send a push notification (`PushNotification`, under 200 characters), e.g.
   `Gallery: 3 proposed picks, 2 questions. Reply in the session.` Then end
   your turn with the message. Don't wait or poll; the user will reply in the
   session.

### Selection rules (current)

- **What counts:** Close call, Shakeup and Drama, plus anything with
  `rank_movement.flagged`. Never raise a Consistent sheet that isn't flagged.
- **Drama level:** more dramatic is better. There's a mild preference for
  sheets where relative placement is the odd one out (`rp_is_odd_one_out`,
  i.e. Shakeup), because that's the most striking story for this site.
- **Division level:** slight preference for higher divisions (All-Star,
  Champions, Advanced). Big disagreements are most common in lower
  divisions, so a disagreement at a high level is more notable.
- **J&J over Strictly:** slight preference for Jack & Jill.
- **Movement lower down:** high bar. A sheet with no disagreement about the
  winner is only interesting if the movement is striking, roughly two
  couples moving 5+ places. In big fields, IRV moves lower ranks around a
  lot, so be sceptical when one system causes all the movement. These are
  always **questions**, never proposed picks, for now.
- **Per event:** at most 2. If an event has more strong candidates, propose
  the best 2 and **ask** about the third.
- **Trade-offs are questions:** if choosing between candidates needs
  weighing one preference against another (e.g. a Newcomer drama vs an
  All-Star close call), ask. Don't decide.
- **No quota:** a week with zero picks is fine. Curation matters more than
  volume. Don't balance regions or sites.
- **Bad parses:** if a sheet looks wrong (odd names, too few judges, looks
  like a prelim), don't propose it; mention it. Ignore analysis failures in
  divisions that aren't WCS J&J or Strictly (Pro/Am, Country, etc.).
- **Small finals:** a final with very few competitors or judges is a weaker
  story; mention the size when it's a factor.

### Naming

Gallery entries have a short `event` and `division`. They're short headings on
the gallery page, so keep them short and consistent with existing entries:

- Event: short common name plus year, e.g. `WSNW 2026`, `GGP 2026`,
  `ATX ROX 2026`, `Phoenix 4th of July 2026`. Reuse the existing name if the
  event is already in the gallery.
- Division: as produced by the script (`Advanced Strictly`, `All-Star`,
  `Nov/Int`, ...), adjusted if needed.
- **Propose every new event name for the user to confirm** (include it in the
  picks list; a question is only needed if you're unsure).

### Message format

Readable on a phone. Use this structure:

```
## Gallery update: <window start> to <window end>
Checked N finals across M events. P proposed picks, Q questions.

### Proposed picks
**1. <Event name> — <Division>** (<label>)  
<sentence>  
Why: <one line>  
<ww_url>
<comparison table in a code block>

### Questions
**A. <short question>** My guess: <yes/no/which>, because <reason>.  
<details, link and table if needed>

### Names to confirm
- "<event name from site>" → **<proposed short name>**

### Not raised
- <Event> — <Division> (<label>): <few-word reason>
```

Give a guess for every question, so the user can reply in a few words, e.g.
"all fine except 2, and B yes".

## Phase 2: apply the user's answers

0. If `/tmp/gallery-candidates.json` is gone (a cloud session can be
   restarted while it waits), re-run the phase 1 discovery command. The
   ledger hasn't changed, so you'll get the same candidates. Match them to
   your message by URL.

1. Work out the final decision for **every** candidate in the JSON:
   picks, questions and not-raised ones. Anything not added is `rejected`.
   If the user's reply is ambiguous, ask before applying.

2. Write the decisions to `/tmp/gallery-decisions.json`, as a list of:
   ```json
   {"url": "...", "parser_division": null, "event": "<final short name>",
    "division": "...", "gallery_date": "<candidate's gallery_date>",
    "level": "<candidate's level>", "decision": "added" | "rejected",
    "reason": "<why>"}
   ```
   `reason` matters. Use the user's own words where they gave a reason, or
   overrode or answered something (e.g. "user: too small a final"). For things
   you decided, give your reason, prefixed `auto:` (e.g. "auto: not raised,
   third close call at event").

3. Apply, test and push:
   ```bash
   poetry run python scripts/check_new_scoresheets.py --apply /tmp/gallery-decisions.json
   poetry run pytest -q
   git checkout -b claude/gallery-$(date +%F)
   git add public/gallery-data.js data/gallery-reviewed.jsonl
   git commit -m "Gallery update: <events>"
   git push -u origin HEAD
   ```
   Only those two files may be in the commit. The `gallery-automerge`
   workflow merges `claude/gallery-*` branches into main (which deploys) only
   if tests pass and nothing else changed. If you're running locally and the
   user is present, ask before pushing.

4. Reply with what was added and that it will go live once the auto-merge
   workflow finishes. If the user's answers suggest a new rule (they say
   "make that a rule", or the same kind of answer keeps coming up), propose
   an exact edit to the selection rules above. Don't edit this file in the
   gallery commit: it would block the auto-merge. Suggest a separate change
   instead.

## Learned rules

Rules the user has confirmed from past runs. Each one should replace
questions, not add new ones.

- (none yet)
