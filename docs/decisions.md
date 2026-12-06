# Decisions

Short records of design choices, why they were made, and when to revisit them.

## 1. Module isolation

**Decision (2026-10-18):** keep modules in-process for first-party, trusted
code, protected by host guards (fetch timeout, single-flight, bounded
output/HTTP/cache/logs, serialized printer, rate limit, backoff, quarantine).

Rationale: the module interface and single egress path make these guards
enforceable in one place; a subprocess worker would add IPC, packaging,
credential, and printer complexity before a concrete third-party need exists.

**Revisit when** any of these becomes true:

- Third-party or LLM-generated modules are accepted.
- A module needs a hard resource cap (memory/CPU) rather than a deadline.
- Modules need crash isolation.

Required model at that point: a child process per module, `Block` data over
JSON IPC or stdout, hard kill and restart on timeout, and explicit credential
passing. That changes the module interface, so decide before the number of
modules grows much further.

## 2. Context extension point

**Decision (2026-10-18):** extend `ModuleContext` with a bounded `cache`
helper (available to all modules) instead of adding a second
fetch API.

- Cached storage: `ctx.cache.read_text/write_text`, 50 MB / 30 day LRU cap.
- Parallel fan-out: stays module-local (Hacker News uses a bounded pool). The
  host cannot safely genericize module-specific fan-out.
- Credential loading: stays module-local for now; credentials files are
  module-specific and must never be exposed by the HTTP API.

A second fetch API would create two parallel interfaces without evidence of a
shared need. Revisit if three or more modules duplicate the same logic.

## 3. Logging sinks

**Decision:** the process owns a rotating file sink (`data/server.log`, 1 MB ×
3). When stderr is the systemd journal (`JOURNAL_STREAM` matches stderr's
device and inode), only the journal is used. Logs are echoed to stderr only
when it is a terminal; the manual start script redirects stderr to
`data/server.out`, which therefore holds only crashes and early failures. Text sinks log at INFO and above; the
in-memory ring shown in the console also keeps GPTA's DEBUG messages.

## 4. Authentication boundary

**Decision:** GPTA does not implement authentication. Deployments behind an
authenticating layer (Cloudflare Tunnel with Access/OAuth, an authenticating
reverse proxy, or a private network) do not need a second credential, and an
in-process token check cannot protect a directly exposed port on its own.
Binding beyond loopback logs a warning but still starts.

Browser-side defenses are kept because the console may run on a machine that
is also used for everyday browsing: a `Host` allowlist (`server.allowed_hosts`)
blocks DNS rebinding, and JSON-only writes plus an `Origin` check block CSRF.
A tunneled public hostname is added to the allowlist rather than disabling it.

## 5. Config evolution

**Decision (2026-10-24):** loading `config.json` repairs rather than rejects.
Saved settings are merged field by field with defaults; unknown or invalid
values are logged and replaced by defaults. API updates stay strict (400).
Only an unreadable file is fatal, with exit status 78, which the systemd unit
does not restart on.

Rationale: modules gain and lose options as they evolve. Rejecting the whole
file made any schema change stop the server from starting.

## 6. Core limits

**Decision (2026-10-24):** `max_chars` is a core limit every module has, since
the host enforces it. It counts the characters of the module's blocks (not the
header and footer the host adds). Modules declare only the extra limits they apply (for
example `max_items`), so the console never shows settings that do nothing.

## 7. Code layout

**Decision (2026-10-24):** `gpta/service.py` is a thin facade over separate
parts: `runner.py` (module runs), `scheduler.py` (when to run),
`outputs.py` (latest receipts), and `printing/` (print policy and device I/O).
Every physical print goes through `printing.Printer.submit()`, so new print
sources get the same enabled check, rate limits, and failure cut-off.

## 8. Image receipts and the Pillow dependency

**Decision (2026-10-24):** receipts are rendered as 1-bit images and printed
as ESC/POS raster graphics (`GS v 0`), replacing ASCII text. Pillow becomes
GPTA's one runtime dependency; until now the runtime was standard library
only. The font (DejaVu Sans Mono) is vendored in `gpta/fonts/`.

Rationale: text mode limited receipts to the printer's built-in font and code
page (so Unicode was reduced to ASCII) and could not draw rules, charts,
QR codes, or pictures. Drawing those needs font rasterisation and image
encoding; writing that on the standard library would mean a TrueType
renderer and a PNG encoder of our own. Pillow is mature, packaged by Nix
(which already provides the dev shell, scripts, and package), and used only
by the renderer and the raster encoder.

- The raw paths stay (`lp -o raw` and `/dev` device nodes); the CUPS raster
  driver is not used, so GPTA controls every dot, the bands, and the cut.
- Modules still return data, not images: small frozen, JSON-serialisable
  block dataclasses (`gpta/blocks.py`), so receipts can be saved and
  re-rendered at a new paper width, and the IPC route in decision 1 stays
  open. Saved state stores blocks, not PNGs.
- The preview PNG is the printed image, pixel for pixel.

**Revisit when** the target hardware needs a dependency-free build (Pillow
not available), or a printer cannot handle `GS v 0` raster data.

## 9. QR codes and the segno dependency

**Decision (2026-10-26):** QR codes (the `QrCode` block, first used for the
source link in a printed web page's header) are encoded with
[segno](https://github.com/heuer/segno), GPTA's second runtime dependency.

Rationale: Pillow draws but does not encode QR codes, and an encoder of our
own (Reed–Solomon, masking, version tables) is a lot of code to get exactly
right. segno is pure Python with no dependencies of its own and is packaged
by Nix. Only the renderer uses it; it supplies the module matrix and GPTA
draws the dots, so the preview stays pixel for pixel what prints.

**Revisit when** a dependency-free build is needed (see decision 8).

## 10. Formatting belongs to the receipt, and modules reach it through one facade

**Decision (2026-11-14):** a `Receipt` carries its own `layout`, `size` and
`lead`, and `render_image(receipt, width)` reads them. Modules choose them by
returning a `Document` from `fetch()`; a plain list still works and means the
defaults. Markdown is available to modules as `markdown_blocks`. Everything a
module may use is exported from `gpta/module_api.py`, which only re-exports:
blocks and `Document` from `blocks.py`, Markdown from `markdown.py`, the
download cache from `cache.py`, and the store from `storage.py`.

Rationale: columns, print size and Markdown were built for the Instant and
web page tabs and wired up in `service.py` as arguments to the renderer, so
module receipts could not use them and a saved receipt could not remember
them. Putting the style on the receipt gives every source (modules, Instant,
web pages, anything later) the same path: build a receipt, render it. The
style is saved with the blocks, so it survives a restart and a paper change.

- `module_api` must stay importable without Pillow, so `Document`, `LAYOUTS`
  and `PRINT_SIZES` live in `blocks.py`, not the renderer.
- Layout stays data, not code: a module names a layout, it does not draw.
  That keeps the IPC route in decision 1 open.

**Revisit when** `renderer.py` (about 1,100 lines) gains another block kind
or layout: split it into a `gpta/render/` package (text, layout, columns,
plain text) behind the same `build_receipt` / `render_image` functions.

## 11. State in SQLite

**Decision (2026-11-14):** durable state lives in one SQLite file,
`data/gpta.db`, through the standard library's `sqlite3` (no new
dependency). It holds the host's per-module run state (previously the whole
of `data/state.json`, rewritten after every run) and a key/value store for
each module, `ctx.store`. An existing `state.json` is imported once and
renamed `state.json.migrated`.

Options considered:

- **One JSON file per module** (the previous approach, extended): simple and
  readable, but every write rewrites the whole file, there are no
  transactions across keys, and each new kind of state needs its own file
  handling and locking.
- **`shelve` / `dbm`:** standard library, but the file format depends on the
  platform's dbm, values are pickles (unsafe to load, opaque to inspect), and
  it has no transactions or safe concurrent access.
- **SQLite:** standard library, one file, atomic transactions, crash-safe
  (WAL), inspectable with the `sqlite3` command, and room to add real tables
  and queries later.

Shape:

- Modules get a key/value API with JSON values, not SQL. It covers what
  modules need today (seen items, cursors, counters), keeps module code
  independent of the schema, and can be carried over IPC (decision 1).
- A run's writes are saved in one transaction, and only if the run produced
  a receipt, so a failed or timed-out run cannot leave state that disagrees
  with what was printed.
- Like `state.json`, the database is never fatal: a file that cannot be
  opened is moved aside (`gpta.db.corrupt-<time>`) and a new one started.
- Schema changes are scripts appended to `storage.MIGRATIONS`, tracked by
  `PRAGMA user_version`.
- `config.json` stays JSON: it is configuration, and people edit it by hand.
  The download cache stays as files: entries are large and evictable.

**Revisit when** a module needs to query its data (ranges, joins, more rows
than the key bound): give modules their own tables through a declared
schema, rather than raw SQL access to the shared file.

## 12. One print queue

**Decision (2026-11-14):** every physical print is a job in one persistent
queue (`print_jobs` in `data/gpta.db`), and a single dispatcher thread
prints the head job. `Printer.submit()` adds a job and returns; it no longer
prints in the caller's thread. This supersedes the "print now or refuse"
policy of decision 7, keeping its rule that every print goes through
`Printer.submit()`.

Rationale: the limits used to count jobs, not paper, and were checked only
at the moment of printing, so an overlong receipt printed in full, a
rate-limited automatic print was silently lost, and nothing could be seen,
reordered or stopped. A queue gives one place to hold, show and control
prints.

- **Hold, don't refuse.** The hourly cap delays the queue instead of
  dropping prints. Only a disabled printer or a full queue (50 jobs)
  refuses a print.
- **Length is checked at the head.** A job over `printer.warn_length_mm`
  holds the queue only when it is next, so short jobs ahead of it still
  print and the operator can move others past it. A print the operator
  already confirmed arrives approved.
- **Pause is state, not config.** It lives in the database, survives
  restarts, and does not touch `printer.enabled`.
- **Jobs store the rendered image** (a 1-bit PNG), so what prints is exactly
  what was queued, whatever the settings are by then. Finished jobs keep
  their record but not the image, except failed ones, which can be retried.
- **No automatic reprint.** A job interrupted by a restart or a device
  failure may be partly on paper; it is marked failed and left to the
  operator.
- **Bounded.** A module's newer scheduled receipt replaces its waiting one,
  jobs expire after `printer.job_expiry_hours`, and 200 finished jobs are
  kept as history.
- **Stopping** a job in progress is best effort: a device write is split
  into raster bands with a check between them; a CUPS job is cancelled.

Module results change with it: a run reports `queued` and the `job`, not
`printed`; a device failure shows on the job and as the module's
`print_error`.

## 13. Module output style is the operator's

**Decision (2026-11-14):** the size and layout of a module's receipt are
resolved at run time in this order: the module's own setting on its card
(`style`), what the module's `Document` asks for, then the printer's
`module_size` / `module_layout`. `Document.layout` and `size` default to
`None` ("no preference").

Rationale: paper and eyesight are the operator's, so their explicit choice
must win over a module author's; a module's request still beats a global
default, because the author knows the content.

## 13. QR selection lists

**Decision (2026-11-15):** selecting a printed item by scanning its QR code
is a host feature (`gpta/selections.py`, `ctx.selections`,
`Module.on_select`), not something each module builds.

- **The code holds a random token, not the action.** 96 bits, looked up in
  the `selections` table of `data/gpta.db`. The payload stays on the server,
  so codes are short (small, quick to scan), cannot be forged, and reveal
  nothing. A signed payload in the URL would need no table but makes codes
  large and needs a key to manage.
- **A plain `GET /s/<token>` acts.** A phone camera opens links; a confirm
  page would cost a tap per selection. This is the one state-changing GET,
  so it is narrow: it can only trigger the action the server itself stored
  for that token, `HEAD` is refused, and a repeat within 30 seconds is
  ignored, which absorbs link pre-fetching. The print queue's own limits
  (50 waiting jobs, long-print approval, pause) still apply.
- **Codes expire (7 days by default, set per list) and are reusable**, so a
  receipt on the fridge keeps working for a while. Expired codes are purged
  when new ones are made; each module keeps its newest 500.
- **`server.public_url` is required** and is the base of every link. The
  server does not guess it from a request, since the console is usually
  opened on `localhost`. Its host is accepted by the `Host` check.
- **Selections run beside scheduled runs,** not through them: no
  single-flight claim, no backoff, and the module's receipt in the console is
  left alone. At most 4 handlers run at once.
- Authentication stays where decision 4 put it. Behind an authenticating
  tunnel the phone signs in once; the token alone is not treated as enough
  to skip that layer.

**Revisit when** a selection needs input beyond "this one" (a quantity, a
text reply): that wants a small form page and a POST, not more GET routes.

## 14. Dithering pictures

**Decision (2026-12-06):** pictures are dithered by `gpta/dither.py` with
Pillow alone (no NumPy). The default is a clustered-dot halftone at 45°, and
dots are counted in linear light with a gamma control for dot gain.

- **Clustered dots by default.** A thermal head burns a single isolated dot
  less reliably than a group, and burnt dots spread. Error diffusion
  (Floyd-Steinberg, Atkinson, Stucki) shows more detail on screen but
  leans on isolated dots, so it is offered, not the default; the console's
  comparison print exists to settle this on the real printer.
- **Linear light, encoded grey.** The image stays 8-bit encoded grey; the
  conversion to reflected light is folded into the ordered thresholds and
  the error-diffusion table. Converting the pixels themselves to 8-bit
  linear light crushed the darkest fifth of a ramp to black.
- **Gamma, not a dot-gain model.** One familiar control, defaulting to 1.8,
  tuned against the test chart's step wedge. A measured per-printer curve
  would be more exact but needs a densitometer or a scanner.
- **Speed.** Ordered methods run in Pillow's C code (about 10 ms for a
  full-width picture). Error diffusion is a Python loop: 0.2–0.5 s for a
  576 × 700 picture, acceptable for a print; a page with many pictures
  should prefer an ordered method or dither off the request path.
- **The test chart is drawn in code**, so it needs no image file or licence.

## 15. Pictures in receipts

**Decision (2026-12-06):** a `Picture` block holds the source picture, not
its dots: grey, at most 576 pixels wide, as base64 JPEG (quality 92). It is
dithered when the receipt is rendered, with the image settings in force,
and the result is cached (64 pictures, by data, width and settings), so a
preview and its print cost one dithering.

- **Source, not dots,** so a picture follows the paper width, the margins
  switch and the image settings like text does, and a saved receipt stays
  data (decision 8). The price is dithering at render time, which the
  cache absorbs.
- **Grey JPEG at paper width** keeps a picture to tens of kilobytes; the
  reader keeps 8 fetched pages in memory, pictures included.
- **The renderer reads the image settings from a process-wide setting**,
  like the margins switch, instead of a parameter on every render call.
- **Fetching stays out of the parsers.** The reader and Markdown leave
  `PictureRef` markers; `gpta/pictures.py` fetches them through the
  reader's public-address-only connection, three at a time (sites such as
  Wikimedia answer more with HTTP 429, retried once), with a 30-second
  limit for the lot. A picture that fails is dropped, and counted.
- **Instant pictures are uploaded once** and referred to by id, so typing
  does not resend them for every preview.

**Revisit when** receipts are saved with pictures in quantity (module
output, print history): pictures could then move to a table of their own,
with blocks holding only a reference.

