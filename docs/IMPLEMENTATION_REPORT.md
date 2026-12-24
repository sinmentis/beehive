# Implementation report

What was changed after the [audit](AUDIT_REPORT.md) of 1.4.1, December 2026. It is based on `f72b2ff` and released as 1.5.0.

## Summary

- 96 of 102 findings are fixed, two are mostly fixed and four were kept on purpose. All 13 P1 findings are fixed.
- An independent review of the merged work then found 13 more problems, some of them caused by the first round. All were fixed.
- 7,848 tests pass, 27 are skipped, none fail. The baseline had 7,382 passes and 8 failures in the same offline environment.

## What changed and why

**Outages are errors, not empty results.** Connectors now separate "the site says there is nothing" from "the page could not be understood". Responses
cut short, stalled bodies and DNS failures are typed and retried, and every attempt has a total time limit. Before, one maintenance page could retire a whole
catalogue while the source looked healthy.

**One failure stays small.** A group the AI cannot rank is followed by one control call. If that fails too it is an outage and the cycle stops cheaply; otherwise the
items are ranked one by one and only the bad one is set aside. Research keeps five minutes for its conclusion, retries a bad plan once, and keeps an answer when an
optional later call fails. Civic defers unfinished candidates instead of rejecting them. Deep reads and research emails stop after three attempts.

**Workers survive a busy database.** Lease renewals retry, polls tolerate a bounded number of failures, and every exit hands claims back.
A channel that takes the worker down no longer starves the channels after it.

**Undo and sign-in keep their promises.** Snapshot and delete share one write transaction. Undo replaces re-collected copies, keeps newer votes and later edits, and
says what it could not restore. A new password ends every session.

**Email says what is true.** Pending price drops and restocks are checked against the current listing. Delivery is recorded for the version
that was mailed, and preview, test send and real send still share one selection policy.

**Release and restore.** `release.sh` moves the Civic image with the main one and never keeps an image that failed its checks as the rollback. The main image is built from
`uv.lock`. A test runs the documented restore commands.

## Important decisions

| Decision | Reason |
|---|---|
| Schema 11 is additive, compatible version stays 10 | A rollback to 1.4.x keeps working |
| An item is set aside after 5 failures of its own, until its content or the rules change | A poisoned item otherwise costs calls in every cycle |
| Ranking stops after 20 minutes per channel and cycle | A large new source must not reach the worker's one-hour limit |
| Civic run limit is 50 minutes | Matches ADR-0013 and the unit's one-hour timeout |
| A newer vote, deep read, watch or group arrangement wins over the undo copy | Undo should not destroy later work |
| Copied sources stay paused | A paused source is usually paused for a reason |
| Cloudflare headers need an explicit setting | Other proxies pass them on unchecked |
| Large modules and test-only functions stay | Moving them fixes no defect found here |

## Interface and accessibility

The visual design was kept: it is consistent and fits its purpose. Changes: readable error pages instead of raw JSON, errors beside the field with the input kept, an expired
session that returns to the page, an email groups table that fits at 1440 px, no sideways scrolling at 375 px, citations that stay in their panel, focus that is not hidden
under the save bar, failed research sources named on the page, and corrected headings and labels. 68 pages were compared before and after at three widths
in Chinese and English.

## Data, performance and security

- New columns: attempt counts on deep reads and research emails, ranking failures on items, a baseline flag on sources, source failures on research runs. New index on
  `summary_rewrite_log(item_id)`.
- A database written by the 1.4.1 code, with jobs in flight, was upgraded and run with the new workers. Nothing was lost or mailed in bulk, and the old code still opened it.
- Deleting a 20,000-item channel holds the write lock 0.3 s instead of 15 s in the worst case measured.
- Building a 6,000-listing store page takes about 420 ms instead of 750 ms once the category cache is warm (measured during the audit with the same cache).
- Search now folds accents, which costs time: about 0.7 s of database work for 20,000 stories, 0.1 s for all-Chinese terms.
- Store connections go to the address that was checked. Fetched text cannot close its prompt block. Parallel guesses cannot pass the sign-in limit.
- urllib3 and lxml-html-clean were upgraded; pip-audit reports no known vulnerability in the lock.

## Tests and checks

| Check | Result |
|---|---|
| `python -m pytest -q -n 4` (whole suite, offline, locked dependencies) | Passed: 7,848 passed, 27 skipped |
| `ruff check .` | Passed |
| `pip-audit` on the exported lock | Passed: no known vulnerabilities |
| Upgrade from schema 9 (killed at every step) and from a 1.4.1 database at schema 10 | Passed |
| Browser: 68 pages, 1440/768/375 px, zh-CN and en; click-through of the main journeys | Done, no regressions found |
| README quick start in a scratch directory | Done up to real collection, which needs the network |
| Copilot runtime against a local fake provider | Done: no tools offered, session files removed |
| Both images built with Docker on amd64; web, jobs, research and Civic maintenance started from them | Passed. This found a base image pinned to ARM only, now fixed; CI builds both images from now on |
| Podman, systemd, SELinux, the release script on a real host | Not run: not available here |
| Backup script tests | Skipped: no `sqlite3` command line tool here; CI runs them |
| Real Copilot model, real email provider, live stores, auctions and feeds | Not run: no access |
| Static type checking | Not run: the project has no type checker set up |

About 460 test cases were added. Tests that asserted a defect were changed, for example the one that expected unfinished Civic candidates to be rejected.

## Scorecard

| Dimension | Before | After | Reason |
|---|---|---|---|
| Product coherence | 8 | 8 | Unchanged |
| UI | 8 | 9 | Known overflows are gone |
| UX | 7 | 8 | No dead ends on conflicts and expired sessions |
| Functional completeness | 8 | 8 | Same features, fewer gaps |
| Logic correctness | 6 | 8 | Events, discounts and Civic merging corrected; untested on live data |
| Architecture | 8 | 8 | Unchanged |
| Code quality | 7 | 7 | Shared parser and text handling; large modules remain |
| Data architecture | 8 | 9 | Atomic steps, retention, safe concurrent start |
| State management | 7 | 8 | One rule for "current" evidence and delivered versions |
| Performance | 8 | 8 | Faster deletes and store pages, slower search |
| Reliability | 5 | 8 | Failures are visible and bounded; not yet proven in production |
| Security | 8 | 9 | Sessions, proxy headers and sign-in limit fixed |
| Test quality | 8 | 9 | Runs offline and covers outages |
| Build and release | 6 | 8 | Locked image and Civic included; release script not run on a host |
| Accessibility | 7 | 8 | Focus, headings, names; no screen reader session |
| Documentation | 8 | 9 | Drift removed, restore steps tested |
| Overall | 7 | 8 | |

## Unresolved issues

1. **P2, needs a deployment:** the release script and the units have not run on a real host.
2. **P3:** Civic stories that differ only in a less common place name can still merge (3-8). The same event told with "21 days" and "three weeks" is split.
3. **P3:** a page that names its charset only in the HTTP header is still read as UTF-8 in Civic.
4. **P3:** a model that answers simple calls but fails on every real item makes Beehive set items aside after five cycles. It sends an alert, and applying the rules resets it.
5. **P3:** a store source whose first fetch was empty before the upgrade announces its first catalogue once.
6. **P3:** the admin cookie always needs HTTPS, so another device cannot sign in over plain HTTP.
7. **P4:** stores that list only in-stock items never send "Back in stock" (5-16).
8. **P4:** about 60 functions are used only by tests (8-2), two hidden import cycles (8-3), three very large modules (8-4).
9. **P4:** deep-read chips have a label that differs from their text (7-7). Undoing "Mark all as read" cannot see that a story opened before was opened again.

## Project status

Functionally complete for its purpose, testable and maintainable. The Python package installs and runs; the images build and start. Ready for a staged release: back up, build, migrate, promote, then watch
source errors and the next Civic run for a day.
