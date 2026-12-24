# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-24: confirmed means printed

`confirmed_seq` promises a program that a sheet is on the paper. In several
situations it said so too early, and after the end of a roll sheets were missing
without anyone noticing. The service now follows every open sheet on its own.
The rest of this release is about answers that reported success when the paper
said otherwise.

### Fixed

- **`confirmed_seq` waits for everything in front of a sheet.** The wait counted only the length of the sheet sent last. A 4 cm receipt right behind one of 480 cm confirmed both after three seconds, while the long one was still printing. The wait also counts a second per sheet for spin-up and cut now, measured on a TM-T20IV. The service keeps the backlog of the printer, across all senders, and confirms sheets one by one as their time comes. After a fault the backlog starts over, because the printer first prints what is left in its buffer.
- **An empty roll counts no matter who notices it.** Only a print of the same job took the note. When a status query or another sender ran into the fault, the torn sheet counted as confirmed as soon as the paper was replaced. After the last sheet of a job that was the only way to notice at all.
- **Every doubtful sheet needs its own reprint.** The first reprint after a fault cleared `interrupted` for the whole job. The other sheets then answered `duplicate: true` and `confirmed_seq` stepped over them, even for a sender that followed the README and was interrupted a second time. `interrupted` now stays `true` until all of them are printed again.
- **The last sheet can be reprinted after `final`.** The README asks for it, the service answered `409 job_done`. A closed job now takes the reprint of a sheet it has not confirmed, and still refuses new ones.
- **A receipt longer than the hourly contingent is no longer put off.** It was refused with a `Retry-After` of an hour, every hour. The refusal stays `429 budget_exceeded`, without the header, and with `retry_after_seconds: null`.
- **An overlong `key` or `job` no longer floods the audit record.** The refusal wrote it out in full, so about two dozen requests of 450 KB pushed every earlier record out of `audit.jsonl` and `audit.jsonl.1`. A record now keeps 200 characters of a value and its length.
- **A damaged `jobs.json` stops printing instead of being replaced.** The service started over with an empty ledger, so known keys printed again and the next print overwrote what was left. It now answers `503 ledger_unavailable`, as it already did for a file it may not read, and leaves the file alone. The interface shows that sentence instead of "No printer configured".
- **Another service on the printer's port no longer counts as a printer.** A receipt sent to an SSH or web server was reported as printed and charged. An answer in plain text is now a refusal: `printer_not_ready` when it comes to the status query, `printer_unreachable` when it comes to the receipt. For the latter the service listens for half a second, only when the status could not be read.
- **A heading that is cut off is mentioned.** Headings stay on one line and end at the width of the receipt. The preview now warns about that, the answer to a print carries the same sentence in the new field `warning`, and the command line logs it.
- **An unknown `size` is an error.** `"Large"` printed at the normal size and reported success. It now answers `400 bad_request`, in the preview as well.
- **A job identifier with a trailing line feed is refused**, and so are `.` and `..`. The line feed opened a second job next to the one it was meant for, and the other two cannot be asked for in a URL.
- **An open roll without a job belongs to its sender.** With `cut: false` and no `job`, the next receipt of anyone else without a job stuck to it. The source address now decides, and a stranger's receipt gets a cut in front.
- **The print button stays off while a receipt goes out.** The status query, every 30 seconds, freed it early, and a second click printed twice. Text typed in the meantime is no longer cleared.
- **A text with a Unicode line separator stays in the history.** U+2028, U+2029 and U+0085 broke the entry in two when it was read back, and the next print deleted it.
- **Umlauts from macOS file names print as umlauts.** They arrive as a letter plus a combining mark, which CP858 does not know, so "Köln" came out as "Ko?ln". `normalize()` in `src/receipt/markup.py` now composes them (Unicode NFC) before the layout.
- **A text or `key` cut off inside an emoji no longer prints twice.** Half a surrogate pair (`"\ud83d"`) cannot be encoded as UTF-8, so writing the ledger, the history or the audit record failed after the receipt was out: the answer was a 500, and a retry printed again. All three files now store it as its JSON escape. On paper it is a question mark, like any emoji.

### Upgrade notes

- Senders that rely on an unknown `size` falling back to `normal`, or that send a job identifier with a line feed at its end, now get `400 bad_request`.
- `jobs.json` is read as it is, including jobs in the middle of a run. There is no way back for those: 0.1.2 cannot continue a job this version has started.

## [0.1.2] - 2026-12-19: setuptools is held at 83.0.0 or later

`python-escpos` 3.1 requires `setuptools` without a version bound, so pip was
satisfied by whatever copy an environment already had. Releases before 83.0.0
have known vulnerabilities, the highest rated CVSS 8.8. `requirements.txt` now
sets the lower bound itself.

### Security

- **An existing environment no longer keeps a vulnerable `setuptools`.** `requirements.txt` requires `setuptools>=83.0.0`, and `requirements-dev.txt` inherits the line. Where no `setuptools` was present, pip already installed a fixed release; where one was, from an earlier install or bundled with the virtual environment, it stayed. Tested with `setuptools` 84.0.0.

### Known limitations

- **Pillow stays at 12.3.0, which has open advisories rated up to CVSS 9.8.** The one release that fixes them, 13.0.0, requires Python 3.11, and this project supports Python 3.10 (`requires-python` in `pyproject.toml`). Moving the pin means dropping Python 3.10, which a patch release does not do.

### Upgrade notes

- Run `pip install -r requirements.txt` in an existing environment; pip upgrades `setuptools` there if it is older than 83.0.0. Nothing else changes.

## [0.1.1] - 2026-11-13: Text can no longer carry printer commands

A review after the first release found two ways past the preview. Control
characters in the text reached the printer as ESC/POS commands, so the paper
could differ from the preview and escape the paper budget. And within the
20,000 character cap, a text of nothing but line feeds measured 7,511 cm, and
rendering it raised the peak memory of the process from 40 to 381 MB. Both are
closed.

### Security

- **Control characters in the text no longer reach the printer.** `normalize()` in `src/receipt/markup.py` removes them before the layout, and a tab becomes a space. Passed through, they acted on the device without showing in the preview or counting against the budget.
- **A single receipt is bounded at 600 cm of paper**, `MAX_LENGTH_CM` in `src/receipt/web.py`. The renderer checks it before it allocates the image; both endpoints answer `413 too_long` beyond it.
- **Request bodies over 512 KB are refused before they are parsed** (`MAX_CONTENT_LENGTH`), with `413 too_long`.

### Fixed

- **An unreadable job ledger stops printing instead of being overwritten.** A `jobs.json` that existed but could not be read was treated as empty: a retry under a known key printed a second sheet, and the next save replaced the file. The service now answers `503 ledger_unavailable` until it is readable. A ledger of the wrong shape, from a hand edit, is treated like unparsable JSON instead of failing each request that reads it with 500.
- **`--preview` on the command line printed whenever `RECEIPT_PRINTER` was set.** It falls back to the variable only without `--preview` now.
- **The command line sent without asking the printer first.** It now reads paper, cover and faults over DLE EOT, as the web interface does, and exits with 1 on a refusal.

### Changed

- **A tag publishes nothing past red checks.** `release.yml` runs lint and tests on the tagged commit first, and checks `__version__` in `src/receipt/__init__.py` against the tag as well as `pyproject.toml`. CI installs `requirements-dev.txt`, so it runs the same pinned pytest and ruff as a local run.
- **The print lock has a test that fails without it.** Four senders at once share an allowance that fits one receipt; exactly one gets through.

### Documentation

- A full cut costs about 3.4 cm, 5.4 cm at the large size, not 3.3 cm. The cell metrics live in two places, `FONT_CELLS` and `CELL_WIDTH`. `examples/nginx.conf` notes that `http2 on;` needs nginx 1.25.1. `CODE_OF_CONDUCT.md` names a private reporting channel instead of public issues.

### Upgrade notes

- A script that relied on `--preview` to print as well now needs `--host`.
- `too_long` also covers receipts over `MAX_LENGTH_CM` and bodies over 512 KB. `ledger_unavailable` (503) is a new error key.

## [0.1.0] - 2026-11-13: Receipt preview from the real byte stream, and a print API for programs

First public release: a web interface and command line tool for 80 mm ESC/POS
receipts, whose preview parses the bytes the printer receives.

### Added

- **Preview and print share one byte stream.** `build()` in `src/receipt/web.py` feeds both, and `POST /api/print` refuses with 409 when the previewed checksum no longer matches.
- **A Markdown subset, three type sizes (64, 48, 24 columns) and a history of the last 20 receipts.**
- **A contract for automated senders:** idempotency keys, announced jobs with a paper budget in centimetres, `confirmed_seq` to resume after a fault, and one response shape across the API.
- **The printer is asked about paper, cover and faults** over DLE EOT before anything is sent.

### Known limitations

- Font cell metrics are taken from the TM-T20IV datasheet, unverified on paper.
- No authentication; run it behind a reverse proxy.
- Raster images and QR codes are not drawn.

[0.2.0]: https://github.com/fidpa/thermal-receipt-webui/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/fidpa/thermal-receipt-webui/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/fidpa/thermal-receipt-webui/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/fidpa/thermal-receipt-webui/releases/tag/v0.1.0
