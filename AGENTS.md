# AGENTS.md

Instructions for AI coding agents (Claude Code, Codex, Copilot and others)
working in this repository. People are welcome to read it too.

Follow [CONTRIBUTING.md](https://github.com/texasmesh/.github/blob/main/CONTRIBUTING.md).
The rules below are the ones agents most often get wrong.

## Setup and checks

```sh
python -m pip install -e ".[dev]"
python -m ruff check .
python -m pytest -q
python scripts/check_site_docs.py
python scripts/make_channel_table.py --check
```

All four must pass before you say the work is done. CI runs the same
commands. Report what you ran and the result; don't say tests pass without
running them.

## Standards to follow

Read these before changing code, and follow them. They are the project's
standards, not suggestions; where they differ from your habits, they win.

- **[openHop plugin facts](https://github.com/texasmesh/openhop-plugin-starter/blob/main/docs/GUIDE.md)**
  (the starter's `docs/GUIDE.md`).
  This repository's `docs/GUIDE.md` is a copy with Mesh Lens's names.
  The rules agents most often break:
  - The page shares openHop's admin origin. Build DOM with `h()` in
    `ui/js/api.js` and set text with `textContent`. Never use `innerHTML`,
    inline script or style, or load anything from another site.
  - Mesh Lens uses an openHop API token, which is administrator-equivalent.
    It goes only through `meshlens/token.py` (stored in `<data>/openhop_token`,
    mode 0600) and `meshlens/openhop.py` (the read-only client). Never log it,
    print it, or put it in config, `runtime.json` or an error message.
  - Read the whole saved config, change it, and save all of it back.
    Write `runtime.json` atomically.
  - Stop quickly on SIGTERM; persist state before anything that restarts the
    plugin.
  - A new `ui/` subdirectory needs its own line in
    `[tool.setuptools.data-files]` in `pyproject.toml`.
- **Vendored meshkit.** `meshlens/_vendor/meshkit` is a pinned copy of
  [openhop-meshkit](https://github.com/texasmesh/openhop-meshkit). Never edit
  the vendored copy; change `texasmesh/openhop-meshkit`, then re-vendor with
  its `scripts/vendor_into.py`. Its safety rules (token handling, the
  read-only API client, hostile-text defusing) don't get weaker.
- **`docs/DESIGN.md`:** what Mesh Lens is for, its threat model, and its
  numbered rules (R, L); its latest revision wins. The hard limits:
  - Receive-only. Mesh Lens never transmits and runs no companion.
  - The token is sent only on GET, only to the paths in `ALLOWED_GET_PATHS`
    (`meshlens/constants.py`), only to loopback.
  A change that goes against DESIGN.md starts with an issue, and updates it in
  the same PR.
- **`scripts/make_channel_table.py --check`:** the bundled channel-name data in
  `meshlens/data/` must match its sources. Change `channel_names.txt` and run
  `python scripts/make_channel_table.py`, never the generated files by hand.
- **`docs/ATTRIBUTION.md`, `about/about.toml` and the starter's
  `docs/ABOUT.md`:** what leaves the repeater, and third-party licenses.
  Any new destination, data sent, dependency, font or bundled asset is added
  to `ATTRIBUTION.md` and `about/about.toml` in the same PR. `docs/ABOUT.md`
  describes the `about.toml` format.
- **No radio:** Mesh Lens never transmits, so there is no airtime budget to
  respect. Don't add a path that does.
- **User docs** follow the starter's
  [`docs/SITE.md`](https://github.com/texasmesh/openhop-plugin-starter/blob/main/docs/SITE.md):
  write for someone running a repeater. `docs/site.json` lists the pages
  published on openbot.party.
- **Match the code around you:** its naming, structure, error handling and
  test style.

## Tests are required

- Every behaviour change gets a test. A bug fix gets a test that fails
  without the fix: run it before the fix and see it fail.
- Tests run offline and give the same result every time. Fake the network
  and the clock; never call real services or a real radio.
- Never delete, skip, or loosen a test (`xfail`, wider tolerances, weaker
  asserts) to make the suite pass. If a test is wrong, say so and explain.
- Anything that handles the API token or mesh text needs a test showing its
  limit holds (allowlist, caps, redaction).

## Scope

- Change only what the task needs. No drive-by refactors, renames or
  reformatting.
- Don't add dependencies without asking.
- Don't bump the version or edit release sections of `CHANGELOG.md`. Add an
  entry under `## Unreleased` instead.
- New docs pages that should appear on openbot.party go in `docs/site.json`
  (see the plugin starter's `docs/SITE.md` for the rules).
- Don't hand-edit `ui/about.json`. Edit `about/about.toml`, then regenerate:
  `python -m build --wheel`, `python scripts/make_sbom.py dist/*.whl --out
  dist/sbom.cdx.json`, then `python scripts/make_about.py --sbom
  dist/sbom.cdx.json --out ui/about.json`. CI only warns when the committed
  copy is stale; keep it current anyway.

## Data and secrets

- Never commit or print secrets, keys, or real mesh data (node names,
  positions, messages).
- In examples and tests, use the callsign `N0CALL` and made-up node names.

## Pull requests

Fill in the PR template, including the **AI use** section. The person who
opens the PR answers for it, so make the description say what changed, why,
and exactly how it was tested.
