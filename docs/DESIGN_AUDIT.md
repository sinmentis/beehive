# Design audit and redesign

December 2026. This is the audit of the 1.5.0 website and what the redesign changed. The design
system that came out of it is [DESIGN.md](../DESIGN.md).

All measurements use the same made-up data on both versions: five channels, about 60 stories, 34
listings, 17 lots, three research sessions, in Simplified Chinese and English.

## 1. Design audit

Beehive has one Owner and some anonymous readers. The Owner opens it often to answer "what matters
now?", mostly on a desktop and also on a phone, and opens the admin rarely. The 1.5.0 pages worked
and were consistent with their own rules, but those rules described a printed datasheet: numbered
chapters, tables, heavy lines, one dark theme. That suits a parts catalogue. It does not help
someone decide what to read.

Ranked by effect on the person using it:

| Dimension | Current problem | Severity | Proposed improvement |
| --- | --- | --- | --- |
| Information hierarchy | The home page is a stack of identical five-column tables. Nothing leads, and a score of 96 looks like a score of 62. | High | Lead with the best story and its reason. Give the score its own visible mark. |
| Navigation | Reading, workspace and admin have three different sidebars. Watch List and Research are small links at the foot, though the Watch List is opened often. | High | One navigation on every page, with both beside Featured. |
| Phone | Brand, a sideways channel strip and a row of links come first, so the first story starts 432px down an 844px screen. Raw feed addresses wrap over several lines. | High | A slim top bar, a bottom tab bar and a menu. Show the site, not the feed address. |
| Density of controls | Each story has two outlined buttons that say "relevant" and "not relevant". Twenty stories mean forty boxes competing with the headlines. | High | Quiet thumb icons with names for screen readers. |
| Filters | Auction filters fill about three rows before the first lot. Channel facts and scoring rules are always open. | Medium | One row on a desktop, folded on a phone, open only when a filter is active. |
| Destructive actions | Routine cleanup sits in full red blocks, so real failures do not stand out. | Medium | Neutral rows that open to the consequences and the confirmation. |
| Visual design | Dark only, one grey tone, square corners, no icons. Chapter numbers, a clock in the head and heavy rules take attention and carry no meaning. | Medium | Light and dark, one meaning for each colour, hairlines, a small icon set, no numbers. |
| Admin | Forms use a narrow column of a wide sheet. The channel overview is almost empty and repeats links from its tabs. | Medium | Label left, control right. The overview shows facts with links. |
| Research | Session tabs were hidden on a desktop. An empty citation card was always shown. | Medium | Tabs at every width. The card appears with a citation. |
| Brand | A plain outline hexagon and a word. Nothing else says Beehive. | Low | Honey, used only for relevance, in a cell of the hive. |
| Design debt | One 74 KB stylesheet with override layers for each area, and a 143 KB design document that mostly records exceptions. | Medium | Tokens, shared components, then page layouts. A design document short enough to read. |
| Loading | Buttons faded in from the browser's default colours on some page loads. | Low | No transitions until the first paint. |

The comparison was with the design conventions of Linear, Stripe, Notion, Raycast, Vercel and
Figma, from general knowledge of those products and not from a new study of them. The lessons taken:
one stable sidebar, neutral surfaces with rare colour, controls that stay quiet until needed,
settings as labelled rows, and dense lists that stay readable through weight and spacing.

## 2. Design direction

A quiet personal briefing. Headlines carry the page, and everything else steps back. Honey means
relevance and nothing else, which gives Beehive one recognisable detail: a score in a cell of the
hive. The system has one file of tokens, one file of components and three of page layouts. It does
not use gradients, glass, glows, decorative illustration, emoji or cards around every section.

## 3. Implementation summary

Every page was rebuilt on the shared parts, 33 page states in all: home and its ranked list, the
three kinds of channel, archive, search, briefs in each state, the Watch List, research with its
four tabs and failure state, every admin page, sign-in, error and 404.

- `tokens.css`, `components.css`, `reading.css`, `workspace.css` and `admin.css` replace the one
  `admin.css`: 74.3 KB became about 66 KB with a second theme included.
- `base.html` is the one document, with `_shell_macros.html` and `_icons.html` beside it.
- `web/shell.py` builds the navigation for every area.
- About 30 icons from Lucide are inlined. There is no new package, font or request to another
  host, and the content security policy is unchanged.

## 4. UX improvements

- The Watch List and Research are one click away on every page, and one tap on a phone.
- The home page shows the best story first, then channels side by
  side, then photos of listings and lots.
- At 1440px the first story starts at 172px instead of 238px, and the whole page is 2,148px instead of
  2,456px. At 390px it starts at 264px instead of 432px, and the page is 2,975px instead of 4,500px.
- Search is an icon inside its field, the unread dot is the read switch, and filters open only when
  they are in use.
- Breadcrumbs lead back from a brief, a session, a source or an email group.
- The theme follows the system or the visitor's choice, without a flash.
- Cleanup and deletion stay folded, and open to what they do before they ask.

## 5. Architecture changes

Routes, database, jobs, connectors, emails and AI prompts are unchanged, and the route
declarations of every changed module were compared with the previous version. The changes behind the pages:

- `shell.py` replaces three navigation builders.
- The home page decides which sections span the full width.
- RSS sources show their host on reading pages. The admin still shows the full address.
- Seventeen texts nobody used any more were removed from all seven languages. The new shell texts
  exist in all seven.

## 6. Responsive and accessibility

- Checked at 320, 390, 768, 1024, 1280, 1440, 2560 and 3840px: no sideways scrolling.
- Layout follows the width of the content, not of the window, so it holds with and without the
  sidebar.
- Text contrast is at least 4.6:1 and control edges at least 3:1 in both themes, on every page
  surface.
- Targets are 44px on touch screens and at least 24px elsewhere.
- Counts, states and pressed buttons have words for screen readers. Voice control can use the
  visible text of links and buttons.
- With reduced motion there is no animation.

## 7. Validation results

| Check | Result |
| --- | --- |
| Full test suite after the redesign | 7,863 passed, 27 skipped, 0 failed |
| Final `tests/web` run after the last edits | 1,283 passed, 0 failed (with the localization tests) |
| `ruff check` | Clean |
| 33 page states at 8 widths, in light or dark (both at 1440px), as the Owner; also as a reader at 1440 and 390px | No overflow, script error or failed page |
| axe-core, WCAG 2.2 A and AA plus best practice, 33 pages × 4 combinations | 0 issues |
| About 70 browser checks of real use (read, undo, vote, filter, watch, bulk actions, forms, sign-in, menu, theme) | Passed. Two that share the undo state with checks running beside them were confirmed on their own |

147 tests described the old markup. They were rewritten for the new markup and keep their
behavioural checks. One new file, `tests/web/test_shell.py`, covers the navigation and theme. The
tests also caught a mistake made during the redesign, a deleted deep-read route, which was restored
exactly.

**Not verified:** real devices and Safari or Firefox (all checks used Chromium), a real screen
reader, the production database, and use by people other than the author. The claims about ease of
use are design judgement, not a user study.

### Scores

| Quality | Before | After | Why not higher |
| --- | --- | --- | --- |
| Visual quality | 5 | 9 | Judged with placeholder photos |
| Consistency | 7 | 9 | The digest email keeps its old look |
| UX clarity | 6 | 9 | No user study |
| Interaction quality | 7 | 9 | Page changes still reload |
| Information hierarchy | 4 | 9 | The lead depends on good AI scores |
| Responsive quality | 6 | 9 | Not tried on real devices |
| Accessibility | 7 | 9 | No screen reader session |
| Component architecture | 5 | 9 | Some macros carry many options |
| Maintainability | 5 | 9 | Styles are long lines without a build step |
| Overall polish | 5 | 9 | |

The author gave these scores, so read them as a self-assessment.

## 8. After the first review: no small print

The Owner's verdict on the first version was that explanations were everywhere and meant nothing.
About 180 texts were deleted in all seven languages: introductions under titles, hints under
fields, footnotes, legends, the keyboard line, scoring explanations, the AI's reasons in lists and
the second sentence of every empty state. Error messages lost their asides. What stays is labels,
data, errors, and what a deletion will remove. The rule is in [DESIGN.md](../DESIGN.md), and a
test in `tests/web/test_templates.py` keeps hints from coming back.

## 9. Remaining issues

- **Digest email.** It still uses the earlier dark design. Email clients need their own testing, so
  it should be a separate change.
- **Older browsers.** The pages use `light-dark()`, container queries and the popover attribute.
  Browsers from before about mid-2024 get broken colours and no phone menu.
- **Admin tables around 1024px** become labelled records, which is readable but longer.
- **Upgrading.** Nothing needs migrating. Everyone follows their system's theme until they pick
  one, so a light system shows a light site after the upgrade.
