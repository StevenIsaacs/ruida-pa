# AGENTS.md — ruida-pa

## Project at a glance

A tool that decodes binary UDP packets captured from Ruida CNC/laser controllers. Entry point: `ruida_pa/rpa.py` (run with `python -m ruida_pa.rpa`).

## Commands

```
python -m ruida_pa.rpa capture.log     # Decode a tshark log file
./capture <ip> <file> [--tcp|--rpc]    # Capture tshark/TCP/RPC log
./capture.ps1 -if <if> -ip <IP> -out <file> [-Protocol tcp|rpc]  # PowerShell capture
./decode <file>                        # Produces <file>.txt, -vrb.txt, .rds, -plot.html
./link <type> <case> <app>             # Symlink a test case into discovery/
./bump <new-version>                   # Automate version bump (same-length versions)
./round-trip <file>                    # Round-trip verify .rd files (output to tmp/)
```

- `./decode` requires an active venv (checks `$VIRTUAL_ENV`; inside the docker container it prefers `.ocd-venv/`, otherwise `.venv/` or `.venv-bokeh/`). Create one from `requirements.txt` if needed.
- `requirements.txt`: `bokeh`, `pyserial`, `textual`, `rpyc`, `pyyaml`.

## Architecture

| Path | Role |
|------|------|
| `ruida_pa/rpa.py` | CLI entry — arg parsing, opens input, runs analyzer |
| `ruida_pa/rpalib/` | Output emission, line parsing, plotting UI (Bokeh) |
| `ruida_pa/protocols/ruida/` | Protocol state machine, parser, command tables, checksum logic |
| `ruida_pa/rpascript/gluescript.py` | High-level job scripting (GlueScript class, composed by RdDriver) |
| `ruida_pa/ruidadriver/` | Controller driver (RdDriver), transport, status |
| `discovery/` | Git submodule — test cases (`tc/`), problems (`prb/`), captured logs |

All Python modules live under the single `ruida_pa` namespace (issue #14); always import `ruida_pa.*`.

Only the Ruida protocol is implemented. A new protocol means a parallel `ruida_pa/protocols/<name>/` directory with its own analyzer.

## Workflow

1. Capture traffic with `./capture` → `.log`
2. Decode with `./decode` → `.txt`, `-vrb.txt`, `.rds`, `-plot.html`
3. Investigate unknown commands/parameters marked `TBD`

`./link` symlinks `discovery/selected.*` to a test case. Apps: `mk` (MeerK40t), `lb` (LightBurn), `rdw` (RDWorks).

## Key conventions

- Protocol command tables (MT memory, CT command) are defined ONLY in `ruida_pa/protocols/ruida/ruida_protocol.py`.

### Mnemonic verification

- A mnemonic is "verified" only when byte-level semantics are confirmed (LightBurn captures, ruida-laser source, or manual probing).
- Verified mnemonics are marked by appending `# Verified <source>` to the END of the declaration line, e.g. `0x04: ("MEM_IO_ENABLE", TBDU35),  # Verified LightBurn`.
- ALL mnemonics start UNVERIFIED (no trailing comment). Never add the marker preemptively.
- When verified, add the comment AND update the verified list in `.vscode/extensions/local.gluescript-rpascript/syntaxes/rpascript.tmLanguage.json` (`verified` rule) so it renders green in `.rds` files.

### Scripting and TUI

- Parameter decoder tuples: `(format_string, decoder_fn, raw_type)` — e.g. `('X={}mm', dim, 'int_35')`.
- Checksum is a running sum of engrave/cut command bytes; excludes memory and jog commands. Known ~220-byte discrepancy with LightBurn captures.
- `discovery/` is a separate git repo (submodule). Commit test-case changes there, not in the parent.
- `/gluescript` TUI command (see docs/guides/gluescript-guide.md). Subcommands: `new`, `show`, `stage`, `run`, `save`, `load`, `edit`, `list`.
- `save`/`load` persist gluescript to `.cglu` files (`.gs` deliberately unused). Jog (`jog_*`, incl. `jog_set_*`), homing (`home`, `home_z`, `home_u`), and job-control (`pause`, `resume`, `stop_job`, `reset`) are live-only — never persisted to or replayed from `.cglu`.

## Tests

Unit tests exist in `test/` (pytest style), but pytest is not a declared dependency. Release/build CI exists via `.github/workflows/release.yml` (CLI + import checks); no test CI, and no configured formatter, linter, or type checker. Verify changes manually by running `rpa` against capture logs in `discovery/`.

## Dev tips

- README recommends VSCode (or forks VSCodium/Antigravity) for stepping through code alongside plots.
- Python in `.ocd-venv` (agent/dev venv, used inside the docker container); `.venv` is the user's venv outside the container — never modify it. PEP8 expected. `.vscode/launch.json` for debugging.
- `--plot-moves` opens a Bokeh server showing interactive head moves with power/speed popups, context menus, filtering.
- Ignored: see `.gitignore` (authoritative list).
- Temporary files only in `tmp/` (purged regularly). Do NOT use `/tmp`.
- Never instrument code with debug log messages. Use VSCode "Add Logpoint..." for debug messages; inform the user to add a logpoint if needed.
- Test output files go in `tmp/`, named `<base>-<run>.<ext>` (`<run>` = two-digit sequential number, incremented per run). Extensions: `.log` (tshark capture), `.txt` (decode), `.rds` (Ruida Script), `.cglu` (GlueScript), `.tshark` (generated tshark log; round-trip packet sequence/content must match input, timestamps may vary). Round-trip also produces `<base>-<run>-rt.txt`.
- `commit.txt` (gitignored, project root): written only when the user requests it. Short change summary lines, one per issue, prefixed `version:`, `feature:`, `enhancement:`, or `fix:`. Change details go to the testing log.
- Testing logs in `docs/logs`. Historical logs are named `v<version>-testing.md`; new logs use `docs/logs/<branch>-dev.md` (branch name with `/` replaced by `-`). Each has Problem/Solution/Verification sections (bullet lists within each). Updated when `commit.txt` is written.
- Bump the version ONLY when prompted. Current version is unreleased.