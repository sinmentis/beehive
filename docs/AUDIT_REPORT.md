# Audit report

Audited: commit `f72b2ff` (1.4.1), 24 December 2026. Findings: 102 after merging duplicates (13 P1, 43 P2, 42 P3, 4 P4).
Current status: 96 fixed, 4 kept, 2 mostly fixed. What was changed is in [IMPLEMENTATION_REPORT.md](IMPLEMENTATION_REPORT.md).

## Executive summary

Beehive is in good condition for a one-person project: clear layers, thirteen decision records, 7,400 tests that
run in two and a half minutes, careful claims and leases, and a coherent interface in seven languages. No P0 was found:
no unauthenticated write, cross-site scripting, request forgery or leak of private reading, and the model really
has no tools while it reads fetched text.

The weaknesses share one pattern: **a failure that looks like a normal result.** An auction maintenance page meant "no auctions", a
changed store page meant "everything sold out", one unrankable item meant "nothing new", and a killed Civic run meant "nothing due".
The owner would have seen healthy pages and missing news.

Biggest risks at the baseline:
1. Silent data loss from outside changes (2-1, 2-2, 3-1, 5-1).
2. "Undo for seven days" that stops working within minutes (1-2, 1-3, 4-7).
3. Paid or long work thrown away at the last step (3-2, 3-3, 3-6, 6-2).
4. A release procedure that leaves the Civic image behind (6-1, 6-3).
5. A password change that signs nobody out (1-1).

## Repository understanding

- **Stack:** Python 3.12, FastAPI, Jinja, htmx, SQLite in WAL mode, GitHub Copilot SDK, Azure Communication Services for email,
  rootless Podman units.
- **Processes:** the web app; the jobs worker (fetching, rule operations, deep reads, email, reminders); the research worker; two timer-driven
  Civic commands that write envelopes to a file spool for PartyMap.
- **Main path:** source adapter, `RawItem`, `channels/collection.py` (insert or refresh, events), `collector/run_cycle.py` (ranking), channel pages and
  `digest/selection.py` (email). SQLite is the only source of truth; queues, leases and undo copies live there too.
- **External dependencies:** news feeds, store and auction sites, the Copilot runtime, the email provider, PartyMap's outcome files.
- **Size:** 217 modules, 77,000 lines (16,000 of them translations), 314 test files.

## Method

Nine separate audits read the code and reproduced findings with scratch scripts: web security, fetching and connectors, the AI
pipeline, SQLite and concurrency, scheduling and delivery, operations with Civic and performance, the rendered interface, architecture and tests, and
the business logic the others had not covered. The interface was inspected in a real browser: 57 pages at three widths.

Severity: P0 critical, P1 high, P2 medium, P3 low, P4 optional. Confirmed means reproduced or read off directly; strongly evidenced means traced in code only.
File paths are relative to `src/beehive/` unless they name another top-level directory. The first digit of an ID is the audit that found it.

## Findings

### Security

- **1-1 · P1 · Confirmed · Fixed**: Changing the admin password leaves every old session valid for up to 30 days.
  - Where: `scripts/set_admin_password.py, db/sessions.py`. Cause: Only the hash was replaced; nothing revoked sessions.
  - Remedy: Write the hash and delete all sessions in one transaction.
- **1-6 · P2 · Confirmed · Fixed**: Clients can spoof the rate-limit address behind an appending proxy.
  - Where: `web/client_ip.py`. Cause: Left-most X-Forwarded-For and CF-Connecting-IP trusted.
  - Remedy: Walk from the right; CF headers only by explicit setting. Result: deployments behind Cloudflare must set `TRUST_CLOUDFLARE_HEADERS=1`.
- **3-7 · P2 · Confirmed · Fixed**: Fetched text can close its own prompt block outside Research.
  - Where: `ai/, deep_read/summarize.py, civic/generation.py`. Cause: Delimiters not neutralized.
  - Remedy: Neutralize every fetched value.
- **1-15 · P3 · Confirmed · Fixed**: Parallel sign-ins pass the per-IP limit (42 tested instead of 5).
  - Where: `web/admin/auth.py`. Cause: Limit checked before the slow hash, failure stored after.
  - Remedy: Reserve the attempt before hashing.
- **2-9 · P3 · Confirmed · Fixed**: DNS rebinding is open for owner-typed store addresses.
  - Where: `connectors/http.py`. Cause: Checked address is not the connected address.
  - Remedy: Connect to the validated address.
- **6-9 · P3 · Confirmed · Fixed**: urllib3 and lxml-html-clean have known vulnerabilities (no reachable path found).
  - Where: `uv.lock`. Cause: Old locks.
  - Remedy: Upgrade both. Result: pip-audit reports no known vulnerability in the new lock.

### Data

- **1-2 · P1 · Confirmed · Fixed**: "Clear data" cannot be undone once the next fetch runs, which is due at once (also 4-1).
  - Where: `db/admin_actions.py`. Cause: Undo re-inserts rows that collide with re-collected copies.
  - Remedy: Replace re-collected copies inside the undo transaction; keep newer votes.
- **6-2 · P1 · Confirmed · Fixed**: A Civic run over 20 minutes publishes nothing and discards unfinished candidates for good.
  - Where: `civic/worker.py, db/civic_batches.py`. Cause: 20-minute limit against a one-hour design; terminal release rejects.
  - Remedy: Defer them; 50-minute limit with time to seal.
- **1-3 · P2 · Confirmed · Fixed**: Undoing "Clear data" reverts later source edits.
  - Where: `db/admin_actions.py`. Cause: Undo rewrites every source column, not only fetch state.
  - Remedy: Restore fetch-state columns only.
- **4-6 · P2 · Confirmed · Fixed**: Saving a channel's Delivery page unchanged deletes the group's minimum discount.
  - Where: `db/email_groups.py`. Cause: Membership deleted and re-inserted, trigger fires.
  - Remedy: No-op when already a member.
- **4-7 · P2 · Confirmed · Fixed**: Undo fails for two ordinary delete orders.
  - Where: `db/admin_actions.py`. Cause: Plain inserts into memberships.
  - Remedy: Restore what still fits, report the rest.
- **5-3 · P2 · Confirmed · Fixed**: A price change recorded during a send is marked delivered but never mailed.
  - Where: `digest/send.py`. Cause: Marked by row id only.
  - Remedy: Mark only the version that was mailed.
- **1-9 · P3 · Confirmed · Fixed**: Undo snapshot misses writes made just before the delete (also 4-10).
  - Where: `db/admin_actions.py`. Cause: Snapshot read outside the write transaction.
  - Remedy: BEGIN IMMEDIATE around snapshot and delete.
- **4-9 · P3 · Confirmed · Fixed**: Score and event settlement are separate commits (also 5-12).
  - Where: `collector/run_cycle.py`. Cause: Two commits.
  - Remedy: One transaction.
- **4-13 · P3 · Confirmed · Fixed**: v9 to v10 drops a column before old code is locked out.
  - Where: `db/connection.py`. Cause: Compatible version written later.
  - Remedy: Write it first.
- **9-8 · P3 · Confirmed · Fixed**: Editing a research source relabels evidence already collected.
  - Where: `db/research_sources.py`. Cause: Updated in place.
  - Remedy: New source, old one kept inactive.

### Function

- **3-3 · P1 · Confirmed · Fixed**: A research run that reaches 20 minutes throws away everything.
  - Where: `research/orchestrator.py`. Cause: No time reserved for sealing and synthesis.
  - Remedy: Reserve the ending.
- **3-4 · P1 · Confirmed · Fixed**: Research chat sees only the 40 earliest evidence items.
  - Where: `research/conversation.py`. Cause: Slice by collection order.
  - Remedy: Prefer cited and full-text evidence.
- **1-7 · P2 · Confirmed · Fixed**: Renaming to a taken name returns a 500.
  - Where: `web/admin/channels.py, email_groups.py`. Cause: Unique constraint not handled; group save not atomic.
  - Remedy: Re-render the form with the error; one transaction.
- **1-8 · P2 · Confirmed · Fixed**: A failed "Test send" returns a 500 with no reason.
  - Where: `web/admin/email_groups.py`. Cause: Provider error not caught.
  - Remedy: Show a short provider error on the page.
- **5-5 · P2 · Confirmed · Fixed**: One stray brace in the subject stops a group's email for good.
  - Where: `digest/send.py`. Cause: str.format on owner text.
  - Remedy: Replace {date} only.
- **9-1 · P2 · Confirmed · Fixed**: Cancelling a research refresh blocks follow-up questions.
  - Where: `web/research_view.py, db/research_chat_requests.py`. Cause: Currency judged by revision id.
  - Remedy: Compare the evidence sets.
- **9-4 · P2 · Confirmed · Fixed**: "Mark all as read" on a search marks the channel's whole history.
  - Where: `web/public.py`. Cause: Search not sent.
  - Remedy: Mark only the matches.
- **1-12 · P3 · Confirmed · Fixed**: Oversized ids and a malformed Referer return 500.
  - Where: `web routes`. Cause: Unbounded integers reach SQLite; unguarded urlparse.
  - Remedy: Bounded id type; guarded parse.
- **1-13 · P3 · Confirmed · Fixed**: A huge email interval breaks the groups page and its own edit page.
  - Where: `web/admin/email_groups.py`. Cause: No upper bound.
  - Remedy: Cap at 8760 hours.
- **2-10 · P3 · Confirmed · Fixed**: Non-ASCII hostnames can never be fetched.
  - Where: `deep_read/fetch.py`. Cause: Unicode host in the Host header.
  - Remedy: IDNA form.
- **4-15 · P3 · Confirmed · Fixed**: Duplicating a channel un-pauses its sources and drops their names.
  - Where: `db/channels.py`. Cause: Fields not copied, several commits.
  - Remedy: Copy both, one transaction.
- **9-5 · P3 · Confirmed · Fixed**: A name with a trailing space can never be cleared or deleted.
  - Where: `web/admin/`. Cause: Only one side stripped.
  - Remedy: Strip on save and on compare.
- **9-6 · P3 · Confirmed · Fixed**: Search: untrimmed query, live wildcards, macrons and capitals not folded.
  - Where: `db/items.py`. Cause: Raw LIKE.
  - Remedy: Trim, escape, fold.
- **9-7 · P3 · Confirmed · Fixed**: Undoing "Mark all as read" un-reads stories opened or voted on since.
  - Where: `db/read_batches.py`. Cause: No check for later actions.
  - Remedy: Skip them.
- **9-9 · P3 · Confirmed · Fixed**: Editing a research source to a removed one's value is refused.
  - Where: `db/research_sources.py`. Cause: Inactive rows count as duplicates.
  - Remedy: Reactivate it.
- **5-16 · P4 · Confirmed · Kept**: Stores that list only in-stock items never produce "Back in stock".
  - Where: `channels/events.py`. Cause: Deliberate, tested rule.
  - Remedy: None: real noise risk. Result: a deliberate rule with its own test; a listing that flaps would send false restock mail.

### Reliability

- **2-1 · P1 · Confirmed · Fixed**: One maintenance page retires every lot, drops pending events and blocks reminders while the source looks healthy (also 5-2).
  - Where: `connectors/all_about_auctions.py`. Cause: Missing page data read as "no auctions".
  - Remedy: Raise unless the page explicitly says there are none.
- **2-2 · P1 · Confirmed · Fixed**: A retailer field or currency change empties the catalogue and reports success.
  - Where: `connectors/international_clearance.py`. Cause: Every product skipped one by one, empty list returned as complete.
  - Remedy: Raise when every product failed to parse.
- **2-3 · P1 · Confirmed · Fixed**: One stalled or reset article fails a whole research run; adding such an RSS source returns a 500.
  - Where: `deep_read/fetch.py`. Cause: Read-phase and URL errors escape the typed result.
  - Remedy: Map them to FetchFailure.
- **3-1 · P1 · Confirmed · Fixed**: One item the model cannot rank blocks its channel's backlog forever.
  - Where: `collector/run_cycle.py`. Cause: Loop stops at the first failed chunk, oldest first.
  - Remedy: Isolate the item, continue, stop retrying it after 5 failures. Result: the review extended it to "apply rules" jobs.
- **3-2 · P1 · Confirmed · Fixed**: A provider error such as a 429 fails the whole Civic run.
  - Where: `civic/ai_gateway.py`. Cause: Only two exception types mapped.
  - Remedy: Map every provider error to the typed one.
- **6-1 · P1 · Confirmed · Fixed**: A killed Civic run also silently blocks the next day's run.
  - Where: `civic/worker.py, db/civic_runs.py`. Cause: Expired pending run never swept.
  - Remedy: Sweep before scheduling; non-zero exit.
- **2-4 · P2 · Confirmed · Fixed**: A trickling server blocks the fetch lane for 60 minutes and starves later channels.
  - Where: `connectors/http.py`. Cause: Timeout is per read, no total limit.
  - Remedy: Total deadline per attempt.
- **3-5 · P2 · Confirmed · Fixed**: One bad first plan ends a run, even with owner-chosen sources.
  - Where: `research/orchestrator.py`. Cause: No retry; whole plan rejected for a duplicate.
  - Remedy: One retry, drop duplicates, collect owner sources.
- **3-6 · P2 · Confirmed · Fixed**: A failed optional second call discards a finished answer.
  - Where: `research/synthesis.py, conversation.py`. Cause: Optional call not isolated.
  - Remedy: Keep the main result.
- **3-10 · P2 · Confirmed · Fixed**: Model-call timeouts do not cover start-up, and clean-up can replace the result.
  - Where: `ai/llm_client.py`. Cause: Timeout wraps one call only.
  - Remedy: One bounded lifecycle, best-effort stop.
- **3-12 · P2 · Strongly evidenced · Fixed**: A large first fetch cannot be ranked inside the one-hour limit, so the worker keeps restarting.
  - Where: `collector/run_cycle.py`. Cause: No cap per cycle.
  - Remedy: 20-minute ranking budget per cycle.
- **4-2 · P2 · Confirmed · Fixed**: A deep read that cannot be saved is retried every 5 s with a paid model call each time.
  - Where: `collector/deep_read_worker.py`. Cause: No attempt cap.
  - Remedy: ASCII-safe JSON, 3 attempts.
- **4-3 · P2 · Confirmed · Fixed**: One "database is locked" in a heartbeat loses a research slot until restart.
  - Where: `collector/research_worker.py`. Cause: Heartbeat dies; cleanup re-raises.
  - Remedy: Retry the renewal; always free the slot.
- **4-4 · P2 · Confirmed · Fixed**: A write lock held over 5 s ends the jobs worker without handing back claims.
  - Where: `collector/jobs_worker.py`. Cause: poll errors end run().
  - Remedy: Tolerate a bounded number of failed polls. Result: the review extended it to the research worker.
- **5-6 · P2 · Confirmed · Fixed**: Research emails have no attempt cap or age limit.
  - Where: `research/notifications.py`. Cause: No limits.
  - Remedy: 3 attempts, 48 hours.
- **2-11 · P3 · Confirmed · Fixed**: One malformed entry loses the whole Google News query.
  - Where: `connectors/google_news.py`. Cause: No per-entry handling.
  - Remedy: Skip bad entries, raise if all are bad.
- **4-8 · P3 · Confirmed · Fixed**: Half an emoji in one title fails the source's whole fetch.
  - Where: `channels/collection.py`. Cause: Lone surrogate cannot be stored.
  - Remedy: Replace lone surrogates.
- **4-12 · P3 · Confirmed · Fixed**: Processes starting together on a new database can crash once.
  - Where: `db/connection.py`. Cause: WAL switch and migration unlocked.
  - Remedy: File lock around both.
- **4-14 · P3 · Confirmed · Fixed**: A stall over 3 minutes counts as a failed try of a rule job.
  - Where: `db/ranking_requests.py`. Cause: Renewal refuses an expired own lease.
  - Remedy: Renew while the claim token still matches.
- **5-11 · P3 · Confirmed · Fixed**: An invalid DIGEST_EMAIL_TO stops all fetching.
  - Where: `collector/jobs.py`. Cause: Fetch resolves the recipient first.
  - Remedy: Treat as missing and log.
- **6-8 · P3 · Confirmed · Fixed**: Some malformed outcome files stop all outcome processing.
  - Where: `civic/spool.py`. Cause: Correlation runs outside the per-file guard.
  - Remedy: Move it inside.

### Correctness

- **5-1 · P1 · Confirmed · Fixed**: Emails announce price drops and restocks that are no longer true.
  - Where: `channels/collection.py, db/item_events.py`. Cause: Open events never reconciled with the current listing.
  - Remedy: Suppress reversed events, keep the first old price.
- **2-5 · P2 · Confirmed · Fixed**: A response cut mid-body is accepted as complete.
  - Where: `connectors/http.py, deep_read/fetch.py`. Cause: http.client returns short bodies silently.
  - Remedy: Detect short bodies, retry as transient.
- **2-6 · P2 · Confirmed · Fixed**: Pages that declare their charset only in <meta> become garbage marked complete.
  - Where: `deep_read/fetch.py`. Cause: Header charset only, else UTF-8.
  - Remedy: BOM / strict UTF-8 / meta charset. Result: the review extended it to the Civic article and strategy readers.
- **2-8 · P2 · Confirmed · Fixed**: Discounts mix two variants or a sold-out size, so false bargains pass the discount rule (also 5-9).
  - Where: `connectors/shopify_collection.py`. Cause: min(price) and max(compare) across variants.
  - Remedy: Price and reference from the same available variant.
- **3-8 · P2 · Confirmed · Mostly fixed**: Civic merges different developments (two parties, first and third reading) and loses both.
  - Where: `civic/clustering.py`. Cause: Title overlap only.
  - Remedy: Refuse merges across parties, numbers and stages. Result: parties, numbers, readings, stance, months and main NZ places are told apart. Other place names can still merge at the 0.6 threshold.
- **3-9 · P2 · Confirmed · Fixed**: "12,000" vs "12000" rejects a correct entry; "1,200" lets the text claim "200".
  - Where: `civic/generation.py`. Cause: Tokenizer splits on separators.
  - Remedy: Normalize grouped numbers.
- **3-13 · P2 · Confirmed · Fixed**: Long deep reads silently drop the end of the article.
  - Where: `deep_read/summarize.py`. Cause: First 40 notes kept.
  - Remedy: Round-robin across chunks.
- **5-4 · P2 · Confirmed · Fixed**: After three failed sends a weekly group loses most of its content.
  - Where: `digest/selection.py`. Cause: Event age limit shorter than the wait.
  - Remedy: Extend the limit after an abandoned slot.
- **5-7 · P2 · Confirmed · Fixed**: Lots that already closed are mailed as new.
  - Where: `digest/selection.py`. Cause: Deadline not checked.
  - Remedy: Exclude and expire them.
- **5-8 · P2 · Confirmed · Fixed**: A new listing missing from one fetch is never announced.
  - Where: `channels/collection.py`. Cause: Event suppressed on retirement.
  - Remedy: Keep the event; inactive items are hidden already.
- **5-10 · P2 · Confirmed · Fixed**: Changing a store's address, or an empty first fetch, mails the whole catalogue as new.
  - Where: `db/sources.py, collector/run_cycle.py`. Cause: Baseline inferred from last_fetch_at.
  - Remedy: Explicit baseline flag.
- **9-2 · P2 · Confirmed · Fixed**: Evidence the owner excluded still shapes the next answer.
  - Where: `research/orchestrator.py`. Cause: Exclusions not applied before assessment.
  - Remedy: Apply them.
- **2-12 · P3 · Confirmed · Fixed**: An oldest-first feed with over 50 entries never shows new ones.
  - Where: `connectors/rss_feed.py`. Cause: First 50 in document order.
  - Remedy: Newest 50 when dated.
- **3-14 · P3 · Confirmed · Fixed**: The ranking parser rejects harmless output and accepts duplicates.
  - Where: `ai/response_parser.py`. Cause: Strict fence and types.
  - Remedy: Tolerant read, strict values.
- **5-13 · P3 · Confirmed · Fixed**: A listing being re-ranked is left out of that email.
  - Where: `digest/selection.py`. Cause: Unscored counted as score 0.
  - Remedy: Hold unscored events for the next email and report them.
- **5-15 · P3 · Confirmed · Fixed**: Page and email disagree at the discount threshold.
  - Where: `channels/views.py`. Cause: Page rounds first.
  - Remedy: Filter on the exact value.
- **9-11 · P3 · Confirmed · Fixed**: The type filter misfiles clear names (gumboots, "Two Pack").
  - Where: `channels/product_category.py`. Cause: Missing words and phrases.
  - Remedy: Extend the rules.
- **9-12 · P3 · Confirmed · Fixed**: Titles with macrons do not match their plain form.
  - Where: `title_similarity.py`. Cause: ASCII-only tokens.
  - Remedy: Fold accents.
- **9-13 · P3 · Confirmed · Fixed**: Feed text runs words and table numbers together.
  - Where: `connectors/text.py`. Cause: Block tags not separators.
  - Remedy: Add them; skip script and style.
- **9-14 · P3 · Confirmed · Fixed**: Civic same-URL dedup stops at 30 days although no limit is promised.
  - Where: `db/civic_dedup.py`. Cause: Horizon applied to URLs too.
  - Remedy: No horizon for URLs.

### Operations

- **6-3 · P1 · Confirmed · Fixed**: The documented release leaves the Civic image behind, which then refuses the new schema.
  - Where: `deploy/release.sh`. Cause: release.sh does not know the :civic image.
  - Remedy: Build and tag both images.
- **6-4 · P2 · Confirmed · Fixed**: Restore leaves Civic timers running: it can blank the restored database or publish news twice.
  - Where: `deploy/README.md`. Cause: Steps stop only three units.
  - Remedy: Stop the timers; restore through a temporary file.
- **6-7 · P3 · Confirmed · Fixed**: After a bad release and a fix, prune deletes the last good image.
  - Where: `deploy/release.sh`. Cause: :rollback follows any image.
  - Remedy: Only images that passed checks.

### UX

- **1-4 · P2 · Confirmed · Fixed**: An expired session blanks the story list on click, or ends on a 405 page.
  - Where: `web/deps.py`. Cause: htmx follows a redirect to sign-in and finds no target; `next` is a POST URL.
  - Remedy: HX-Redirect to sign-in with the current page as `next`.
- **2-7 · P2 · Confirmed · Fixed**: A DNS hiccup is not retried and is shown as "address not allowed".
  - Where: `url_safety.py`. Cause: Every resolver error is an unsafe-URL error.
  - Remedy: Separate, transient error.
- **7-1 · P2 · Confirmed · Fixed**: A wrong confirmation or a conflict shows a raw JSON page.
  - Where: `web/app.py`. Cause: Only 403, 404, 422 and 500 have an HTML page.
  - Remedy: HTML error page for every HTTP error in a browser.
- **5-14 · P3 · Confirmed · Fixed**: One listing can appear twice in the same email.
  - Where: `digest/selection.py`. Cause: One entry per event.
  - Remedy: One entry per item.
- **9-10 · P3 · Confirmed · Fixed**: A question over 200 characters without a keyword fails with a misleading error.
  - Where: `web/research.py`. Cause: Whole question used as the query.
  - Remedy: Cut at a word boundary.

### Privacy

- **1-5 · P2 · Confirmed · Fixed**: The sign-in page shows anyone the owner's last login time, IP and country.
  - Where: `web/admin/auth.py`. Cause: Attempt shown before sign-in.
  - Remedy: Show it on the System page only.
- **3-11 · P2 · Confirmed · Fixed**: Every prompt and answer stays on disk, even after a session is deleted.
  - Where: `ai/llm_client.py`. Cause: The CLI persists each session.
  - Remedy: Delete the CLI session after each call.
- **1-10 · P3 · Confirmed · Fixed**: Undo copies, rule previews and expired sessions are never pruned; Undo drops off the list after 25 actions (also 4-11).
  - Where: `db/admin_actions.py`. Cause: No retention pass; list limited by row count.
  - Remedy: Daily retention pass; always list undoable actions.
- **1-11 · P3 · Confirmed · Fixed**: Unfinished draft channels are visible to anonymous readers.
  - Where: `web/public.py, web/reading.py`. Cause: list_channels ignores setup_stage.
  - Remedy: Hide drafts from anonymous readers.
- **1-14 · P3 · Confirmed · Fixed**: /docs, /redoc and /openapi.json stay open in private mode.
  - Where: `web/app.py`. Cause: FastAPI defaults.
  - Remedy: Disable them.

### Performance

- **4-5 · P2 · Confirmed · Fixed**: Deleting a 20,000-item channel can hold the write lock 15 s.
  - Where: `db/schema.sql`. Cause: Cascade scans summary_rewrite_log.
  - Remedy: Index on item_id. Result: deleting 20,000 items with 20,000 log rows now holds the lock 0.3 s instead of 15 s.
- **6-10 · P3 · Confirmed · Fixed**: Store pages take 0.8 s at 6,000 listings.
  - Where: `channels/product_category.py`. Cause: Regex classification for every listing on every view.
  - Remedy: Bounded cache.

### Observability

- **6-5 · P2 · Strongly evidenced · Fixed**: Nobody is told when a Civic run fails, though the docs say so.
  - Where: `civic/worker.py`. Cause: No notification queued.
  - Remedy: Queue a run_failed notice.
- **9-3 · P2 · Confirmed · Fixed**: Research source failures are never shown; a refresh where every source failed counts as completed.
  - Where: `research/orchestrator.py`. Cause: Failures kept in memory only.
  - Remedy: Store and show them; an all-failed refresh fails.

### Build

- **6-6 · P2 · Confirmed · Fixed**: The main image installs versions CI never tested.
  - Where: `Containerfile`. Cause: pip without the lock.
  - Remedy: Install from uv.lock. Result: the image itself was not built here (no Podman); the same locked install and imports ran outside a container.

### UI

- **7-2 · P2 · Confirmed · Fixed**: Opening a citation pushes the research side panel out of view.
  - Where: `static/admin.css`. Cause: Grid column grows with its content.
  - Remedy: minmax(0,1fr) and wrapping.
- **7-3 · P3 · Confirmed · Fixed**: The email groups table needs sideways scrolling at 1440 px, hiding its actions.
  - Where: `static/admin.css`. Cause: Non-wrapping cells.
  - Remedy: Let the address and subject wrap.
- **7-4 · P3 · Confirmed · Fixed**: Email groups and Delivery pages scroll sideways at 375 px (401 and 379 px wide).
  - Where: `static/admin.css`. Cause: Rows wider than the sheet.
  - Remedy: Shrinkable fields.

### Accessibility

- **7-5 · P2 · Confirmed · Fixed**: Keyboard focus lands fully under the sticky save bar on 7 of 9 forms (WCAG 2.4.11).
  - Where: `static/admin.css, beehive.js`. Cause: No scroll padding.
  - Remedy: Scroll padding for the bar.
- **7-6 · P3 · Confirmed · Fixed**: Channel pages skip from h1 to h3; feedback forms put role=group on a form.
  - Where: `templates`. Cause: Markup.
  - Remedy: Correct heading and roles.
- **7-7 · P3 · Confirmed · Mostly fixed**: The home link's accessible name does not contain its visible text (WCAG 2.5.3).
  - Where: `templates`. Cause: aria-label replaces the text.
  - Remedy: Name starts with the visible text. Result: the deep-read chips still have a label that differs from their visible text.

### Docs

- **6-11 · P3 · Confirmed · Fixed**: Docs that do not match the code (version, research rollout, a missing variable).
  - Where: `README.md, deploy/README.md, docs/configuration.md`. Cause: Drift.
  - Remedy: Correct them.

### Tests

- **8-1 · P3 · Confirmed · Fixed**: 8 tests need real DNS and fail offline.
  - Where: `tests/connectors`. Cause: Resolver not faked.
  - Remedy: Fake resolver in the test fixtures.

### Architecture

- **8-2 · P4 · Confirmed · Kept**: About 60 repository functions have no production caller, only tests.
  - Where: `db/`. Cause: Built ahead of use, mostly Civic.
  - Remedy: Listed, not removed. Result: removal touches many tests and changes nothing for the owner.
- **8-3 · P4 · Confirmed · Kept**: Two import cycles hidden behind function-level imports.
  - Where: `civic/, connectors/civic_*`. Cause: civic and connectors own parts of one catalogue.
  - Remedy: Listed, not changed. Result: no import-time cycle exists; moving the catalogue is a separate refactoring.
- **8-4 · P4 · Confirmed · Kept**: Three modules of about 1,900 to 2,400 lines.
  - Where: `civic/worker.py, channels/views.py, web/public.py`. Cause: Grown by feature.
  - Remedy: Listed, not split. Result: splitting would move code without fixing a defect found here.

## Quality scorecard

Baseline scores. The final scores are in the implementation report.

| Dimension | Score | Why |
|---|---|---|
| Product coherence | 8 | One owner, three channel types, clear glossary; Civic is a second product inside the first |
| UI | 8 | One consistent dark sheet; a few overflows (7-2 to 7-4) |
| UX | 7 | Good states and undo; dead ends on conflicts and expired sessions (1-4, 1-7, 7-1) |
| Functional completeness | 8 | Every documented feature exists |
| Logic correctness | 6 | False price drops, merged Civic stories, wrong discounts |
| Architecture | 8 | Clear layers and records; Civic has hidden cycles (8-3) |
| Code quality | 7 | Careful, well explained; three very large modules (8-4) |
| Data architecture | 8 | Versioned, tested migrations; some split commits |
| State management | 7 | Fenced claims; weak where two views of "current" meet (9-1, 5-3) |
| Performance | 8 | Most pages under 0.5 s at 50,000 items |
| Reliability | 5 | Most of the 13 P1 findings are failures that spread or stay silent |
| Security | 8 | Sound design; password rotation and proxy headers fell short |
| Test quality | 8 | Fast and broad; outages and upstream changes were the gap |
| Build and release | 6 | Careful script, but unlocked main image and a forgotten Civic image |
| Accessibility | 7 | Good contrast and labels; focus hidden under the save bar |
| Documentation | 8 | Unusually complete; small drift |
| Overall | 7 | Good foundations, weak at admitting failure |

## Prioritized improvement plan

| Order | Work | Findings | Impact | Risk | Complexity | Depends on | Verified by |
|---|---|---|---|---|---|---|---|
| 1 | Schema 11 (additive) | 3-1, 4-2, 4-5, 5-6, 5-10, 9-3 | Enables the caps below | Low | Low | - | Parity, fingerprint and upgrade tests |
| 2 | Outages are never read as "empty" | 2-1 to 2-7, 5-2 | High | Medium: sources may now show errors | Medium | - | Fakes for each outage |
| 3 | One failure no longer blocks or discards other work | 3-1 to 3-6, 3-10 to 3-12, 4-2 to 4-4, 6-1, 6-2 | High | Medium | High | 1 | Failing model, lock and clock fakes |
| 4 | Undo and sessions keep their promises | 1-1 to 1-4, 1-9, 1-10, 4-6, 4-7 | High | Low | Medium | - | Clear, refetch, undo |
| 5 | Email says what is true | 5-1, 5-3 to 5-14 | High | Medium | High | 1 | Selection and send tests |
| 6 | Release, backup and restore | 6-3 to 6-7, 6-9 | High | Low | Medium | - | Script tests with a fake Podman |
| 7 | Interface and accessibility | 1-4, 1-7, 1-8, 7-1 to 7-7, 9-1, 9-3 to 9-6 | Medium | Low | Medium | 4 | Browser before and after |
| 8 | Remaining correctness and docs | the rest | Low | Low | Low | - | Table tests |



## Unresolved

Four findings were kept on purpose and two are mostly fixed; the notes above say why. Smaller limits found while fixing or reviewing are listed under
"Unresolved issues" in the [implementation report](IMPLEMENTATION_REPORT.md#unresolved-issues).
