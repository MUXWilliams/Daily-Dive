"""Command line entry point.

    daily-dive run                      fetch everything, write site/
    daily-dive run --source reefbuilders --limit 5
    daily-dive run --offline            build from tests/fixtures, no network
    daily-dive sources                  list configured feeds
"""

from __future__ import annotations

import argparse
import imaplib
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from . import archive, bluesky, brand, config, ingest, mailbox, normalize, picks, render, thumbs, youtube
from . import score as score_mod
from . import store
from .models import Issue, Item, Source, SourceType
from .pricing import RunSpend

log = logging.getLogger("dailydive")

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures"

# Written into the working directory, gitignored, describing this run only.
# The workflow reads them because it cannot otherwise distinguish a page this
# run built from one already committed, nor a failed send from a failed issue.
BUILT_MARKER = Path(".run-built")
SEND_FAILED_MARKER = Path(".send-failed")
# A source that errored on a run that published. The issue still went out, so
# this does not fail the run; the workflow opens a GitHub issue from it.
SOURCES_FAILED_MARKER = Path(".sources-failed")

# One issue per Friday. A Pacific Friday spans two UTC dates, so the automatic
# run's guard (in daily.yml) and its last-line send check both look back this
# many days: today and yesterday. Not 0, or a fallback after midnight UTC sends
# a second issue (2026-11-20). Not 6, or a stray Saturday issue blocks the next
# Friday until evening (2026-11-27). A test holds the two equal.
SAME_FRIDAY_DAYS = 1


Failures = list[tuple[str, str]]


def _failure_reason(exc: Exception) -> str:
    """One line on why a source failed, safe to put in a public issue.

    A status error is reduced to its status: its message quotes a URL, and
    ingest already strips the key from it, but a GitHub issue is public and
    the status is all the editor needs to act on.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code} {exc.response.reason_phrase}".strip()
    text = " ".join(str(exc).split())[:200]
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _collect_mail(
    source: Source, days: int, client: httpx.Client, failures: Failures | None = None
) -> list[Item]:
    """Newsletters for one IMAP source, or nothing if we have no credentials."""
    failures = [] if failures is None else failures
    user = os.environ.get(ingest.IMAP_USER_ENV, "").strip() or brand.CONTACT_EMAIL
    password = os.environ.get(ingest.IMAP_PASSWORD_ENV, "").strip()
    if not password:
        log.warning("skipping %s: no %s in the environment", source.id, ingest.IMAP_PASSWORD_ENV)
        failures.append((source.id, f"no {ingest.IMAP_PASSWORD_ENV} in the environment"))
        return []
    try:
        return mailbox.fetch(source, user=user, password=password, days=days, client=client)
    except (imaplib.IMAP4.error, OSError) as exc:
        # A mailbox that won't open should cost the newsletter section, not
        # the issue — same posture as a feed that 500s.
        log.error("failed %s: %s", source.id, exc)
        failures.append((source.id, _failure_reason(exc)))
        return []


PendingCache = list[tuple[str, str | None, str | None]]


def _remember(db: Path, fetched: list[Item], pending_cache: PendingCache) -> None:
    """Write down what this run consumed. Called only once it published.

    Two tables, one rule: **the seen log and the HTTP cache record what a
    successful run consumed, never what an attempt fetched.**

    Both used to be written during ingest, and that made a failed run destroy
    the week it failed on. On 2026-09-04 a scoring bug produced a one-item
    issue; by then 113 items were in the seen log and 35 fresh ETags were in
    the cache, so re-running found nothing new and every feed answered 304.
    Recovering it meant restoring the database from git.

    It also disarmed the catch-up cron before it ever ran. Retrying four hours
    later is worthless if the first attempt already told the crawler it had
    seen everything.

    A partial run (`--source`, `--limit`) does not reach here either, which
    fixes a quieter version of the same bug: `add-source/SKILL.md` tells the
    editor to prove a new feed with `run --limit 5`, and that used to mark the
    whole week seen — the limit is applied after collection, so all of it was
    recorded and only five were ever considered.
    """
    with store.connect(db) as conn:
        store.record_items(conn, fetched)
        for url, etag, last_modified in pending_cache:
            store.save_cache_headers(conn, url, etag, last_modified)
    log.info(
        "recorded %d fetched item(s) and %d cache header(s)", len(fetched), len(pending_cache)
    )


def _collect_live(
    sources: list[Source], db: Path, days: int, failures: Failures | None = None
) -> tuple[list[Item], list[Item], PendingCache]:
    """Fetch everything, and say which of it is new.

    Returns (everything fetched, items not seen in a previous run, cache
    headers awaiting a commit). The first is what the volume table measures —
    "is this outlet publishing?" is a question about the feed, not about our
    archive. The second is what an issue may contain: a story that ran last
    week is not news this week, even while it sits inside the recency window.

    **Writes nothing.** It reads the seen log to work out what is new and hands
    the writes back, because whether a run deserves to be remembered is not
    knowable from here. See `_remember`.

    Every source that errored is appended to `failures` as (id, reason), so a
    publishing run can say which sections came up short. See
    `_report_failed_sources`.
    """
    failures = [] if failures is None else failures
    items: list[Item] = []
    with store.connect(db) as conn, ingest.Fetcher() as fetcher:
        for source in sources:
            if source.type is SourceType.IMAP:
                found = _collect_mail(source, days, fetcher._client, failures)
                log.info("%s: %d items", source.id, len(found))
                items.extend(found)
                continue
            try:
                result = fetcher.fetch(source, conn)
            except ingest.RobotsDisallowed as exc:
                log.warning("skipping %s: %s", source.id, exc)
                failures.append((source.id, "robots.txt now disallows this URL"))
                continue
            except ingest.MissingCredential as exc:
                # Not fatal: a missing key should cost you the video section,
                # not the issue.
                log.warning("skipping %s: %s", source.id, exc)
                failures.append((source.id, str(exc)))
                continue
            except httpx.HTTPError as exc:
                log.error("failed %s: %s", source.id, exc)
                failures.append((source.id, _failure_reason(exc)))
                continue

            if result.body is None:  # 304, nothing changed
                continue

            found = normalize.normalize(source, result.body)
            log.info("%s: %d items", source.id, len(found))
            items.extend(found)

        items = normalize.dedupe(items)
        seen = store.known_uids(conn, [i.uid for i in items])
        fresh = [i for i in items if i.uid not in seen]
        pending = list(fetcher.pending_cache)
        log.info("%d items (%d new to the archive)", len(items), len(fresh))
    return items, fresh, pending


def _report_failed_sources(failures: Failures, date: datetime) -> str:
    """The body of the GitHub issue a publishing run opens about failed sources.

    Not a failed run: the issue went out, built from everything that answered.
    But a red X on a Friday afternoon is invisible and a green one more so. On
    2026-12-11 both OpenAlex queries answered 429, the run was green, and the
    issue shipped with no papers in it; nobody knew until the logs were read a
    week later. An issue reaches the editor's inbox the same morning.

    Written from source ids and reasons only — never feed content — because
    the body is pasted into a public issue.
    """
    rows = "\n".join(f"| `{sid}` | {reason.replace('|', '/')} |" for sid, reason in failures)
    return (
        f"The {date:%Y-%m-%d} issue published without these sources. "
        "Everything else that answered is in it.\n\n"
        "| Source | Why |\n|---|---|\n"
        f"{rows}\n\n"
        "Nothing a failed source would have carried was marked seen, so its "
        "stories are still eligible next week. A 429 means the API asked us to "
        "slow down: check the key secret for that service. A run-by-run view "
        "is in the Feed check summary on the Actions run.\n"
    )


def _resolve_discoveries(items: list[Item], fetched: list[Item], db: Path) -> list[Item]:
    """Prefer direct coverage. Stage both identities for the usual success-only commit."""
    items = bluesky.enrich(items)
    # Keep the RSS identity too. A later API outage must not resurrect
    # an already consumed post, or a repost resurrect its destination.
    articles = [i for i in items if "discovered_via" in i.extra]
    if articles:
        with store.connect(db) as conn:
            seen = store.known_uids(conn, [i.uid for i in articles])
            seen.update(store.published_uids(conn))
        direct = {i.uid for i in items if "discovered_via" not in i.extra}
        items = normalize.dedupe([
            i for i in items if "discovered_via" not in i.extra
            or (i.uid not in seen and i.uid not in direct)
        ])
        fetched.extend(articles)
        log.info("Resolved %d Bluesky posts to external sources", len(articles))
    return items


def _drop_shorts(items: list[Item]) -> list[Item]:
    """Filter Shorts out, if there are any videos and we have a key."""
    if not any(i.extra.get("video_id") for i in items):
        return items

    key = os.environ.get(ingest.API_KEY_ENV[SourceType.YOUTUBE_API], "").strip()
    if not key:
        log.warning("no YouTube key — cannot check durations, so Shorts may appear")
        return items

    with httpx.Client(timeout=ingest.TIMEOUT, headers={"User-Agent": ingest.USER_AGENT}) as client:
        return youtube.drop_shorts(items, client=client, api_key=key)


def _collect_offline(sources: list[Source]) -> list[Item]:
    """Build from committed fixtures. No network, no cost, fast loop."""
    items: list[Item] = []
    for source in sources:
        fixture = FIXTURE_DIR / f"{source.id}.xml"
        if not fixture.exists():
            log.warning("no fixture for %s at %s", source.id, fixture)
            continue
        found = normalize.normalize(source, fixture.read_bytes())
        log.info("%s: %d items (fixture)", source.id, len(found))
        items.extend(found)
    return normalize.dedupe(items)


# Set by the Actions runner. Absent locally, which is why a missing token is a
# skipped section and not an error — same posture as a missing YouTube key.
GITHUB_TOKEN_ENV = "GITHUB_TOKEN"
GITHUB_REPO_ENV = "GITHUB_REPOSITORY"


def _bucket() -> picks.Bucket | None:
    token = os.environ.get(GITHUB_TOKEN_ENV, "").strip()
    repo = os.environ.get(GITHUB_REPO_ENV, "").strip()
    if not token or not repo:
        log.info("no %s/%s — skipping the pick bucket", GITHUB_TOKEN_ENV, GITHUB_REPO_ENV)
        return None
    return picks.Bucket(repo, token)


def _collect_picks(db: Path) -> tuple[list[Item], list[tuple[int, str]]]:
    """Read the bucket, rejecting what cannot run and saying why.

    A bucket that cannot be reached costs the picks, not the issue — the same
    rule every other source follows.
    """
    bucket = _bucket()
    if bucket is None:
        return [], []
    try:
        with store.connect(db) as conn:
            already = store.published_uids(conn)
        items, rejected = picks.collect(bucket, published_uids=already)
    except httpx.HTTPError as exc:
        log.error("could not read the pick bucket: %s", exc)
        return [], []

    for number, reason in rejected:
        log.warning("pick #%d rejected: %s", number, reason)
        try:
            bucket.comment(number, f"{reason}\n\nLeaving this open so it can be fixed.")
        except httpx.HTTPError as exc:
            log.error("could not comment on pick #%d: %s", number, exc)

    log.info("%d pick(s) accepted, %d rejected", len(items), len(rejected))
    return items, rejected


def _answer_picks(issue: Issue) -> None:
    """Close the issues whose picks made the page, saying where they landed.

    Only the ones that survived to the end: a pick merged away by
    collapse_similar did not run, and telling the editor it did would be a lie
    they would find out about on Friday.
    """
    bucket = _bucket()
    if bucket is None:
        return
    permalink = f"{brand.SITE_URL}/issues/{issue.date:%Y-%m-%d}.html"
    for item in issue.items:
        number = item.extra.get("pick_issue")
        if not picks.is_pick(item) or not number:
            continue
        try:
            bucket.close(
                int(number),
                f"Published in the {render._datefmt(issue.date)} issue "
                f"under **{item.category_hint}**.\n\n{permalink}",
            )
        except (httpx.HTTPError, ValueError) as exc:
            log.error("could not close pick #%s: %s", number, exc)


def _is_publishing_run(args: argparse.Namespace) -> bool:
    """Whether this run's output is going to actually reach readers.

    Mirrors the publish gate in .github/workflows/daily.yml on purpose. The
    workflow decides whether to deploy; this decides whether to record the
    consequences of deploying. Both have to agree, or the archive says a story
    ran when no page carrying it was ever served.
    """
    return not args.offline and not args.source and not args.limit


def build_parser() -> argparse.ArgumentParser:
    """The CLI's argument surface, built separately from running it.

    Split out so a test can check what the parser accepts without executing a
    run — specifically, that every flag the GitHub workflow passes is one this
    parser knows about. That mismatch has broken CI before, and it fails in the
    worst possible place: after the install and test steps have already passed.
    """
    # Shared options live on a parent parser so they're accepted on either side
    # of the subcommand — `daily-dive -v run` and `daily-dive run -v` both work.
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS matters: the parent and the subparser share this action, so with
    # an ordinary `default=False` the subparser writes its default over a -v
    # given before the subcommand, and `daily-dive -v run` silently isn't
    # verbose. Suppressed, the flag is only ever set by actually passing it —
    # which is why main reads it with getattr.
    common.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(prog="daily-dive", description=__doc__, parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="build an issue", parents=[common])
    run.add_argument("--source", action="append", help="only these source ids (repeatable)")
    run.add_argument("--limit", type=int, help="cap items per run, newest first")
    run.add_argument("--offline", action="store_true", help="use tests/fixtures instead of the network")
    run.add_argument(
        "--max-age-days",
        type=int,
        default=normalize.DEFAULT_MAX_AGE_DAYS,
        help=f"drop items older than this (default {normalize.DEFAULT_MAX_AGE_DAYS}; 0 keeps everything)",
    )
    run.add_argument("--out", type=Path, default=Path("site"), help="output directory (default: site)")
    run.add_argument("--db", type=Path, default=store.DEFAULT_DB)
    run.add_argument("--sources-file", type=Path, default=config.DEFAULT_SOURCES)
    run.add_argument(
        "--score",
        action="store_true",
        help="run the Haiku scoring pass (needs ANTHROPIC_API_KEY; costs money)",
    )
    run.add_argument(
        "--no-picks",
        action="store_true",
        help="skip the editor's pick bucket (needs GITHUB_TOKEN otherwise)",
    )
    run.add_argument(
        "--keep-shorts",
        action="store_true",
        help="don't filter out YouTube Shorts (they are dropped by default)",
    )
    run.add_argument(
        "--print",
        dest="print_issue",
        action="store_true",
        help="also print the issue as plain text (readable in a CI log)",
    )
    run.add_argument(
        "--send",
        action="store_true",
        help="email the issue to the list after publishing (needs BUTTONDOWN_API_KEY)",
    )
    run.add_argument(
        "--weekly",
        action="store_true",
        help="this is the automatic Friday run: never send if an issue dated today or "
        "yesterday (UTC) already went out",
    )
    run.add_argument(
        "--threshold",
        type=float,
        default=None,
        help=f"minimum relevance to publish (default {score_mod.DEFAULT_THRESHOLD})",
    )

    checking = sub.add_parser(
        "mailcheck",
        help="verify the newsletter mailbox and list its senders (publishes nothing)",
        parents=[common],
    )
    checking.add_argument("--source", default="mail-aquaticmedia", help="which imap source to check")
    checking.add_argument("--days", type=int, default=30, help="how far back to look")
    checking.add_argument("--sources-file", type=Path, default=config.DEFAULT_SOURCES)

    previewing = sub.add_parser(
        "preview",
        help="render the template against a frozen issue (no network, no cost)",
        parents=[common],
    )
    previewing.add_argument(
        "--out", type=Path, default=Path("site/preview"), help="output directory"
    )
    previewing.add_argument(
        "--artifact",
        type=Path,
        default=None,
        help="also write an artifact-shaped file (no doctype/head/body wrapper)",
    )
    previewing.add_argument(
        "--linked-assets",
        action="store_true",
        help="reference assets/ instead of inlining them (smaller file, only opens in place)",
    )

    listing = sub.add_parser("sources", help="list configured feeds", parents=[common])
    listing.add_argument("--sources-file", type=Path, default=config.DEFAULT_SOURCES)

    probing = sub.add_parser(
        "probe",
        help="test candidate feed URLs (needs real network access)",
        parents=[common],
    )
    probing.add_argument("urls", nargs="*", help="URLs to test; omit to use the built-in candidate list")
    probing.add_argument("--markdown", action="store_true", help="emit a markdown table")
    probing.add_argument(
        "--discover",
        action="store_true",
        help="also ask known sites what feeds they advertise (HTML autodiscovery)",
    )

    sending = sub.add_parser(
        "send",
        help="email the issue to the list (needs BUTTONDOWN_API_KEY)",
        parents=[common],
    )
    sending.add_argument("--out", type=Path, default=Path("site"),
                         help="site directory the issue was built into")
    sending.add_argument("--db", type=Path, default=store.DEFAULT_DB)
    sending.add_argument("--check", action="store_true",
                         help="verify the API key by reading the list. Sends nothing.")
    sending.add_argument("--dry-run", action="store_true",
                         help="print the exact request without sending it. Needs no key.")
    sending.add_argument("--draft", action="store_true",
                         help="create it as a draft in the service rather than sending")
    sending.add_argument("--fixture", action="store_true",
                         help="render the frozen preview issue instead of a real one")
    sending.add_argument("--issue", metavar="YYYY-MM-DD",
                         help="send an already-published issue, from the copy saved beside its "
                              "page. Refuses a week that already went out.")
    sending.add_argument("--without", metavar="PHRASE", action="append", default=[],
                         help="leave out every item whose headline, outlet or gist contains "
                              "PHRASE (repeatable). For an email the provider refused.")

    evaluating = sub.add_parser(
        "eval",
        help="measure the scorer against hand-labelled items",
        parents=[common],
    )
    eval_sub = evaluating.add_subparsers(dest="eval_command", required=True)

    sheet = eval_sub.add_parser("sheet", help="build the labelling page", parents=[common])
    sheet.add_argument("--out", type=Path, required=True, help="where to write the HTML")
    sheet.add_argument("--db", type=Path, default=store.DEFAULT_DB)
    sheet.add_argument(
        "--max-age-days",
        type=int,
        default=normalize.DEFAULT_MAX_AGE_DAYS,
        help="how fresh an item had to be when first seen to count as scored",
    )
    sheet.add_argument("--limit", type=int, default=None, help="cap the number of items")

    rep = eval_sub.add_parser(
        "report", help="score the labelled items and compare", parents=[common]
    )
    rep.add_argument("--labels", type=Path, required=True, help="the exported label JSON")
    rep.add_argument("--db", type=Path, default=store.DEFAULT_DB)
    rep.add_argument(
        "--max-age-days", type=int, default=normalize.DEFAULT_MAX_AGE_DAYS
    )
    rep.add_argument(
        "--threshold", type=float, default=score_mod.DEFAULT_THRESHOLD,
        help=f"the shipping threshold to judge against (default {score_mod.DEFAULT_THRESHOLD})",
    )
    rep.add_argument(
        "--rescore",
        action="store_true",
        help="call the API for items with no stored score under the current prompt",
    )
    rep.add_argument(
        "--out",
        type=Path,
        default=None,
        help="also write the report here; %%s in the path becomes the prompt hash",
    )

    return parser


def _refusal_report(exc: Exception, date: datetime) -> str:
    """Why this week's email did not go out, and exactly how to send it.

    Becomes the body of a GitHub issue opened by the workflow, so it is written
    for the editor rather than as a log line. Deliberately not a "### " heading
    anywhere: label-picks.yml keys on "### Headline", and although it would
    ignore an issue from the bot anyway, a failure report should not look like
    a pick to anything.
    """
    from . import deliver

    stamp = f"{date:%Y-%m-%d}"
    lines = [
        f"**The {stamp} issue published, but its email was not sent.**",
        "",
        f"The page is live: {brand.SITE_URL}/issues/{stamp}.html",
        "",
    ]

    if isinstance(exc, deliver.ContentRejected):
        lines += [
            "The mailing-list provider refused it because it contains a phrase on its blocklist:",
            "",
            f"> {exc.keyword}",
            "",
        ]
        if exc.culprits:
            lines += ["That phrase appears in:", ""]
            lines += [f"- {title}" for title in exc.culprits]
            lines += [
                "",
                "**To send this week without that story:** Actions → **Resend an issue** →",
                f"date `{stamp}`, leave out `{exc.keyword}`. Run it once as it is to preview",
                "what would go out, then again with **send** ticked.",
                "",
                "Nothing is dropped automatically. Whether that story should go out is an "
                "editorial call, not something the pipeline should make on a spam filter's say-so.",
            ]
        else:
            lines += [
                "It is not in any headline, outlet or gist, so it must be in the email "
                "template itself. That needs a code change rather than a resend.",
            ]
    else:
        lines += [
            "The send failed for a reason other than its contents:",
            "",
            f"> {exc}",
            "",
            "Check the `BUTTONDOWN_API_KEY` secret and the provider's status. Once it is fixed, "
            f"Actions → **Resend an issue** → date `{stamp}` sends the week as published.",
        ]
    return "\n".join(lines) + "\n"


def _cmd_send(args) -> int:
    """Email the issue. See dailydive/deliver.py for why this is thin."""
    from . import deliver, preview as preview_mod

    if args.check:
        # A read, not a send. The first interaction with a new service should
        # never be the irreversible one.
        try:
            print(deliver.check())
        except deliver.DeliveryError as exc:
            log.error("%s", exc)
            return 1
        return 0

    if args.fixture:
        issue = preview_mod.load_issue()
    elif args.issue:
        # Loaded from the copy written beside the page, never re-run: sending
        # must never cost a scoring pass, and must never be able to produce a
        # different issue from the one already published at its permalink.
        issue = _load_published(args.out, args.issue)
        if issue is None:
            return 2
    else:
        log.error(
            "name a published issue with --issue YYYY-MM-DD, or use --fixture to "
            "exercise the template. The weekly send itself is wired into `run --send`."
        )
        return 2

    if args.without:
        # A phrase that matches nothing is almost certainly a typo, and sending
        # anyway would put the same blocklisted text back in front of the
        # provider — or, worse, send something nobody meant to. Refuse instead.
        unmatched = [p for p in args.without if not any(deliver.mentions(i, p) for i in issue.items)]
        if unmatched:
            log.error(
                "--without %s matches nothing in the %s issue; refusing rather than "
                "sending it unchanged",
                ", ".join(repr(p) for p in unmatched),
                f"{issue.date:%Y-%m-%d}",
            )
            return 2
        left_out = [i for i in issue.items if any(deliver.mentions(i, p) for p in args.without)]
        for item in left_out:
            print(f"leaving out: {item.title} — {item.source_name}")
        issue = Issue(
            date=issue.date,
            items=[i for i in issue.items if not any(deliver.mentions(i, p) for p in args.without)],
        )
        print(f"{len(issue.items)} item(s) remain")

    # The interlock. An email cannot be recalled, and resending a week that
    # already went out reaches every subscriber twice. A preview or a draft
    # reaches nobody, so those are allowed and only warned.
    if args.issue:
        with store.connect(args.db) as conn:
            already = store.sent_at(conn, args.issue)
        if already and not (args.dry_run or args.draft):
            log.error(
                "the %s issue was already sent, at %s. Resending would reach every "
                "subscriber twice; refusing.",
                args.issue,
                already,
            )
            return 2
        if already:
            log.warning("the %s issue was already sent, at %s", args.issue, already)

    thumb_url = None
    resource = render.pick_resource(issue)
    if resource is not None and resource.extra.get("video_id"):
        rel = thumbs.existing(resource.extra["video_id"], args.out)
        if rel:
            thumb_url = f"{brand.SITE_URL}/{rel[0]}"

    html = render.render_email(issue, thumb_url=thumb_url)

    if args.dry_run:
        if args.issue:
            # The preview run of "Resend an issue" is how the editor decides
            # whether to send, so it shows the stories, not just the request.
            print(render.as_text(issue))
            print()
        print(deliver.preview(issue, html, draft=args.draft))
        return 0

    try:
        print(deliver.send(issue, html, draft=args.draft))
    except deliver.DeliveryError as exc:
        log.error("%s", exc)
        if isinstance(exc, deliver.ContentRejected):
            for title in exc.culprits:
                log.error("  %r appears in: %s", exc.keyword, title)
        return 1

    if args.issue and not args.draft:
        with store.connect(args.db) as conn:
            store.record_sent(conn, args.issue, len(issue.items))
    return 0


def _load_published(out_dir: Path, stamp: str) -> Issue | None:
    """The issue published for `stamp`, from the copy saved beside its page."""
    try:
        date = datetime.strptime(stamp, "%Y-%m-%d")
    except ValueError:
        log.error("%r is not a date — use YYYY-MM-DD", stamp)
        return None
    path = render.issue_json(out_dir, date)
    if not path.is_file():
        # Issues built before the copy existed have none. Saying so plainly
        # beats a FileNotFoundError, and beats guessing at the issue from its
        # HTML.
        log.error(
            "no saved copy of the %s issue at %s. Only issues built since resending "
            "was added carry one.",
            stamp,
            path,
        )
        return None
    return Issue.model_validate_json(path.read_text(encoding="utf-8"))


def _cmd_eval(args) -> int:
    from . import eval as eval_mod

    with store.connect(args.db) as conn:
        items = eval_mod.eligible(conn, max_age_days=args.max_age_days)

    if args.eval_command == "sheet":
        if args.limit:
            items = items[: args.limit]
        if not items:
            log.error("no eligible items — nothing to label")
            return 1
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(eval_mod.build_sheet(items), encoding="utf-8")
        print(f"wrote {args.out} ({len(items)} items to label)")
        return 0

    by_uid = {i.uid: i for i in items}
    labels = eval_mod.load_labels(args.labels, known=set(by_uid))

    prompt_hash = score_mod.prompt_hash()
    with store.connect(args.db) as conn:
        stored = store.scores_for(conn, prompt_hash=prompt_hash, model=score_mod.MODEL)

    missing = [by_uid[uid] for uid in labels if uid not in stored]
    if missing and args.rescore:
        try:
            import anthropic
        except ImportError:
            log.error("--rescore needs the anthropic package: pip install -e '.[ai]'")
            return 2
        log.info("scoring %d labelled item(s) not yet seen under prompt %s", len(missing), prompt_hash)
        spend = RunSpend()
        fresh = score_mod.score_items(
            missing, client=anthropic.Anthropic(), spend=spend.stage("eval", score_mod.MODEL)
        )
        with store.connect(args.db) as conn:
            store.record_scores(conn, fresh, prompt_hash=prompt_hash, model=score_mod.MODEL)
        stored.update(fresh)
        print("cost:\n" + spend.report())
    elif missing:
        log.warning(
            "%d labelled item(s) have no score under prompt %s — pass --rescore to fill them",
            len(missing),
            prompt_hash,
        )

    result = eval_mod.report(labels, stored, by_uid, threshold=args.threshold)
    header = (
        f"# Scoring eval — prompt `{prompt_hash}`\n\n"
        f"Model `{score_mod.MODEL}` · {len(labels)} hand-labelled items"
        f" · generated {datetime.now(UTC):%Y-%m-%d}\n"
    )
    body = eval_mod.format_report(result)
    print(header)
    print(body)

    if args.out:
        # One report per prompt version, so "did that edit help" is a diff
        # between two committed files rather than a matter of recollection.
        path = Path(str(args.out).replace("%s", prompt_hash))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(header + "\n" + body + "\n", encoding="utf-8")
        print(f"\nwrote {path}")
    return 0


# Every secret this process can hold. Their values are blanked from every log
# line, whoever logs it. httpx logs each request URL at INFO, and the YouTube
# and OpenAlex keys ride in the URL. Actions masks secrets on the console, but
# the build tees the same stream into run.log and uploads it as an artifact,
# and a file the run wrote is not masked. The repository is public.
SECRET_ENV = (
    "ANTHROPIC_API_KEY",
    "YOUTUBE_API_KEY",
    "OPENALEX_API_KEY",
    "BUTTONDOWN_API_KEY",
    "IMAP_PASSWORD",
    "GITHUB_TOKEN",
)


class RedactSecrets(logging.Filter):
    """Replace any secret value from the environment with *** in a record."""

    def __init__(self, names: tuple[str, ...] = SECRET_ENV) -> None:
        super().__init__()
        # Read once, at startup, from the environment. Short values are
        # skipped: blanking a two-character string would shred every line.
        self._values = sorted(
            {v for n in names if len(v := os.environ.get(n, "").strip()) >= 8},
            key=len, reverse=True,
        )

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._values:
            return True
        message = record.getMessage()
        redacted = message
        for value in self._values:
            redacted = redacted.replace(value, "***")
        if redacted != message:
            record.msg, record.args = redacted, None
        return True


def _install_redaction() -> None:
    redact = RedactSecrets()
    for handler in logging.getLogger().handlers:
        handler.addFilter(redact)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if getattr(args, "verbose", False) else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    _install_redaction()

    if args.command == "send":
        return _cmd_send(args)

    if args.command == "eval":
        return _cmd_eval(args)

    if args.command == "probe":
        from . import probe as probe_mod

        results = probe_mod.probe(args.urls or None, discover=args.discover)
        if args.markdown:
            print(probe_mod.format_markdown(results))
        else:
            for r in results:
                print(f"{r.icon} {r.verdict:14} {r.entries or '':>4}  {r.url}\n     {r.detail}")
        return 0 if any(r.verdict == "ok" for r in results) else 1

    if args.command == "mailcheck":
        wanted = [
            s for s in config.load_sources(args.sources_file, include_disabled=True)
            if s.id == args.source
        ]
        if not wanted:
            log.error("no source with id %r", args.source)
            return 2
        password = os.environ.get(ingest.IMAP_PASSWORD_ENV, "").strip()
        if not password:
            log.error("%s is not set", ingest.IMAP_PASSWORD_ENV)
            return 2
        user = os.environ.get(ingest.IMAP_USER_ENV, "").strip() or brand.CONTACT_EMAIL
        try:
            print(mailbox.describe(wanted[0], user=user, password=password, days=args.days))
        except (imaplib.IMAP4.error, OSError) as exc:
            log.error("mailbox check failed: %s", exc)
            return 1
        return 0

    if args.command == "preview":
        from . import preview as preview_mod

        path = preview_mod.write_preview(args.out, standalone=not args.linked_assets)
        print(f"wrote {path}")
        if args.artifact:
            args.artifact.parent.mkdir(parents=True, exist_ok=True)
            args.artifact.write_text(preview_mod.artifact_html(args.out), encoding="utf-8")
            print(f"wrote {args.artifact}")
        return 0

    if args.command == "sources":
        for source in config.load_sources(args.sources_file, include_disabled=True):
            mark = " " if source.enabled else "×"
            print(f"{mark} {source.id:22} {source.type.value:10} {source.display_name}")
        return 0

    sources = config.load_sources(args.sources_file)
    if args.source:
        wanted = set(args.source)
        sources = [s for s in sources if s.id in wanted]
        missing = wanted - {s.id for s in sources}
        if missing:
            log.error("unknown or disabled source ids: %s", ", ".join(sorted(missing)))
            return 2

    if not sources:
        log.error("no enabled sources — check %s", args.sources_file)
        return 2

    pending_cache: PendingCache = []
    failures: Failures = []
    if args.offline:
        fetched = _collect_offline(sources)
        items = fetched
    else:
        fetched, items, pending_cache = _collect_live(
            sources, args.db, args.max_age_days, failures
        )
        if len(items) < len(fetched):
            log.info("%d item(s) already ran in an earlier issue", len(fetched) - len(items))
    if fetched:
        # Volume measures the feeds, so it counts everything fetched — an
        # outlet that published twice this week published twice, whether or
        # not we already carried those stories.
        print("volume:\n" + normalize.volume_report(fetched))
    if not args.offline and not args.keep_shorts:
        items = _drop_shorts(items)
    # Before scoring, not after: an item too old to publish shouldn't be paid
    # for. Scoring is the one step that costs money.
    items = normalize.recent(items, days=args.max_age_days)
    if args.limit:
        items = items[: args.limit]

    if not args.offline:
        items = _resolve_discoveries(items, fetched, args.db)

    spend = RunSpend()
    if args.score:
        try:
            import anthropic
        except ImportError:
            log.error("--score needs the anthropic package: pip install -e '.[ai]'")
            return 2

        before = len(items)
        client = anthropic.Anthropic()  # resolves ANTHROPIC_API_KEY / ant profile
        stage = spend.stage("score", score_mod.MODEL)
        scores = score_mod.score_items(items, client=client, spend=stage)

        # A scoring pass that reached the model zero times is a failed run, not
        # a quiet week — and it does not look like one anywhere downstream.
        # Unscored items are dropped, so the issue silently shrinks to whatever
        # bypasses scoring: the editor's picks, which join afterwards. On
        # 2026-09-04 that shipped an issue of one item and emailed it, with
        # every step green and "0 calls, 5 errors, $0.0000" in the cost line as
        # the only evidence anything had gone wrong.
        #
        # Raised before the threshold, the picks, the render and the send. The
        # earlier this stops, the less there is to take back — and an email is
        # the one output that cannot be taken back at all.
        if stage.errors and not stage.calls:
            print("cost:\n" + spend.report())
            log.error(
                "scoring reached the model %d time(s) and failed %d — refusing to "
                "build an issue from unscored items. Every item would be dropped "
                "and the issue would be whatever bypasses scoring.",
                stage.calls,
                stage.errors,
            )
            return 1

        # Recorded before the threshold is applied, so the drops survive. An
        # item the editor would have run and the model discarded leaves no
        # trace anywhere else — no page, no log line, nothing to notice — so
        # this table is the only place that class of error can be found.
        # Unconditional, unlike `published`: a partial run's verdicts are just
        # as real as a full run's, and claim nothing about publication.
        with store.connect(args.db) as conn:
            written = store.record_scores(
                conn, scores, prompt_hash=score_mod.prompt_hash(), model=score_mod.MODEL
            )
        log.info("recorded %d score(s) for prompt %s", written, score_mod.prompt_hash())

        items = score_mod.apply_scores(
            items,
            scores,
            threshold=args.threshold if args.threshold is not None else score_mod.DEFAULT_THRESHOLD,
            community_sources=frozenset(s.id for s in sources if s.is_community),
        )
        log.info("scored %d items, kept %d", before, len(items))
        print("cost:\n" + spend.report())

    # Picks join here: after scoring, so the model can never drop a story the
    # editor deliberately chose, and before collapse_similar, so a pick and the
    # crawler's coverage of the same story merge instead of both running.
    #
    # First in the list is load-bearing twice over. collapse_similar keeps the
    # first of each group, so the pick survives and the crawled version becomes
    # its "+N similar" credit; and the renderer preserves list order inside a
    # section, so a pick leads its section. Both are what "a pick outranks the
    # model" means in practice.
    bucket_items: list[Item] = []
    if not args.offline and not args.no_picks:
        bucket_items, rejected = _collect_picks(args.db)
        picked = {i.uid for i in bucket_items}
        items = bucket_items + [i for i in items if i.uid not in picked]
        if args.score or bucket_items:
            deduped = normalize.collapse_similar(items)
            if len(deduped) < len(items):
                log.info("collapsed %d near-duplicate item(s) after picks", len(items) - len(deduped))
            items = deduped

    # Stale markers from a previous run in the same checkout would let the
    # workflow publish a page this run never built.
    for marker in (BUILT_MARKER, SEND_FAILED_MARKER, SOURCES_FAILED_MARKER):
        marker.unlink(missing_ok=True)

    issue = Issue(date=datetime.now(UTC), items=items)

    # The Resource video's thumbnail, fetched before the render so write_issue
    # finds it on disk. Only on a publishing run: a --source or --limit build is
    # a probe, and a probe should not be writing assets into the site or
    # committing binaries nobody asked for. Failure is logged inside and costs
    # the picture, never the issue.
    resource = render.pick_resource(issue)
    if resource is not None and _is_publishing_run(args):
        thumbs.fetch(resource.extra["video_id"], args.out)

    path = render.write_issue(issue, args.out)
    # Unconditional, unlike the archive below: the about page says nothing about
    # this issue, so a partial run rewriting it claims nothing it shouldn't. It
    # is also the page most likely to be stale, having been static until now.
    render.write_about(args.out)
    render.write_subscribe(args.out)

    # Proof that THIS run produced a page. site/ is committed, so a workflow
    # step that merely checks for site/index.html cannot tell a fresh build
    # from last week's file sitting on disk.
    BUILT_MARKER.write_text(f"{issue.date:%Y-%m-%d} {len(issue.items)} items\n", encoding="utf-8")

    # Everything below claims the issue reached readers, and only a full run
    # does. The workflow refuses to deploy a --source or --limit build because
    # it is knowingly partial; without the same test here, a five-item test run
    # would mark those items published and close the pick issues that fed it —
    # with a link to a page nobody deployed.
    if _is_publishing_run(args):
        # The seen log and the HTTP cache are written here, not at ingest, so
        # that a run which fetched the week and then failed leaves the week
        # available to the next attempt. See _remember.
        if not args.offline:
            _remember(args.db, fetched, pending_cache)
        if failures:
            # Only here, inside the publish gate: a --source or --limit test
            # that hits a 429 is not news, and should not open an issue.
            log.warning("%d source(s) failed this run: %s", len(failures),
                        ", ".join(sid for sid, _ in failures))
            SOURCES_FAILED_MARKER.write_text(
                _report_failed_sources(failures, issue.date), encoding="utf-8"
            )
        with store.connect(args.db) as conn:
            fresh = store.record_published(conn, issue.items, issue.date)
        log.info("recorded %d newly published item(s)", fresh)
        entries = archive.record(args.out, issue)
        archive.write_page(args.out)
        log.info("archive now lists %d issue(s)", len(entries))

        # After the archive index, never before: the sitemap is generated from
        # it, and generating it first would publish a sitemap that omits the
        # issue this run just built. Inside the publish gate for the same
        # reason the archive is — a partial run has not published anything, and
        # a sitemap is a claim about what is live.
        from . import feed, seo

        seo.write_all(args.out)
        feed.write_feed(args.out)
        if bucket_items:
            _answer_picks(issue)

        # Sending lives inside the publish gate for the same reason recording
        # published items does: a --source or --limit run is knowingly partial,
        # and an email is the one output that cannot be taken back. A page can
        # be redeployed; an inbox cannot.
        with store.connect(args.db) as conn:
            already_sent = store.sent_at(conn, f"{issue.date:%Y-%m-%d}")
            if args.weekly and not already_sent:
                # The same Friday, not the same date. On 2026-11-20 a fallback
                # run started after midnight UTC, dated its issue the 21st, and
                # so passed a same-date check and emailed a second issue.
                since = issue.date - timedelta(days=SAME_FRIDAY_DAYS)
                recent = store.last_sent_since(conn, f"{since:%Y-%m-%d}")
                if recent:
                    already_sent = f"{recent[1]} (the {recent[0]} issue — one per Friday)"
        if args.send and already_sent:
            # Two independent schedulers now start the Friday run — the
            # Cloudflare Worker and GitHub's own cron as a fallback — and the
            # guard job is meant to stop the second one from building at all.
            # This is the last line behind it. An email cannot be recalled, so
            # a run that gets this far on a day whose issue already reached the
            # list publishes its page and does not send.
            log.warning(
                "not sending: the %s issue already went out at %s",
                f"{issue.date:%Y-%m-%d}",
                already_sent,
            )
        elif args.send:
            from . import deliver

            thumb_url = None
            if resource is not None and resource.extra.get("video_id"):
                rel = thumbs.existing(resource.extra["video_id"], args.out)
                if rel:
                    thumb_url = f"{brand.SITE_URL}/{rel[0]}"
            try:
                print(deliver.send(issue, render.render_email(issue, thumb_url=thumb_url)))
            except deliver.DeliveryError as exc:
                # Loud, and the run goes red — but NOT here. Returning non-zero
                # at this point failed the build step, which skipped the deploy,
                # so a refused email cost the whole issue its publication. The
                # page is the canonical artifact and the email is a copy of it;
                # losing the copy must never lose the original.
                #
                # The marker is picked up by a workflow step that runs after the
                # deploy, fails the run there, and opens a GitHub issue with the
                # marker as its body — so it is written for the editor to read,
                # not as a log line. A red run on a Friday afternoon is
                # invisible; 2026-10-09's was found a day later, by asking.
                log.error("%s", exc)
                SEND_FAILED_MARKER.write_text(
                    _refusal_report(exc, issue.date), encoding="utf-8"
                )
            else:
                # Only after the provider accepted it. This row is what stops
                # `send --issue` emailing a week that already went out.
                with store.connect(args.db) as conn:
                    store.record_sent(conn, f"{issue.date:%Y-%m-%d}", len(issue.items))
    elif args.send:
        log.warning("not sending: a partial run never emails anyone")
    elif bucket_items:
        log.info(
            "%d pick(s) included but left open: a partial run doesn't publish",
            len(bucket_items),
        )
    print(f"wrote {path} ({len(items)} items from {len(issue.outlets)} outlets)")
    if args.print_issue:
        print()
        print(render.as_text(issue))
    return 0


if __name__ == "__main__":
    sys.exit(main())
