# How OpenSeats looks

All styles live in `usc_alarm/static/app.css`. Light only, system type, no web fonts.

## Layout

- **The Alarms page is the only one built from tiles.** Everything else is a
  plain page heading (`.page-head`) over one white sheet (`.sheet`).
- **Sections in a sheet are split by a hairline, never another card.** No boxes
  inside boxes, no icon tiles, no coloured stat cards.
- A settings section is `.set`: what it is on the left (`.set-label`), the
  control on the right (`.set-body`). On a phone they stack.
- One field plus its button goes on one line: `.field-row`.
- Rarely used things collapse: `.tile.panel` inside a sheet shows as a plain row.
- Numbers that only inform go in `.facts`, straight on the background.
- Tables that matter on a phone get `class="stack"`, so nothing scrolls sideways.

## Colour

| Token | Value | For |
|---|---|---|
| `--cardinal` | `#990000` | Brand, links, current page, main action on a working page |
| `--gold` | `#ffcc00` | USC mark and the watched count |
| `--canvas` | `#efe9e0` | Background |
| `--tile` | `#ffffff` | Sheets and tiles |
| `--line` | `#ece6dd` | Hairlines |

Buttons in settings are outlined, so a page of saves stays quiet. Red outline
means it removes something. Badges only report a state worth noticing.

## Words

Sentence case, short, plain. Say what a control does, not how it is built. A
button names its action ("Save email"), and help text appears only when someone
could get it wrong.
