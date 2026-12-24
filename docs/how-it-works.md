# How it works

What happens between a source and your screen, what Beehive does with the text it fetches, and
why. Read this to change Beehive or to judge it. [CONTEXT.md](../CONTEXT.md) defines the terms, and
[docs/adr/](adr/) records the design decisions.

## The pipeline

```mermaid
flowchart LR
    Sources --> Collector
    Collector --> SQLite
    SQLite --> Ranker["AI ranker"]
    Ranker --> Workflow["Channel workflow"]
    Workflow --> Panels["Channel pages and home"]
    Workflow --> Email["Events, alerts, and digests"]
    Panels -->|"Owner requests deep read"| DeepRead["Article brief worker"]
    DeepRead --> SQLite
```

Every source adapter (connector) returns the same `RawItem` model, and everything lives in one
SQLite file ([ADR-0004](adr/0004-sqlite-not-duckdb.md)). The channel's type, its workflow, then
decides how items are ranked, stored, followed over time, turned into events and shown. News
(Editorial) items carry a read state. Store (Monitor) and auction (Tracker) listings refresh one
stable row each and keep a history of inactive listings. Email groups can mix channel types, while
watched auction lots get their own time-sensitive reminders.

A fetch failure in one source doesn't stop the others, and an AI failure only skips that channel's
ranking ([ADR-0002](adr/0002-per-source-per-channel-failure-isolation.md)). Unscored items are
retried on the next fetch, and a channel whose ranking keeps failing sends at most one failure
alert every six hours. When the AI works but rejects one group of stories, they are scored one by
one, so a single bad story doesn't block the rest. A story that fails this way five times is left
unscored until its content changes or you apply new rules.

Two always-on workers do everything that doesn't answer a web request. The jobs worker fetches
every active channel on its schedule, runs **Fetch now**, rule operations and deep reads, and sends
email and reminders. About once a day it also deletes what nothing reads any more, in small batches:
expired sessions, undo data past its seven days and the item copies of rule operations that
finished over 30 days ago. The research worker runs research sessions. Both poll their queues in
SQLite, so a restart loses nothing and local runs behave like a server
([ADR-0012](adr/0012-one-jobs-worker.md)). If a fetch hung until the jobs worker had to exit, the
source gets a visible failure and the next round starts with the channels after it. When it scores
news stories, the AI reads your **Relevant** and **Not relevant** votes as examples
([ADR-0001](adr/0001-vote-feedback-as-fewshot-prompt-context.md)).

## Channel types

A channel's type is chosen when it is created and never changes. Each connector declares which
types it supports. The admin only offers compatible sources, and storage and collection reject a
mismatch instead of treating every channel the same.

New channels use a draft setup stage. Their sources are inserted paused, and both manual and
scheduled collection refuse to run until explicit activation. Existing channels remain active
when the schema is upgraded. Source preflight uses submitted connection values without persisting
the source, content, events or health state.

The first complete, non-empty snapshot of a Monitor source is its baseline and reports nothing as
new. Pointing the source at another store or changing its settings starts a new baseline.

## Rule previews and reprocessing

Saving a channel profile changes future ranking only. Preview and reprocessing are separate
durable requests in SQLite, executed by their own jobs-worker lane. A preview uses draft rules on up
to five recent eligible items and stores comparison results without changing the saved profile or
items. An apply request snapshots eligible unread news items or current listings and uses the saved
rules to update their scores and summaries in place.

Claims have leases and recover after interruption. Each result is checked against the saved
profile, current item content and eligibility before it is applied. Changed, read or retired items
are skipped rather than overwritten, and so is a single item the AI cannot score while it scores
others. Cancellation preserves completed results. IDs, interactions,
timestamps and source state stay intact; reprocessing creates no discovery events and does not
revive delivered or suppressed notifications.

Previews have queue priority. Applies yield after each batch without consuming retries, rotate
fairly, and let their channel's waiting scheduled fetch run between batches. Fetching and rule
processing never run concurrently for the same channel, while other channels continue normally.

Email selection reapplies the current channel score cutoff to pending events. The HTML preview,
delivery diagnostics and actual send use the same selection policy. Preview and test send are
non-consuming; an empty test sends a diagnostic message instead of pretending there is a digest.

An update is checked against the item as it is now: closed lots are left out, and an item with
several pending updates appears once. An update the AI hasn't scored yet is neither sent nor
treated as below the cutoff. It waits for the next email, and up to seven days of that wait don't
count towards its age limit.

Email return links use the explicitly validated `site_url` setting in `app_state`, shared by
preview and delivery. Saved-brief links include their channel context and can point to a retained
result while its replacement is pending. Closing times are converted to the group's time zone.
These presentation changes do not alter selection, caps, scheduling or delivery watermarks.

## Reading recovery and context

The latest individual read/unread or unwatch operation stores a ten-minute recovery record in
`app_state`, separately from bulk read undo. The mutation and recovery record commit together.
Read undo checks the expected read/open/vote state; later explicit opens, votes and bulk read
operations invalidate the individual offer. Unwatch undo restores the saved reminder metadata
only if no later watch exists. An in-flight reminder cannot safely be replayed, so it gets an
explicit warning without an undo promise.

Global-search channel links carry the read/score scope, and channel matching includes stored
body text. Matching counts are separate from channel inventory counts. Archive date validation
runs before the query, retains the supplied dates and renders field feedback. Empty desk
sections use one bounded aggregate query over only the empty channels, not full channel views.

## Deep reads

A deep-read request is stored in SQLite before anything else happens, so the web request never
waits on fetching or the AI. The jobs worker picks it up within a few seconds
([ADR-0012](adr/0012-one-jobs-worker.md)). It fetches the article safely,
extracts its text and caches the brief. When the source text is partial or paywalled, the brief
says so instead of presenting it as complete. Reddit blocks automated page access, so a Reddit
brief falls back to the stored post text and says what may be missing. A request that keeps being
interrupted stops as failed after three tries.

The latest attempt and the last successful result share one row but have separate completion
timestamps. Regeneration resets the attempt's lease/error state without clearing the saved result,
language or warning. The existing claim/version fence still governs replacement; only a successful
completion updates the result and `result_completed_at`. A failed attempt leaves the saved brief
readable. Schema version 7 backfills that timestamp for existing successful briefs.

## Research sessions

A research session answers a one-time question outside any channel. Every research route,
including read-only views, needs the owner's sign-in; there is no public research page
([ADR-0008](adr/0008-research-sessions-are-owner-only.md)).

- **Fixed sources.** A plan can only use the credential-free news connectors approved for research:
  Reddit, Google News, Hacker News and the three official feeds. Store and auction monitors stay
  channel-only ([ADR-0007](adr/0007-application-controlled-research-tools.md)). Research can't
  browse an arbitrary URL or search the open web.
- **The AI proposes, the app runs.** The AI proposes and revises the plan and drafts the answer.
  The application validates every proposed search and makes every connector call itself. Any AI
  call that reads fetched text runs with no tools available, so an instruction hidden in fetched
  content has nothing to call.
- **Bounded runs.** Each run is limited to 20 minutes, eight planning rounds, 30 deep fetches and
  25 candidates per source, and can stop sooner when the evidence is enough.
- **Durable work.** Runs and chat replies are queued in SQLite and survive a worker restart or
  cancellation. Finished steps are saved before an evidence snapshot is sealed
  ([ADR-0009](adr/0009-durable-research-worker.md),
  [ADR-0010](adr/0010-durably-stage-research-evidence.md)).
- **Stable citations.** An evidence item gets its citation number the first time it is collected
  and keeps it, so a citation always points at the same item.
- **Model knowledge is labeled.** The answer may add general model knowledge in a separate,
  labeled section, never mixed into the part built from collected evidence.
- **Stored text.** Up to 30 evidence items per run are fetched in full, and their extracted text is
  stored in the local database until the session is deleted. Other items keep only the
  connector's snippet.
- **Archive and delete.** Archiving keeps a session's question, evidence and conversation, and
  blocks new runs and messages until it is unarchived. Deleting removes every research row for the
  session in one transaction. It doesn't securely overwrite freed SQLite pages or earlier copies in
  the write-ahead log, which can stay on disk until the file is vacuumed.
- **Long chats.** A chat can outgrow one AI context window. The AI keeps a versioned summary of the
  conversation, and a reply can refer back to it.

Research keeps its own data model ([ADR-0006](adr/0006-separate-research-data-model.md)). The plan,
collect, enrich, cluster and assess pipeline lives in `src/beehive/research/`, and running the
worker is covered in [deploy/README.md](../deploy/README.md#research-worker-adr-0009).

## Privacy and indexing

Beehive is built for one person. By default its reading pages (home, channel pages, archive,
search and finished deep reads) are public, and only the admin, research, the Watch List and every
change need the owner's password ([ADR-0003](adr/0003-public-read-surfaces-password-only-admin.md),
[ADR-0005](adr/0005-vote-writes-require-owner-session.md)). If your channels reveal private
interests, set **Who can read** to **Only you, after signing in**. Then anyone signed out goes to
the sign-in page first and comes back to the page they asked for
([ADR-0011](adr/0011-optional-private-reading.md)).

Every response sends `X-Robots-Tag: noindex, nofollow`, and every page carries the matching
`robots` meta tag, so search engines leave it out. Link previews still work: reading pages carry
Open Graph and Twitter card tags, and a deep read previews with its bottom line.

Before you publish a deployment, review its generated content, channel names, source settings and
reverse-proxy rules.
