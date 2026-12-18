# Weekly Dive

A weekly news digest for the saltwater and reef aquarium hobby, published as
**Weekly Dive** under **The Lone Aquarist** at
[theloneaquarist.com](https://www.theloneaquarist.com).

It reads the feeds that matter — trade publications, YouTube channels, marine
science accounts, journal queries and a few newsletters — dedupes what overlaps,
scores it, sorts it into sections, and produces one scannable page every Friday.
Each story links to its source. The digest covers reefkeeping, livestock, trade
news, primary research, oceanography and public aquarium practice.

[Read the latest issue](https://www.theloneaquarist.com/) ·
[Browse back issues](https://www.theloneaquarist.com/archive.html) ·
[Subscribe by email](https://www.theloneaquarist.com/subscribe.html) ·
[Follow by RSS](https://www.theloneaquarist.com/feed.xml)

## December 2026 update

Readers can now scan three stories at the top of the issue, see what kind of
content each link opens and follow a Bluesky discovery straight to the article
or paper when the destination is clear. These changes apply to newly rendered
issues. Previously published pages and emails remain as delivered.

### Before We Dive In

[PR #22](https://github.com/MUXWilliams/Daily-Dive/pull/22) and
[PR #23](https://github.com/MUXWilliams/Daily-Dive/pull/23) replaced the four
headline bullets with a pale blue opening panel after Isaac’s Friday greeting.
Each entry pairs a format icon with a linked headline and a short teaser.
The [shared template](templates/_opening.html.j2) keeps the page and email in
sync. Each featured story still appears in full in its regular section or
the Resource slot.

- **Selection.** [The renderer](dailydive/render.py) chooses up to three
  stories from the finished issue. Editor’s picks take priority. At each
  selection, a new topic adds 0.03 and a new format adds 0.03 to a story’s
  relevance for this decision alone. Video wins a remaining tie, then issue
  order decides. This leaves section order and the publication threshold intact.
- **Writing.** The existing scoring call returns `intro_title` and `teaser`
  separately from the main headline and gist. The prompt asks for a 4–12 word
  title of at most 80 characters and a single sentence of at most 26 words.
  Both fields are required in the response. Empty strings are allowed for
  dropped stories or insufficient evidence. The renderer uses the story title
  and first gist sentence when dedicated copy is missing or rejected. A story
  with neither teaser nor gist gets a link alone.
- **Counts.** A 23-story issue shows three highlights and “Plus 20 more
  stories” with topics drawn from the remaining 20. The line disappears when
  all stories fit. An empty issue has no opening panel. The email subject
  still uses the first ranked story, which can differ from the first highlight.

### Content-type icons

[PR #21](https://github.com/MUXWilliams/Daily-Dive/pull/21) added six formats
to the opening and story credits. [Format detection](dailydive/formats.py)
uses the destination, source metadata and title at render time. A topic such
as Community can contain several formats.

| Format | How readers encounter it |
|---|---|
| ![Video](site/assets/formats/video.png) Video | YouTube and Vimeo videos, with runtime in the credit when available |
| ![Article](site/assets/formats/article.png) Article | Publisher stories and the fallback for unrecognized destinations |
| ![Podcast](site/assets/formats/podcast.png) Podcast | Podcast episodes, including recognized video podcasts such as Reef Beef |
| ![Research](site/assets/formats/research.png) Research | DOI links, PubMed, OpenAlex discoveries and recognized journal articles |
| ![Discussion](site/assets/formats/discussion.png) Discussion | Direct Bluesky, Reddit and recognized forum links |
| ![Guide](site/assets/formats/guide.png) Guide | Recognized guides, tutorials, resource paths and how-to articles |

The web uses [inline SVG drawings](templates/_format.html.j2). Email uses
[transparent PNGs](site/assets/formats/) at absolute URLs, displayed at 21 px
in the opening and 16 px in credits. Credit labels remain readable with images
blocked. When changing icons, update both versions and deploy the PNGs before
the first send. A video featured under Resource keeps its video or podcast icon.

### From a Bluesky post to the original source

[PR #20](https://github.com/MUXWilliams/Daily-Dive/pull/20) added
[link resolution](dailydive/bluesky.py) before scoring and headline repair
across feeds.

1. Bluesky RSS identifies posts. On live runs the resolver looks up public post
   records in batches of up to 25 and compares inline links with the link card.
2. It removes known tracking parameters and expands HTTPS links on `ow.ly`,
   `bit.ly`, `t.co` and `tinyurl.com` with up to three HEAD requests. It keeps
   the post if discovery fails, there are no links or more than three distinct
   candidates, a target fails validation, or the links disagree after cleanup.
3. For one clear destination, the story links there and credits the domain.
   A matching Crossref record can supply the DOI link, paper title, journal
   and abstract. Otherwise the scorer uses the link preview or just the post.
   No publisher page is scraped. A direct link does not guarantee free access
   or a working destination.
4. The saved issue keeps the post URL in `extra.discovered_via`, the original
   credit in `extra.discovery_source` and the evidence type in `extra.evidence`.
   “Shared” dates the post, which may point to older reporting.
5. Direct feed coverage takes precedence over the same URL found on Bluesky.
   The pipeline checks earlier destinations and stages both post and article
   identities for the publishing run. A later repost or temporary API outage
   is less likely to produce a duplicate.

In a replay of the December 11 issue, nine of ten Bluesky links resolved to
external sources. One had Crossref metadata, six had link previews and two
relied on the post text. The remaining story stayed on Bluesky.

*(The repo is named `Daily-Dive` and the crawler identifies as `DailyDiveBot`.
Both predate the rename to weekly and are deliberately left alone — publishers
may have allowlisted the user-agent string.)*

## What it does now

- **29 live sources**: 10 Bluesky accounts, 8 YouTube channels via the Data API,
  4 IMAP newsletters, 3 WordPress feeds, 2 OpenAlex journal queries, 2 others.
- **Scores eligible feed items** in batches with Claude Haiku 4.5. The same
  request handles categorization, relevance, promotion checks, headline
  repairs, a gist of up to 40 words and the opening copy.
- **Publishes** a front page, dated issues, archive, about and subscribe
  pages, RSS feed, robots file and sitemap on GitHub Pages.
- **Takes signups on its own domain** — a Buttondown form embedded in the issue
  footer and on `/subscribe`, rather than an iframe or an off-site bounce.
- **Starts the Friday build at 7 a.m. Pacific.** A Cloudflare Worker triggers
  GitHub Actions. After scoring and rendering, Buttondown handles email.
  Two GitHub schedules provide backup. See [Delivery](#delivery) for recovery.
- **Opens with Isaac’s greeting** and the featured stories on the page and in
  email. A short aside marks unusually light or heavy weeks.
- **Accepts editor's picks** — stories the crawler cannot reach, filed through
  an issue form that labels them, with a workflow that labels any filed another
  way.
- **Measures its own scoring** against a hand-labelled set of 128 real items.

## Quick start

```bash
uv sync --extra dev --extra ai

uv run --no-sync daily-dive sources                  # what's configured
uv run --no-sync daily-dive preview                  # render the frozen fixture, no network
uv run --no-sync daily-dive run --offline --max-age-days 0 --out site/preview/feeds
uv run --no-sync ruff check . && uv run --no-sync pytest -q    # what CI runs, offline and free
```

Use `preview` to inspect the layout. The offline feed test disables the age
filter so the older XML fixtures still appear. Both use sample content.

A full publishing run writes to `site/` — `index.html`, a dated permalink under `site/issues/`,
plus `archive.html`, `about.html`, `subscribe.html`, `feed.xml`, `robots.txt` and
`sitemap.xml`. Each issue also saves a copy of itself beside its permalink,
such as `site/issues/2026-10-09.json`, which is what a resend sends.

With the virtual environment active, use these commands to check individual steps.

```bash
mkdir -p site/preview
daily-dive run --source reefbuilders --limit 5 --out site/preview --db site/preview/check.sqlite3
daily-dive probe https://reefbuilders.com/feed/                           # test a candidate feed before adding it
daily-dive send --fixture --dry-run              # the exact email request, key redacted
daily-dive send --issue 2026-12-11 --dry-run   # preview a resend
daily-dive eval sheet --out sheet.html           # build the scoring labelling page
```

### Check a Friday issue without publishing

Run these commands from an authenticated checkout with GitHub CLI. They use
the [Build issue workflow](.github/workflows/daily.yml) on `main`.

```bash
# Read the Buttondown list and display a redacted fixture request. No live send.
gh workflow run daily.yml --ref main -f sendcheck=true -f send=false -f automatic=false

# Exercise live feeds, scoring, links and layout. This uses paid scoring tokens.
gh workflow run daily.yml --ref main -f limit=15 -f score=true -f send=false -f automatic=false

# Set BUILD_RUN_ID to the completed limited build’s ID from the list.
gh run list --workflow daily.yml --limit 5
read -r -p "Limited build run ID? " BUILD_RUN_ID
gh run download "$BUILD_RUN_ID" --name site --dir "preview-$BUILD_RUN_ID"
```

**Keep a positive limit or a source filter on any live preview.** Turning off
`send` alone still allows a full build to publish and consume the week’s items.
The limit applies before scoring, so 15 candidates may yield fewer stories.
Check the run summary for the skipped publication step. Open the downloaded
`site/index.html` and check the three links, teasers, icons and remaining count
against the dated issue JSON. Keep preview files out of the published site.

The [December verification run](https://github.com/MUXWilliams/Daily-Dive/actions/runs/50195441265)
passed 379 tests, scored 15 candidates and retained four stories. All three
featured stories had dedicated opening copy. The [mailing-list check](https://github.com/MUXWilliams/Daily-Dive/actions/runs/50195930940)
verified read access and a dry run. Neither check sent an email or published
an issue. Run `node --test trigger/worker.test.mjs` for the separate scheduler tests.

## The pipeline

```
ingest → normalize → remove seen items and duplicates → filter Shorts and old items
→ resolve Bluesky links → deduplicate destinations → score → add picks
→ collapse similar stories → select Resource and highlights → render page and issue JSON
→ update archive, feed and sitemap → render and send email if requested
→ commit generated files and database → deploy Pages
```

| Module | Job |
|---|---|
| `config.py` | `sources.toml` → `Source` |
| `ingest.py` | robots.txt, rate limiting, conditional GET |
| `normalize.py` | feed dialects in, one `Item` model out |
| `mailbox.py` | IMAP newsletters in — read-only, sender allowlist |
| `youtube.py` | Shorts detection by duration; there is no `isShort` field |
| [`bluesky.py`](dailydive/bluesky.py) | Resolve post links, retain discovery credits and enrich DOI records |
| [`formats.py`](dailydive/formats.py) | Classify link formats for the opening and credits |
| [`feed.py`](dailydive/feed.py) | Build issue-level RSS from the archive index |
| `score.py` | the Haiku pass, batched 20 at a time |
| `picks.py` | editor's picks from GitHub issues |
| `thumbs.py` | the Resource video's still, fetched and validated at build time |
| `render.py` | `Issue` → page, permalink, archive, about, email |
| `archive.py` | the back-issue index — a JSON sidecar, not a scan of the HTML |
| `seo.py` | `robots.txt` and `sitemap.xml`, generated from that index |
| `pricing.py` | token accounting, so cost questions have answers |
| `deliver.py` | one POST to the mailing list — the only provider-specific file |
| `eval.py` | scoring quality, measured against hand labels |
| `store.py` | SQLite: seen log, published log, scores, HTTP cache, sent log |

`dailydive.sqlite3` is committed on purpose and is load-bearing: `items` is a
*seen* log, `published` is what actually reached a page, `scores` records what
the model decided **including what it threw away**, `http_cache` holds ETags,
and `sent` records issues accepted by the email provider.

The seen log and the HTTP cache are written only when a run publishes. They
used to be written as feeds were fetched, so a run that failed partway still
marked the whole week as seen, and re-running it found nothing new.

## Adding sources

Edit [`sources.toml`](sources.toml). One `[[source]]` block per feed.

**The rule: RSS/API only.** If a source has no feed, it does not go in. No HTML
scraping, no headless browser, and never a forged User-Agent to get past a
block. Reef2Reef, Humble.Fish, Reddit and YouTube's per-channel RSS all refuse
this crawler; the answer has always been a sanctioned door — the YouTube Data
API, Bluesky RSS, IMAP newsletters, editor's picks — or leaving the source out.

**Probe before configuring.** `daily-dive probe https://reefbuilders.com/feed/` reports HTTP verdict,
entry count, newest-entry age and feed title. Six feeds once parsed cleanly and
had published nothing in years. A feed that parses is not a feed that publishes.

**Never type an outlet name from memory.** `name` is the credit line on the
page. Take it from the feed title or the API, or ask.

**Some journals are denied outright.** The OpenAlex sources credit each paper
to its own journal, so they can surface any journal at all. `DENIED_VENUES` in
`normalize.py` drops a listed journal's papers before they are scored. A name
is matched whole, ignoring case and spacing, never as a fragment, because a
fragment would catch unrelated journals with similar names. Each entry is an
editorial decision about a real publisher, so it is added by hand with a dated
reason, and a test fails if one is missing. The first entry is the journal
whose name got the 9 October email refused.

Full procedure in `.claude/skills/add-source/SKILL.md`.

## Attribution

The project depends on being a good citizen about this, so the rules live in the
type system rather than in convention or a prompt:

- `Item` cannot be constructed without `source_name`, `title`, a resolvable
  `url` and `published_at`. Entries missing any are dropped, never half-cited.
- `assert_attributable` re-checks at the publish boundary, so a bug upstream
  raises at build time instead of shipping an uncredited line.
- Gists are capped at 40 words and never replace reading the source.
- Every issue footer names every outlet that appears.
- **Picks never carry an author.** A pick credits the site — "Reef2Reef", never
  a username. Forum members did not ask to be published, and a test asserts an
  author can never be set on one.
- Clear headlines normally stay intact. The scorer may replace fragments,
  vague announcements, truncated titles or promotional language using the
  supplied evidence. The validator checks length, formatting and numbers
  against the input. A rejected suggestion leaves the existing title in place.
  The opening can use a shorter title. Neither changes the destination.
- The subject line normalizes all-caps titles and limits the lead to 70 characters.
- The fetcher honors `robots.txt`, identifies itself with a contact address,
  limits itself to one request per second per host, and sends conditional-GET
  headers so an ordinary run re-fetches almost nothing.

If you run something that appears here and want it removed, the address in
`dailydive/brand.py` reaches a human.

## The industry beat

[`docs/industry-brief.md`](docs/industry-brief.md) is the editorial authority for
industry coverage: the ownership map, verification standards, sourcing hierarchy,
and — most importantly — the language rules that keep a distribution deal from
being reported as an acquisition.

[`industry.toml`](industry.toml) is the machine-readable half, and
`dailydive/entities.py` resolves brands to their owners against it with **no model
calls**. That's deliberate: a deterministic lookup can't hallucinate an ownership
relationship, so "Radion" reliably resolves to EcoTech Marine → Aperture Pet &
Life → Bertram Capital, and never to anything that isn't written in the file.

Two judgement calls worth knowing about:

- **Ambiguous aliases are deliberately not matched.** `AI` is a real
  AquaIllumination alias, and `Apex`, `Prime`, `Gyre`, `Dart`, and `Speedy` are
  all real product names — matching them automatically would tag every artificial
  intelligence story as aquarium lighting news. They're recorded in
  `ambiguous_aliases` for a human reader and skipped by the matcher.
- **Distributors never appear as parents.** CoralVue distributes Abyzz; Aperture
  once distributed Maxspect. Neither is ownership, and there's a test asserting
  the map never says otherwise.

### Watching the pages that have no feed

Probing settled a question: **the top of the ownership chain publishes no feed.**
`bertramcapital.com` and `apetlife.com` 404 on every conventional feed path and
advertise nothing on their `/news` pages. Same for Iwaki (including its IR page),
TUNZE, SICCE, Abyzz, Royal Exclusiv, and Pan World. These are hand-maintained
HTML pages.

That matters because a Bertram exit or add-on acquisition would move BRS,
EcoTech, Neptune, and AquaIllumination simultaneously — the highest-leverage
single event in the map, and there's no feed for it.

The options, none of them free:

1. **Rely on trade press.** An Aperture-scale transaction gets covered. Costs a
   day or two of latency on an event that happens maybe twice a year.
2. **Change-detection on those two specific pages.** Fetch daily, hash the
   content, flag a change. This is scraping, and it breaks the RSS-only rule —
   but narrowly: two known URLs, once a day, robots respected, linking to their
   page rather than reproducing it. If this is ever turned on, it belongs on the
   about page explicitly, not done quietly.
3. **Ask.** Same play as Reef2Reef.

Currently option 1. Ownership changes are rare enough that a day's latency costs
little, while quietly becoming a scraper would cost the posture that makes
everything else here defensible.

## Scoring, and how it is measured

`--score` evaluates eligible candidates in batches of 20. A missing category,
a promotion flag or relevance below the default 0.45 threshold excludes an
item. Editor’s picks join after scoring. See the [current prompt](prompts/score.system.md)
and [response validation](dailydive/score.py).

Notes worth knowing before editing `score.py` or `prompts/score.system.md`:

- **The system prompt is a frozen prefix, marked cacheable.** Interpolating
  anything per-request would invalidate the cache and quietly multiply cost.
  Check the run’s reported cache hit rate to see whether caching took effect.
- **The model never writes a URL.** Links are attached from source data on
  either side of the call, so a hallucinated link is unrepresentable rather than
  merely unlikely.
- **`category_hint` is withheld** from the model. It says where an item came
  from, not what it is; showing it invites a rubber stamp.
- **Invented uids are dropped**, so a hallucinated id cannot attach a score to
  the wrong story.
- **Unscored items don't publish.** An unscored item is one nothing has judged.
- **A scoring pass that never reached the model stops the run.** Because
  unscored items are dropped, a total scoring failure doesn't look like a
  failure downstream; it looks like a small issue. On 4 September that shipped
  and emailed an issue of one item: the editor's pick, which is added after
  scoring. The run now aborts before anything is published or sent.
- **Every argument passed to the SDK is checked against its real signature.**
  The scoring call can't be exercised offline, so a test reads the SDK's
  parameters instead. It exists because a `temperature` argument the method
  doesn't accept is what broke scoring on 4 September.

**Quality is measured, not asserted.** `daily-dive eval` scores 128 hand-labelled
real items and reports precision@20, rank agreement, and the two unambiguous
error classes — an item the editor called a lead that the model buried, and one
the editor would drop that the model ran. Reports land in
`docs/eval/<prompt-hash>.md`, one per prompt version, so "did that edit help" is
a diff rather than a recollection.

The file name is a hash of the prompt itself, so it changes exactly when the
prompt changes and never when it doesn't — nobody has to remember to bump a
version.

Four historical evaluations are checked into [docs/eval](docs/eval/).

| Prompt | Top 20 | ρ | Leads buried |
|---|---|---|---|
| `bbd4b48d3628` | 19/20 | +0.38 | 9 |
| `7a3c49dadcca` | **20/20** | +0.48 | 8 |
| `c2407f69c031` | 19/20 | +0.46 | 9 |
| `22a65be98aff` | 18/20 | **+0.50** | 8 |

The December update changed the scoring prompt. Its committed hash at PR #23
was `eb6130611552`. The historical table does not measure the new prompt.

**Most of the differences in that table are within noise.** The fourth run
showed scoring had never had its temperature pinned. Between two prompts that
differed by three lines, 87 of the 128 items changed score, six of them by 0.20
or more. So a difference of one or two items is not evidence, and the lessons
first drawn from the third run are plausible rather than demonstrated: that
quoting an item's wrong score anchors the model, and that inserting text above
a working rule can break it.

What does stand is the first comparison. Under `bbd4b48d3628`, 27 items scored
exactly 0.00, each with a gist saying the headline alone gave too little to
judge. Those gists changed when the prompt did. The mechanism was visible in
the text, not just the scores.

Pinning the temperature is still worth doing. The SDK's structured-output call
doesn't accept a `temperature` argument, so it would have to go through the
SDK's `extra_body`, proved first on a run that can't publish.

## Delivery

The website and email use the same saved issue. The CLI attempts delivery
before GitHub commits the generated files and deploys Pages. If a Pages
deployment fails, [PR #19](https://github.com/MUXWilliams/Daily-Dive/pull/19)
adds one retry after 60 seconds. If both attempts fail, check the send log
and the committed issue before taking action. **Redeploy the site** republishes
the committed files without rebuilding the issue or sending another email.

### Credentials

Keep values in the service that uses them. GitHub Actions reads
`ANTHROPIC_API_KEY` for scoring, `YOUTUBE_API_KEY` for videos,
`OPENALEX_API_KEY` for the journal queries' quota, `IMAP_USER` and
`IMAP_PASSWORD` for newsletters, and `BUTTONDOWN_API_KEY` for the mailing list.
The scheduling Worker has its own `GITHUB_TOKEN` for workflow dispatch.
Bluesky and Crossref use public endpoints and need no additional credentials.
OpenAlex works without its key but shares a small keyless budget, and a 429
there removes the papers from an issue.

A source that errors on a publishing run does not stop the issue. Its fetch is
retried once if the host answers 429 or 503 with a short wait, and if it still
fails, the run opens a GitHub issue listing the failed sources and why.

### Friday schedule and duplicate protection

The [Cloudflare Worker](trigger/worker.js) checks the time in Los Angeles.
Its two Friday triggers cover daylight saving time. Only the one at 7 a.m.
Pacific starts [Build issue](.github/workflows/daily.yml) on `main` with `automatic=true`. The time below
is the scheduled start of processing. Delivery follows the build.

| Trigger | UTC | Pacific standard time | Pacific daylight time |
|---|---|---|---|
| Cloudflare primary | 14:00 or 15:00 | 7:00 a.m. | 7:00 a.m. |
| GitHub backup | 15:17 | 7:17 a.m. | 8:17 a.m. |
| GitHub catch-up | 18:47 | 10:47 a.m. | 11:47 a.m. |

GitHub schedules can run late. Runs queue behind one another. An automatic
run skips the build if a dated page exists for today or yesterday in UTC.
The CLI also checks those dates in the `sent` table before a weekly send.
These checks cover a Pacific Friday that crosses midnight UTC. See the
[Worker setup and troubleshooting guide](trigger/README.md) for credentials
and the midweek self-check.

The rule has been wrong in both directions:

- **2026-11-20, same-date only.** The 18:47 UTC catch-up started at 00:19 UTC,
  Saturday by UTC, found no Saturday issue, and emailed a second, 2-item issue.
- **2026-11-27, a 6-day window.** That stray issue still fell inside the
  window, so the Worker's 7 a.m. run skipped. The week's issue went out at
  17:44, from a fallback whose window had moved past it.

[PR #17](https://github.com/MUXWilliams/Daily-Dive/pull/17) and
[PR #18](https://github.com/MUXWilliams/Daily-Dive/pull/18) added and narrowed
the duplicate-send checks. For a manual preview, leave `automatic` and `send`
off and follow [the preview procedure](#check-a-friday-issue-without-publishing).

### Recovering from a refused email

If the provider refuses delivery, the workflow still attempts to publish the
page. After deployment it reports the failure.

- Check the GitHub issue for the error and any identified phrase or story.
- **Actions → Resend an issue** sends that week from its saved copy, optionally
  leaving out the story with a given phrase. A first run only previews; sending
  takes a second run with **send** ticked.
- The resend command refuses an issue date already recorded in `sent`.
- The editor decides whether to omit a story. Nothing is dropped automatically.

That came out of 9 October, when Buttondown refused the email over a journal's
name. It was resent the next day without that story. See
[`docs/delivery.md`](docs/delivery.md).

Signup is the part that genuinely needs a server, which this project does not
have: a static site cannot accept a form POST, and the repo is public so
subscriber addresses can never live in it. Buttondown solves exactly that.

`site/subscribe.html` was a meta-refresh to their hosted page; it is a real page
now, carrying an embedded form that also sits in every issue footer. A reader
stays on this domain until the moment they submit. The **form embed rather than
the iframe** was deliberate — an iframe loads a third-party document on every
visit from every reader, subscriber or not, which would quietly undo the
decision to switch open and click tracking off. It also cannot be styled, and
theirs ships fixed at 220px with scrolling disabled. See
[`docs/delivery.md`](docs/delivery.md) for the rest of the reasoning.

## Workflows

| Workflow | Runs | Does |
|---|---|---|
| **Build issue** — `.github/workflows/daily.yml` | Fridays at 7 a.m. Pacific via the Worker, GitHub's schedule as fallback, and on demand | Fetches, scores, publishes and emails the week |
| **Redeploy the site** — `.github/workflows/deploy.yml` | on demand | Publishes committed `site/` as it stands, without building |
| **Score eval** — `.github/workflows/eval.yml` | on demand | Scores the 128 labelled items and commits a report |
| **Label a pick** — `.github/workflows/label-picks.yml` | when an issue is opened or edited | Labels a pick from an allowlisted author, however it was filed |
| **Resend an issue** — `.github/workflows/resend.yml` | on demand | Emails an already-published week; previews unless told to send |

Every workflow that runs project code checks it first with `ruff check .`,
limited to rules that catch bugs, then `pytest`. Both deploy paths refuse to
publish any page carrying a test-fixture marker. That guard exists because a
page built from fixtures, with five invented headlines credited to real
outlets, once reached the live site.

## Being findable

`seo.py` writes `robots.txt` and `sitemap.xml` on every publishing run,
generated from `site/issues/index.json` rather than by scanning the output —
the same index used by the archive page and the [RSS feed](https://www.theloneaquarist.com/feed.xml).

[PR #12](https://github.com/MUXWilliams/Daily-Dive/pull/12),
[PR #13](https://github.com/MUXWilliams/Daily-Dive/pull/13) and
[PR #14](https://github.com/MUXWilliams/Daily-Dive/pull/14) added RSS and
linked it from signup areas and email. The feed lists up to 20 recent issues.
Each entry links to a dated issue and includes its size and lead headline.

The sitemap is the part that matters. The dated permalinks are linked from
exactly one page, `archive.html`, so a crawler that never reaches it never
learns a back issue exists.

Three choices worth keeping:

- **`lastmod` only where a real date is known.** Issues and the front page have
  one; `about.html` and `subscribe.html` do not. Inventing a timestamp to make
  the file look complete tells a crawler something untrue.
- **No `changefreq`, no `priority`.** Google ignores both, and a field nobody
  reads drifts without anyone noticing.
- **Inside the publish gate.** A `--source` or `--limit` run has published
  nothing, and a sitemap is a claim about what is live.

The half that is not code — the Search Console property, verified by DNS rather
than by a token committed to a public repo — is in
[`docs/indexing.md`](docs/indexing.md), along with the honest note that indexed
is not the same as found. An aggregator whose unique text is a gist per item
ranks on inbound links and on the primary literature that makes it different,
not on markup.

## Roadmap

| | |
|---|---|
| **v0** ✅ | Pipeline with no AI. Fetch, dedupe, render, full attribution. |
| **v1** ✅ | Haiku pass scores and categorizes every item. |
| **v2** ✅ | Picks, archive, Resource section, scoring eval, email delivery, on-site signup, search indexing, email recovery and resend. |
| **v3** ✅ | Issue RSS, feed links in signup areas and email. |
| **December 2026** ✅ | Direct source links, headline repair, format icons, Before We Dive In, duplicate-send guards and Pages retry. OpenAlex API key, one retry on 429/503, a GitHub issue for sources that fail on a publishing run, and secrets blanked from logs. |
| **later** | A writing pass with a grounding check — the piece that would teach the most about where these models fail, and the one still unbuilt. |

## Cost

Scoring cost varies with the amount of source text and the response length.
Opening copy uses the existing scoring request. The December verification run with
15 candidates reported $0.0157 for one call. [Token accounting](dailydive/pricing.py) prints the estimate for
each run. Check the workflow summary for actual usage.

## Reading further

| | |
|---|---|
| Shared contributor instructions | [`AGENTS.md`](AGENTS.md) covers editorial rules, development, previews and release safeguards |
| Claude Code | [`CLAUDE.md`](CLAUDE.md) imports the shared instructions and points to project skills |
| What it teaches | [`docs/learning.md`](docs/learning.md) — what building this demonstrated about AI systems, including what went wrong |
| Submitting a pick | [`docs/picks.md`](docs/picks.md) — the form, the GitHub issue, and how it reaches the page |
| Delivery reasoning | [`docs/delivery.md`](docs/delivery.md) |
| Getting indexed | [`docs/indexing.md`](docs/indexing.md) — robots, sitemap, Search Console |
| Editorial rules | [`prompts/score.system.md`](prompts/score.system.md) |
| Procedures | `.claude/skills/` — the staging preview loop, and adding a source |

## Note on sandboxed environments

Cloud sessions can reach package registries but not arbitrary sites, so live
feed fetching returns 403 at the proxy — as do `i.ytimg.com` and
`docs.buttondown.com`. Use `--offline` and `preview` there, and run anything
live through the `workflow_dispatch` path in Actions.
