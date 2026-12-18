# Weekly Dive — brief for a new session

Read this first. It exists so a fresh conversation is useful immediately, and
so nothing important depends on a chat window that will eventually be
summarised or lost.

**The repo is the memory, not the conversation.** Decisions live in commit
messages, code comments and `docs/`. If you decide something here that matters
next month, write it down where the code is.

## What this is

A weekly news digest for the saltwater/reef aquarium hobby, published as
**Weekly Dive** under **The Lone Aquarist** at <https://www.theloneaquarist.com>.
It aggregates and credits other people's reporting; it does not write its own.

The editor is a reefkeeper, not a journalist by trade, and the project doubles
as a way to learn AI tooling end to end.

Repo: `MUXWilliams/Daily-Dive` (the name predates the rename; leave it).

## Hard rules — do not break these without being asked twice

1. **Every item credits and links its source.** Enforced in `models.Item`, not
   in a prompt. An item cannot be constructed without a source name, title and
   resolvable URL, and `assert_attributable` re-checks at render time.
2. **RSS/API only. Never scrape, never forge a User-Agent.** Reef2Reef,
   Humble.Fish, Reddit and YouTube's RSS all block us. The answer has always
   been to find a sanctioned door (the YouTube Data API, Bluesky RSS, IMAP
   newsletters, editor's picks) or to leave the source out.
3. **Never publish anything invented.** A page built from test fixtures once
   reached the live site carrying five fake headlines credited to Reef Builders
   and Reef2Reef. `.github/workflows/deploy.yml` now refuses to deploy any file
   containing `[SYNTHETIC]` or `example.invalid`.
4. **Picks never carry an author.** Forum members did not ask to be published.
   A pick credits the site — "Reef2Reef", never a username. There is no author
   field on the form and a test asserts an author can never be set.
5. **Untrusted inputs need allowlists.** The IMAP mailbox and the GitHub issue
   bucket both look private and are not. Senders and issue authors are
   allowlisted explicitly.
6. **Secrets come from the environment only** — never `sources.toml`, the
   database, a log line, or a page.

## The pipeline

`ingest → normalize → dedupe/archive → shorts filter → recency → Bluesky links → score →
picks → collapse → resource → render → commit → deploy → send`

- **Newsletter sources are three steps, not one.** Sign up with
  `theloneaquarist+feeds@gmail.com`; a Gmail filter labels it `digest`; then add
  a `[[source]]` block with the sender. The plus-tag and the label are different
  things and easy to conflate — `+feeds` is what goes in a signup form, `digest`
  is the only thing the code reads. Miss the third step and the mail arrives,
  gets labelled, and is silently ignored.
- **`sources.toml`** is the file edited most. 29 live sources: 10 Bluesky accounts,
  8 YouTube channels via the Data API, 4 IMAP newsletters, 3 WordPress feeds,
  2 OpenAlex journal queries, 2 others.
- **`bluesky.py`** looks up public post records after the age and limit filters.
  Use one unambiguous external target, retaining the post in `extra.discovered_via`.
  The date is when it was shared. Only query Bluesky and Crossref APIs and
  HEAD known shorteners without following redirects to arbitrary publishers.
  Evidence can be a Crossref record, link preview or just the post. No page
  scraping. Keep the RSS post on failure. Stage both identities for the normal
  successful archive write. Offline runs never do these lookups.
- **Before We Dive In** uses the same _opening.html.j2 for web and email.
  The score pass supplies short intro_title and teaser fields. Fall back to
  the full title and first gist sentence. Pick up to three stories with editor
  picks first. Each new format and topic receives a 0.03 relevance bonus
  for this selection only. Keep all stories in the issue body.
- **`score.py` + `prompts/score.system.md`** — one Haiku pass over every item,
  batched. Assigns a category, a 0–1 relevance, a promo flag and a ≤40-word
  gist, with an optional headline repair. Below `DEFAULT_THRESHOLD` (0.45) is dropped. Costs about 3c a run; total
  spend to date is well under a dollar. Every verdict is stored in `scores`,
  including the drops — that is the only place a false negative is visible.
- **`picks.py`** — the editor files stories the crawler cannot reach as GitHub
  issues labelled `pick`. They join after scoring (so the model cannot drop
  them) and are prepended (so they survive `collapse_similar` and lead their
  section).
- **`render.pick_resource` + `thumbs.py`** — one video is promoted out of its
  category to a **Resource** section at the foot of the page, with a still.
  Chosen by `RESOURCE_WORDS` (how-to / tips / tricks / mistakes) over raw score,
  because the section should hold something you'd come back to. Resource is
  deliberately **not** a `Category` member — the enum stays closed so the model
  cannot file things there.
- **`render.py` + `templates/`** — HTML only. No model writes prose. Every page
  renders from a template, including `about.html`, which was static until it
  spent weeks calling the publication by its old name.

## Conventions learned the hard way

- **Probe before configuring.** `daily-dive probe` reports HTTP verdict, entry
  count, newest-entry age and feed title. Six feeds parsed fine and had
  published nothing in years; three of those I had already recommended.
- **Never type an outlet name from memory.** `name` is the credit line. A web
  search for a channel ID confidently returned the name of the person behind
  it, which is not what the channel is called. Ask, or read it from the API.
- **The publish gate is duplicated on purpose** — in `cli._is_publishing_run`
  and in the workflow. A partial run (`--source`/`--limit`) must never record
  items as published or close pick issues. A test asserts both check the same
  conditions.
- **Nothing a run consumed is written down until it publishes.** The seen log
  and the HTTP cache are flushed by `cli._remember`, inside that same gate,
  never during ingest. Writing them at fetch time meant a failed run destroyed
  the week it failed on: 2026-09-04 fetched 113 items, scored none of them,
  and left behind a full seen log and 35 fresh ETags, so a re-run found nothing
  new and every feed answered 304. The week came back only by restoring the
  database from git. It also disarmed the catch-up cron, whose entire job is to
  retry a few hours later. Ingest reads the seen log; it does not write it.
- **"Automatic" is a run, not an event.** A Friday run arrives either as
  `schedule` or as a `workflow_dispatch` from `trigger/worker.js` with
  `automatic: true`. Anything that decides scoring, sending or the guard's skip
  checks `github.event_name == 'schedule' || inputs.automatic`. Testing for
  `schedule` alone would publish the Worker's run unscored and unsent. The
  Worker uses `workflow_dispatch` rather than `repository_dispatch` for its
  token: the first needs only Actions: write, the second Contents: write, which
  could push code to `main`.
- **"Already sent" means this Friday's issue: dated today or yesterday by
  UTC.** The guard and the `--weekly` send check both look back
  `cli.SAME_FRIDAY_DAYS` (1) days, because a Pacific Friday spans two UTC dates.
  It used to be same-date only, and on 2026-11-20 a fallback after midnight UTC
  sent a second, 2-item issue. Then it was 6 days, and on 2026-11-27 that stray
  issue held the Worker's 7 a.m. run back until a fallback sent it at 17:44.
- **Cron day numbers differ between Cloudflare and GitHub.** Cloudflare counts
  1 = Sunday, GitHub 0 = Sunday, so `5` is Thursday on one and Friday on the
  other. `trigger/wrangler.toml` names the day (`FRI`); a test rejects a number.
  The first deploy used `5` and the dashboard read Thursday.
- **`daily-dive preview`** renders the template against a frozen fixture — free,
  offline, deterministic. Use it for any layout change. `--artifact` emits the
  form used for the hosted staging page.
- **Verify in a browser, not by assertion.** Playwright + Chromium are
  available (`/opt/pw-browsers/chromium`). Sticky headers were "fixed" twice
  before a real browser proved which change actually did it.
- **Don't pipe pytest through `tail` in a `&&` chain.** It masks the exit code,
  and a failing test gets pushed.
- **Some journals are denied outright.** `normalize.DENIED_VENUES` drops
  OpenAlex papers from listed journals before they are scored. It exists
  because "International Journal of Scientific Research in Science and
  Technology" tripped Buttondown's spam blocklist on 2026-10-09 and the email
  was refused. The blocklisted phrase was only the first part of that name, so
  matching is on the **whole name, never a fragment**, which would also catch
  unrelated journals. Every entry is an editorial decision about a real
  publisher: added by hand with a dated reason, never from memory or from
  someone else's list. A test enforces the comment.
- **Images are fetched at build time and committed, never hotlinked.** A
  hotlinked thumbnail makes every reader's browser call Google just by opening
  the page, breaks the offline preview, and gets stripped by mail clients later.
  `thumbs.py` validates JPEG magic bytes and dimensions before writing, because
  YouTube answers a missing `maxresdefault` with a 200 and a 1 KB grey
  rectangle. Committed thumbnails are **never** deleted — back issues reference
  theirs forever.

## Where things are

| | |
|---|---|
| Live site | <https://www.theloneaquarist.com> |
| Back issues | `/archive.html`, permalinks at `/issues/YYYY-MM-DD.html` |
| Build | `.github/workflows/daily.yml` — Friday 7 a.m. Pacific, plus manual |
| Friday trigger | `trigger/` — a Cloudflare Worker that starts the build on time; GitHub's schedule is the late fallback |
| Redeploy | `.github/workflows/deploy.yml` — publishes committed `site/` as-is |
| Editorial rules | `prompts/score.system.md`, `docs/industry-brief.md` |
| Submitting a pick | `docs/picks.md` |
| Delivery | `docs/delivery.md`, `dailydive/deliver.py` — Buttondown, automatic on the Friday run |
| Resend a week | Actions → **Resend an issue**, from the `.json` each issue keeps beside its page in `site/issues/`; see `docs/delivery.md` |
| Scoring eval | `dailydive/eval.py`, `tests/fixtures/labels.json`, `docs/eval/` |
| Archive index | `site/issues/index.json` |
| Search indexing | `docs/indexing.md`, `dailydive/seo.py` — robots.txt + sitemap.xml |
| Newsletter signups | `theloneaquarist+feeds@gmail.com`, filtered to the Gmail label `digest` |
| Skills | `.claude/skills/preview/SKILL.md`, `.claude/skills/add-source/SKILL.md` |
| What this teaches | `docs/learning.md` |

Skills hold **procedures**; tests hold **invariants**. The hard rules above are
enforced in the type system and in CI on purpose — restating them as prose in a
skill would put them in a third place that can drift from the first two, which
is exactly how `site/about.html` ended up naming the wrong publication.

`dailydive.sqlite3` is committed and load-bearing: `items` is a *seen* log,
`published` is what actually reached a page, `scores` is every verdict the
model reached including the ones it discarded, and `http_cache` holds ETags.
Losing it means re-publishing old stories and losing every past measurement.

## Editorial direction

The differentiator is **depth**. The hobby press is largely marketing; this
carries primary literature, oceanography and public-aquarium practice
alongside the trade news. Two or three strong papers an issue — enough to be
distinctive, not so many it becomes a literature alert.

`prompts/score.system.md` applies a **subject test**, not an actionability
test. Read it before changing scoring behaviour; the reasoning for every rule
is written into it, including two real items that slipped through and why.

Community leads the issue: the reader is a hobbyist, and what other hobbyists
are building is why they opened it.

**Issue length is not a problem to solve.** Runs have gone 6 → 13 → 36 items
and the editor's call on the 36 was that it is not too long. Do not propose a
cap, and do not raise `DEFAULT_THRESHOLD` to shorten an issue — the threshold
exists to keep weak items out, not to hit a target length, and moving it for
length would drop good items on a busy week and admit weak ones on a quiet
one. A digest that varies with how much actually happened is telling the truth
about the week.

## Open threads

- **The bridge rule is untested at scale.** Marine-turtle poaching and
  farmed-salmon economics both got through by reasoning *to* reef relevance.
  The prompt fix has only faced a six-item run.
- **JZAR and ENSO** have no working feed. Both are in `probe.DISCOVER_TARGETS`
  for HTML autodiscovery. El Niño was asked for by name and nothing covers it.
- **RSS is built, not yet promoted.** `dailydive/feed.py` writes `site/feed.xml` from
  `site/issues/index.json` inside the publish gate. Pages built before it existed
  carry no `<link rel="alternate">` until the next run. Next: list the feed in
  directories and mention it on the subscribe page.
- **Indexing is set up, not yet earned.** The Search Console property is
  verified and the sitemap is submitted (`docs/indexing.md`). What is still
  open is whether the pages get *kept*: an aggregator whose unique text is a
  gist per item is exactly the shape Google files under "Crawled – currently
  not indexed", and the answer to that is editorial, not another file in
  `site/`. The container cannot reach the live host, so the Pages report is the
  only place the truth shows up.
- **The tempo bands are calibrated on two issues.** `render.QUIET_BELOW` (12)
  and `HEAVY_AT` (30) decide whether the intro remarks on the size of the week.
  They are judgement calls on 13 and 36 items. Revisit at roughly eight weekly
  issues, when a rolling median against `site/issues/index.json` becomes the
  better instrument — it is the wrong one today because the archive still holds
  three daily-era issues, and comparing a week against a day says nothing.
- **Seen vs published for the crawler** — still open, and narrower now. A
  failed or partial run no longer burns the week (`cli._remember`), but a
  *published* run still records everything it fetched, so an item the scorer
  dropped is seen forever and cannot be reconsidered under a better prompt.
  Fixing that means recording only what was scored above threshold, or keeping
  a reconsider window, and neither has been thought through.
- **Delivery (v3)** — RSS, then email. See `docs/delivery.md`; the sequencing
  decision is already made.
