---
name: Beehive
description: "The design system of the Beehive website: a quiet personal briefing in light and dark. Its values live in src/beehive/web/static/tokens.css."
---

# Beehive design system

Beehive is a morning briefing for one person. Someone opens it, sees what matters, acts on a few
things and leaves. The design serves that visit: the best story is the largest thing on the page,
everything else is quiet, and colour always means something.

This file says how to use the parts. The values themselves live in one place,
`src/beehive/web/static/tokens.css`, and are not repeated here.

## Principles

1. **Content leads.** Headlines are the heaviest thing in a list. Labels, sources and times are
   small and grey. Controls appear next to what they change.
2. **Colour is information.** Honey is how well an item matches. Blue is a link, focus or unread.
   Orange needs attention, red has failed or destroys, green is done or on. Nothing is coloured
   for decoration.
3. **Lines and space, not boxes.** Lists use hairlines. A filled band marks a message or a group
   of facts. Only things that float over the page (menus, dialogs, toasts) have a shadow.
4. **One way to do each thing.** One navigation, one button, one field, one status mark, one
   message, one table. A page composes them and adds layout only.
5. **State is a word.** Icons and dots make a state quicker to find, but never carry it alone.
6. **No explanatory small print.** A label has to be enough. If a control needs a sentence, fix
   its label or its placeholder. There is no introduction under a title, no hint under a field, no
   footnote, no legend, and no AI reasoning in a list. Text beyond labels and data is only an
   error with its next step, or what an action that cannot be taken back will do. How things work
   belongs in the user guide.

Do not add gradients, glass, glows, decorative icons, emoji, oversized headings, cards around
every section, or numbered chapters.

## Where things live

| File | Holds |
| --- | --- |
| `static/tokens.css` | Colours, type, space, radii, shadow, layers, speeds, control heights |
| `static/components.css` | Base, shell, buttons, fields, status, messages, tables, dialogs |
| `static/reading.css` | Home, channels, archive, search, the brief, lanes |
| `static/workspace.css` | Watch List and Research |
| `static/admin.css` | Channel, source, email and system pages |
| `templates/base.html` | The document and the one navigation |
| `templates/_shell_macros.html` | Brand, version and navigation counts |
| `templates/_icons.html` | Every icon |
| `templates/_reading_macros.html`, `_admin_macros.html` | Rows, tiles, scores, forms, messages |
| `web/shell.py` | What the navigation lists |

Every page loads all five stylesheets, so moving between areas never restyles the page. A new
colour, size or radius goes into the tokens or it does not exist. `tests/web/test_templates.py`
fails when a stylesheet reads a property that is not defined, defines one outside the tokens, or
uses a gradient.

## Colour

Each colour is a `light-dark()` pair. The page follows the system unless the visitor picks a theme
in the sidebar. The choice is a cookie (`beehive_theme`) that the server reads, so the right
colours are in the first paint.

- **Surfaces:** `--bg` the page, `--side` the sidebar, `--band` hover, selection and quiet
  messages, `--raised` what floats, `--field` inputs, `--photo` behind product photos.
- **Text:** `--ink` for what is read, `--ink-2` for what supports it, `--ink-3` for labels and
  hints. All three pass WCAG AA on `--bg`, `--side` and `--band`.
- **Lines:** `--rule` between things, `--rule-2` around groups, `--ctl` for the edge of a control
  (at least 3:1).
- **Score:** `--honey`, `--honey-soft` and the inks that go on them.
- **Meaning:** `--link`, `--ok`, `--caution` and `--danger`, each with a `-soft` background.
  Caution is orange so that it never reads as a score.
- **The primary button** is solid ink (`--solid`), which leaves colour free to mean something.

## Type

Archivo, self-hosted, with the reader's own system face for Chinese, Japanese and Korean. Seven
sizes: `--t-xs` badges and table heads, `--t-sm` meta lines and hints, `--t-md` controls and
tables, `--t-base` body, `--t-lg` section headings, `--t-xl` a lead story, `--t-2xl` the page
title. Body text is 400, controls and labels 550, headings 600 to 650. Numbers that are compared use tabular figures. Prose
stays inside about 44rem; headlines inside 72 characters.

## Space and shape

Space moves in 4px steps, `--s1` to `--s8`. Radii are 6px for small controls, 8px for controls and
photos, 12px for panels, and full for pills and dots. Controls are 36px high, small ones 30px, and
all of them 44px on a touch screen.

## Layout

- **Sidebar and one column.** From 880px up, the sidebar is always there. Below that it becomes a
  menu (the browser's own popover), with a slim top bar and a tab bar at the bottom.
- **Pages respond to their own width.** Layout rules are container queries on `.main`: 44rem (a
  phone), 50rem (tables turn into labelled records), 60rem (side columns drop below), 68rem.
- **Wide screens fill.** Sections sit side by side from 60rem each, and a long list splits into
  two lanes that scroll on their own from 115.5rem. The home page has four columns from 123rem.
- Forms and settings stop at 58rem.

## Components

### Navigation
The same first group on every page: Featured, Search, Watch List, Research, Archive. The second
group is the channels, or the admin's pages while the Owner is there. A grey number is a tally, a
blue badge is something new, an orange badge needs attention. A page below the top level has a
breadcrumb, and its parent is marked in the navigation.

### Buttons and links
`.btn`, with `.btn-primary` (at most one in view), `.btn-danger` and `.btn-sm`. `.icon-btn` needs
an `aria-label`. `.lnk` is a link inside text or a table. States: hover, active, focus, pressed,
disabled, and `.is-loading`, which shows a spinner and keeps the label.

### Choosing
`.seg` switches the view of the same content. `.tabs` moves between the parts of one thing. `.ms`
picks several values. `.pick` is a list of rows to choose from. `.days` picks weekdays.

### Fields
`.inp` inside `.fld` in filters and `.param` in settings, where the label is on the left and the
control on the right. An error sits under its field, in words, and is linked
with `aria-describedby`. A changed setting says "modified" beside its label, and the `.savebar`
stays in reach.

### Score
`.score` is a number in a cell of the hive: solid honey from 90, tinted from 60, grey below, a dash
when unranked. Use it for relevance only.

### Story
`rd.story_item` is the one story row: unread dot, score, headline, original title, then
source, time and actions. The dot is the read toggle. The home page's first wide section shows its
best story larger.

### Listings and lots
A tile on the home page, a plate in the gallery and a row in the list. Photos are square and never
cropped. The current price is bold, the reference price is struck through.

### Status and messages
`.st` is a dot and a word. `.note` is a message, with `-info`, `-done`, `-caution` and `-danger`. A
destructive action is a closed `details.note` that opens to its consequences and confirmation.
`.empty` says what is missing in one line and may offer one action. `.skel` stands in for text being written.
A toast (`.reading-action`) confirms and offers Undo.

### Tables
`.tbl`, with `.tbl-stack` when it must work on a phone. Each cell then needs a `data-label`.

### Icons
A small set from [Lucide](https://lucide.dev) (ISC licence), inlined by `icon('name')`, 1.75 stroke,
always beside a word or on a labelled button.

## Motion

Colour changes take 120ms, things that appear take 200ms. Nothing moves on its own except a
loading state. With reduced motion there is no animation or transition.

## Accessibility

The target is WCAG 2.2 AA: 4.5:1 text, 3:1 control edges, a 2px focus ring on everything,
44px targets on touch screens and 24px elsewhere, a skip link, one `h1`, headings in order, live
regions for changes made in place, and labels that contain the visible text.

## Brand assets

The mark is the honey hexagon in `static/favicon.svg`. `docs/assets/social-card.html` renders the
README picture and the site's share image from the real stylesheets; its header has the commands.
Render it again when the reading pages change.

## Digest email
A user-approved, code-led dark email (2026-10-30, evolved from seed `0f190027`). Each event is one complete, bounded block, not part of a continuous newsletter. Approval and capture provenance live in `.impeccable/surfaces/src-beehive-digest-templates-digest-email-html.md`.
- **Frame:** a fluid, single-column presentation table spans 100% up to a 640px maximum, with 8px outer gutters. Inline styles are the baseline; Outlook gets a conditional 640px wrapper. Metadata and the body declare a dark-only color scheme. Content begins immediately, with no visible masthead, contents list or section headings. A hidden, localized inbox preheader carries the digest name, date and channel/item counts.
- **Entry block:** entry slate (`#19232f`) on the email canvas (`#10151c`), with a 1px slate-blue stroke (`#62768c`), 5px corners and 10px by 12px padding. Blocks are 8px apart. The full summary comes first at 16px/24px in soft white (`#e7eaed`). The decision fact follows 5px below at the same size. A price change keeps the old price regular and the new price bold. A Tracker deadline is bold, absolute and local, with its date and its time plus zone each kept whole, and the Tracker label moves to the reference line. Label-only facts are bold. References close the block at 14px/24px in `#a7b8cc`: the source link named by hostname, then a saved-brief link 10px after it, only when a saved brief exists.
- **Links:** blue (`#a9ceff`), always underlined with a 2px offset, at 14px/24px. They wrap within the block, so long URLs and names never overflow. The generic source label appears only when there is no hostname. Focus uses a 2px blue outline.
- **Group order:** an amber source warning (`#f0b44c`, 14px/21px, with a bold channel name and localized separator) precedes the group it qualifies. Events follow. The channel line closes the group at 14px/24px in `#a7afb7`, 12px before the next group: an optional omission note (punctuated in English and Chinese), then the localized link to that channel.
- **Footer:** per-channel health statuses, the snapshot note and the site link, at 13px/20px in `#a7afb7`.
- **Type:** the system stack (-apple-system, BlinkMacSystemFont, Segoe UI, Arial, PingFang SC, Microsoft YaHei, sans-serif) is for email compatibility only; it is not web typography. Text is regular weight except for bold decision facts and warning prefixes. Caps are not reduced, and there are no kind-colored accents or badges.
- **Behavior:** configured caps, group-local deadlines, explicit website return links and saved-brief-only links remain. Preview permits user-activated no-opener windows, but not scripts or same-origin privileges.
- **Email-local values:** the email keeps its own dark palette, written inline in `src/beehive/digest/templates/digest_email.html`. It does not read the site's tokens, and the redesign of the website did not touch it. Browser previews show no overflow, but native Gmail, Apple Mail and Outlook rendering has not been validated.
