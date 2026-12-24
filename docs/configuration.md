# Configuration

Every environment variable, setting and command in Beehive. A first run needs only three
variables; the [quick start](../README.md#quick-start) walks through them. To run Beehive on a
server, see [deploy/README.md](../deploy/README.md).

## Environment variables

Secrets and paths come from the environment. Everything else is set in the web app.

| Variable | Needed for | What it does |
| --- | --- | --- |
| `DB_PATH` | Every command | Path to the SQLite database. Defaults to `/data/beehive.db`, the path inside the container. |
| `SESSION_SECRET` | The web app | Signs the sign-in cookie. Use 32 or more random characters, for example from `openssl rand -hex 32`. The web app won't start without it. |
| `COPILOT_GITHUB_TOKEN` | Scores, summaries, deep reads, research and the model list | A GitHub fine-grained personal access token with the **Copilot Requests** permission ([GitHub's guide](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/authenticate-copilot-cli)). Classic tokens don't work. The collector, which also writes deep reads, and the research worker need it; the web app doesn't. |
| `ACS_CONNECTION_STRING` | Sending email | Connects to Azure Communication Services Email, the only email provider. Install the `email` extra to use it. Without it, Beehive prints each email instead of sending it. |
| `DIGEST_EMAIL_FROM` | Sending email | The sender address. Your Azure resource must allow it. Defaults to `beehive@example.com`. |
| `DIGEST_EMAIL_TO` | Sending email | The default recipient. The **Default email address** in the admin overrides it. |
| `DB_SYNCHRONOUS` | Tuning | SQLite's `synchronous` mode: `OFF`, `NORMAL`, `FULL` or `EXTRA`. Defaults to `NORMAL`: a crash loses nothing, and a power cut can undo the last few writes. |
| `TRUSTED_PROXY_IPS` | A reverse proxy | Your proxy's addresses, so the sign-in rate limit sees each visitor's real address. See [Reverse proxy and client addresses](../deploy/README.md#reverse-proxy-and-client-addresses). |
| `TRUST_CLOUDFLARE_HEADERS` | Cloudflare in front of the proxy | `1` takes the visitor's address and country from Cloudflare's headers. Set it only when every request comes through Cloudflare, because any other proxy passes on whatever the visitor sent. Needs `TRUSTED_PROXY_IPS`. Off by default. |
| `CIVIC_SPOOL_ROOT` | Civic commands | The PartyMap inbox/outcome root. Defaults to `/spool`; the Quadlet units bind it to `%h/.local/share/partymap-intake` on the host. See [PartyMap Civic automation](civic.md). |
| `CIVIC_SPOOL_SHADOW` | Civic commands | `1` writes and validates envelopes and outcomes without consuming outcomes or writing receipts. Defaults to `0`. |
| `CIVIC_LEGISLATION_API_KEY` | Civic commands | Optional key for the New Zealand Legislation API. Without it, that one source is left out and Civic reads legislation from the public sitemap only. The daily Civic unit passes it only if you add it there. |
| `BEEHIVE_REVISION` | Tracing a build | The commit an image was built from. `deploy/release.sh build` sets it; don't set it yourself. |
| `RESEARCH_WORKER_*` | The research worker | Pool sizes, polling and lease timing. See [Environment overrides](../deploy/README.md#environment-overrides). |

Keep credentials out of the repository. The server setup passes them in as Podman secrets.

## Settings in the web app

**Global settings**:

- **Platform language**: pages, email and AI output in English, Simplified Chinese, Japanese,
  Korean, Spanish, French or German. English is the default. Changing it doesn't translate
  summaries that already exist.
- **LLM model**: the model for future scores, summaries and deep reads. The default is
  `claude-haiku-4.5`. **Refresh list** loads the models your Copilot account offers. The research
  worker does the loading, so it has to be running. Old work isn't redone with the new model.
- **News time window**: 1 to 30 rolling days for Featured news and default news-channel lists.
  The default is 1 day, meaning the last 24 hours even across daylight-saving changes.
  A story without a publication time counts from its first collection. Explicit searches and
  the archive retain history; live store and auction listings are not age-limited by this setting.
- **Who can read**: **Anyone with the link** (the default) or **Only you, after signing in**. It
  covers the home page, channels, the archive, search and deep reads. Links in emails still work;
  they open after you sign in.

**Email groups**: the **Default email address**, and for each group its channels, recipient and
**Delivery schedule**. A schedule is either a fixed interval, or selected weekdays at a local
`HH:MM` time in a timezone such as `Pacific/Auckland`. Each group shows its last check, last send,
next send and latest error. Schedule forms show a read-only first/next-send forecast before
saving. New interval groups can be due immediately if content is eligible.

**Each channel** uses task tabs. **Organization rules** holds **What to focus on**,
**Highlights per channel** and **Minimum AI score**. **Sources** manages and tests connections.
**Email** chooses website-only delivery, an existing group or a new daily email. **Settings**
holds the name, **Fetch schedule** and **Failure alert email**. The schedule is every 3 or 6 hours,
or once a day at a time in a timezone. A daily fetch keeps to its time: a late run doesn't push the
next one back, and **Fetch now** doesn't move it.

New channels remain drafts until **Start this channel**. Existing channels and their schedules
are unchanged by the upgrade. Saving rules does not rewrite existing results; use **Preview 5
items** and the separate confirmed **Reprocess existing content** action when needed. These
operations require the jobs worker. The current score cutoff also filters pending emails, but
lowering it does not restore previously excluded deliveries.

## Commands

Run these from the repository folder with `DB_PATH` set. On a server, the units in `deploy/` run
them for you.

| Command | What it does | On a server |
| --- | --- | --- |
| `python -m scripts.set_admin_password` | Sets or changes the admin password, signs every device out, and creates the database if it doesn't exist. | Once |
| `python -m scripts.run_web` | Runs the web app on port 8000, on all network interfaces. | Always on |
| `python -m scripts.run_jobs` | Runs active channels' scheduled fetches, **Fetch now**, rule previews/reprocessing, deep reads, email and reminders. Draft channels wait for activation. | Always on |
| `python -m scripts.run_research_worker` | Runs research sessions and chat replies, and loads the model list. | Always on |
| `python -m scripts.run_collector --mode fetch` | One fetch pass over every channel that is due, now. | By hand |
| `python -m scripts.run_collector --mode digest` | One pass of due email groups and research-finished emails, now. | By hand |
| `python -m scripts.run_collector --mode tracker-reminders` | One pass of due reminders for watched lots, now. The old name `auction-reminders` still works. | By hand |
| `python -m scripts.run_collector --mode deep-read` | Writes the next queued deep read, now. | By hand |
| `python -m scripts.run_collector --mode migrate` | Brings the database up to this version. Every command also does this when it starts. | At each release, after a backup |

Use the Python in your virtual environment, such as `.venv/bin/python`.

### Without the server setup

The buttons in the web app only queue work, and the two workers pick it up. Run the web app,
`scripts.run_jobs` and `scripts.run_research_worker`, and Beehive behaves the same as on a server:
channels stay current, and **Fetch now**, rule previews/reprocessing, **Deep read**, research and
**Refresh list** all work.
The `run_collector` job modes run one pass by hand, which helps when testing a change. They only
run while the jobs worker is stopped, so the two never fetch the same channel at once. The admin's
**System** chapter says when the jobs worker last checked in.
