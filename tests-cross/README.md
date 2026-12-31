# Cross-implementation tests: Node ddb vs Blood ddb

One Python script, no dependencies, runs the same backup / restore /
verify scenarios against the Node version, the Blood version, and —
the point — across them: a store written by one must verify and
restore with the other, because both speak hash-v5.

## Run it

```sh
# Both implementations, including the golden cross cases
python3 tests-cross/run_cross_tests.py \
    --blood ./ddb \
    --node "node /path/to/ddb/ddb.js"

# One implementation only (golden cases are skipped, with a note)
python3 tests-cross/run_cross_tests.py --blood ./ddb
```

Windows:

```powershell
py tests-cross\run_cross_tests.py --blood .\ddb.exe --node "node C:\dev\ddb\ddb.js"
```

On at least one Windows machine the `node ...\ddb.js` form does not
work; pointing `--node` at the Bun-bundled ddb executable does
(example path):

```powershell
py tests-cross\run_cross_tests.py --blood .\ddb.exe --node C:\dev\ddb\ddb.exe
```

The Node version needs its npm dependencies installed (`npm install`
in the ddb checkout) or a built executable. Tree comparison (file
lists, sizes, SHA-256) is done in the script, so no `diff` needed.
`--only TEXT` filters cases, `--keep` keeps the temp working
directory, `--list` lists cases. Exit code 0 means everything passed;
known Node divergences (XFAIL) and skips don't count —
they are cases asserting the correct behaviour that Node ddb is
known not to do yet, counted separately from real failures.

## Cases

Per implementation: basic backup/verify/restore (empty file/dir,
nested dirs, spaces and unicode in names), large files (3 MB random +
~4 MB compressible), dedup and second-backup-stores-nothing,
excludes/includes (`**/*.log`, include override, gitignore-style
anchoring: bare names any depth, slash patterns root-anchored), verbose `a+`/`a=`/`u+`/`--` indicators, incremental reuse and
`--check-hash` (`--`/`c=`/`u=`/`u+`), restore mode/mtime (files and
directories), restore skip-unchanged/heal-changed, restore
`--force` over the source (and refusal without it), restore
filtering, list sets/instances/files, list and verify `--when`
current across sets, cat (exact, binary, multiple paths, missing
path, blob with garbage appended after its gzip data), backing up
a new file identical to a corrupt blob's content heals that blob,
whole-store fsck (orphaned/missing/damaged), clean (orphans
deleted under `--yes`, dry-run deletes nothing, corrupt index
refused), rm (entries removed from all instances, `--when
current` edits the newest instance, index mtimes stay at their
stamps, blobs left for clean),
modified/added/removed between backups, multiple sets and
`--when` instances, corrupt blob detection, missing blob detection,
rerun self-heals missing and truncated blobs, kill-mid-backup then
rerun, hand-restore a blob with gzip, index human-readability.

Cross: **golden** backup/verify/restore both directions (basic and
large), and merging two destinations by copying `files.db` +
`backups` (each implementation writes one store, both read the
merged result).

## Known divergences (XFAIL)

Encoded in `KNOWN_DIVERGENCES` in the script; a pass there prints
XPASS as a prompt to remove the entry.

Resolved 2026-12-31: glob anchoring is gitignore-style in both
implementations — a pattern with no slash (trailing slash does not
count) matches at any depth, a pattern with a slash elsewhere is
root-anchored, matching is by whole component. This supersedes the
2026-12-27 root-only ruling.
- **Node, self-heal missing blob:** the unchanged-file shortcut
  trusts the previous index and never checks the blob exists, so a
  deleted blob is not rewritten on rerun. Blood reuses the hash
  too, but stats that the blob exists and rewrites it if missing.
- **Node, self-heal truncated blob / abort:** a corrupt-but-present
  blob survives a plain rerun in both implementations (reuse does
  not read it), and even `--check-hash` does not heal it in Node,
  which trusts its previous index and never rewrites the blob.
  Blood checks the existing blob under `--check-hash`, rewrites
  it, and heals. The kill-based case is timing-dependent (XPASS
  when the kill lands harmlessly).
- **Node, directory mtimes:** Node sets directory mode only when
  creating the directory and never restores directory mtimes.
  Blood applies directory mode and mtime after the children,
  deepest first.
- **Node verify exit code:** verify prints `ERROR ...` / Damaged /
  Missing counts but exits 0. The suite treats the report as
  detection; Blood exits 1.
- **Node, `--when` without `--set-name`:** verify silently ignores
  `--when` and fscks the whole store; list stops after the first
  set with a matching instance. Blood covers every set's matching
  instance for both, and errors when none match.
- **Node, cat multiple paths:** every file's pipe starts
  concurrently, so output order is not guaranteed. Blood streams
  in argument order, and errors cleanly on a path not in the
  index where Node crashes.
- **Node, clean `--dry-run`:** the options are dropped between
  cmd-clean and the local clean implementation, so `--dry-run`
  deletes orphans immediately, stray non-blob files included
  (its `keyFromFile` invents a key for any file name). Blood
  previews by default, deletes only under `--yes`, and reports
  non-blob files without touching them. Node's clean also
  ignores a garbage index line and deletes against a reference
  set it could not fully read; Blood refuses.
- **Node, rm `--when current`:** rewrites only the `.current`
  log, leaving every timestamped instance still holding the
  entry. Blood edits the newest timestamped instance and
  refreshes `current` from it.
- **Node, appended-garbage blob:** cat of a blob with plain text
  appended after its gzip data crashes Node (ReferenceError in
  `lib/fs.js`, no output) instead of reporting CORRUPT, and
  backing up a new file with identical content does not heal it —
  Node trusts that a blob file exists under a hash and never
  checks its content when storing. Blood reports CORRUPT with a
  non-zero exit, and storing identical content rewrites the
  damaged blob (temp file renamed over the existing blob).

## First run findings (2026-12-27, Muse's VM)

Node ddb ran here after `npm install` in a copy of the checkout.
The golden test immediately found a real Blood bug: Node writes the
directory's stat size in `D` index lines, and Blood's parser
rejected any non-zero directory size, so Blood could not read a
Node store at all. Fixed (accept and ignore, like Node's own
parser), with a unit test. After the fix: 32 passed, 3 expected
failures (the Node divergences above), 0 failed, including golden
cross-compatibility both directions.
