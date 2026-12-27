# ddb in Blood — phase 1

A rewrite (not a line-by-line port) of [Mehuge/ddb](https://github.com/mehuge/ddb)
in the [Blood](https://github.com/anomalyco/blood) language, binary compatible
with the **hash-v5** store format. Phase 1 is the sync local core only:
`backup`, `restore`, `verify`. No server, no auth, no remote.

> Blood is early pre-alpha and its crypto/TLS are unaudited. This is a
> learning project — do not point it at backups you cannot afford to lose
> until it has more mileage, golden test (below) notwithstanding.

## Try it (macOS)

Needs Blood installed (`~/.blood/bin` on PATH) and Clang 16+
(Xcode Command Line Tools).

```sh
cd ddb-blood
blood test
blood check
blood lint
blood run -- backup  /tmp/ddb-dest --source ~/Documents --exclude '*.log'
blood run -- verify  /tmp/ddb-dest
blood run -- restore /tmp/ddb-dest --output /tmp/ddb-out
```

Options: `--set-name NAME` (default `default`), `--when current|STAMP`
(restore/verify), `--exclude PATTERN` / `--include PATTERN` (repeatable,
interleaved in argument order), `--deep-scan`, `--verbose` and
`--terse` (backup only).

Include/exclude patterns follow Node's manual: rules are evaluated in
order, the last matching rule wins, and anything unmatched is included.

| Pattern | Matches |
|---|---|
| `node_modules` | Any file or folder named exactly `node_modules`, any depth |
| `*.log` | `.log` files in the root of the source only |
| `**/*.log` | `.log` files at any depth |
| `dist/` | Any folder named `dist` (a file named `dist` is kept) |
| `src/**` | Everything under `src/` (`src` itself is kept) |
| `**` | Everything |

`*` matches within one path component; `**` as a whole component
matches across components. A pattern matching a folder matches
everything under it. Patterns containing a slash are anchored at the
source root. So `--exclude '**/*.log' --include keep.log` drops logs
everywhere except `keep.log`.

Like Node, an excluded folder is pruned, so a later `--include`
beneath it is never seen — unless `--deep-scan` is given, which scans
excluded folders for subfolders a later rule re-includes (files
sitting directly in an excluded folder are not rescued, as in Node).
Deviations from Node's `filter.js`: it builds a regex, so `?`, `[ ]`,
`+` act as regex syntax there; here they are literal, and `**` inside
a component (`a**b`) behaves like `*`. The manual's any-depth bare
name is followed even though the anchored regex in `filter.js` only
matches it at the root.

`--verbose` lists every directory and file backed up on stdout, with
Node's two-character indicator and the full path:

```
a- /home/user/Documents
a+ /home/user/Documents/notes.txt
a= /home/user/Documents/copy-of-notes.txt
-- /home/user/Documents/unchanged.txt
u+ /home/user/Documents/edited.txt
```

First character: `a` added (not in the previous backup of this set),
`u` updated, `-` unchanged (same size, ctime and mtime as the
previous index). Second character: `+` blob newly stored, `=` blob
already in the store, `-` nothing stored (unchanged files, and
directories always). Excluded and skipped entries are not listed.
A brand-new directory in a later backup shows `--`, not `a-`; that
is Node's behaviour, kept as-is. Node's `c` (unchanged file
re-hashed under `--check-hash`) is not implemented. The indicators
are reporting only: every file is still hashed and its blob
verified, so a missing or corrupt blob for an unchanged file is
rewritten and shows `-+`. `--terse` prints only files whose blob
was newly stored, in the same format, and is overridden by
`--verbose`. The periodic progress line is suppressed under both,
since verbose already lists everything and terse means minimal
output; the start line (stderr) is suppressed under `--terse` only.

Backup prints a start line and a progress line about once a second
(files/folders/bytes/stored/skipped) to stderr, and writes
`backups/<set>.running` from the start, refreshing it as it goes — an
interrupted backup leaves that file (no `STATUS` line) showing how far
it got. Ctrl-C is safe: blobs already stored are deduped on the rerun,
and a corrupt leftover blob is detected and rewritten. A destination
inside the source is skipped rather than backed up into itself.

## hash-v5 format, as verified from the Node source (@ 8e0d770)

Evidence: `lib/hash-filesystem-v5.js`, `lib/backup-log.js`,
`lib/local-backup.js`, `lib/backup-source.js`, `lib/fs.js` in Mehuge/ddb.

- Destination layout: `config.json`, `files.db/`, `backups/`.
- `config.json`: `{"version":1,"fstype":"hash-v5","saved":"<ISO-8601 ms UTC>"}`
  (Node's `JSON.stringify(config, '  ')` ignores the string replacer, so it
  is compact JSON.)
- Blob path: `files.db/aa/bb/<hash[4..]>.<size>` where `aa`/`bb` are the
  first 4 hex digits of the file's SHA-256 (lowercase hex, whole file) and
  `size` is the uncompressed byte count. Variant was originally for hash clashes; dropped as expensive and unnecessary, kept in the index only for backward compatibility (index variant
  field is always `0`).
- Blob body: a plain gzip stream (Node `zlib.createGzip()` defaults).
  Any gzip reader reads it; Blood's `std.compress.gzip` output is likewise
  readable by system `gzip -dc` (verified).
- Instance index: `backups/<setname>.<when>` where `when` is `running`,
  `current` (hard link to newest in Node; a copy here), or a timestamp
  stamp `YYYYMMDDTHHMMSSmmmZ` (ISO with `-`, `:` and `.` removed).
- Index lines (format V2):
  ```
  V2 type mode ctime mtime - size hash variant path
  SOURCE <root as given>
  D uid:gid:mode ctime mtime - 0 - 0 "<relative/path>"
  F uid:gid:mode ctime mtime - size sha256hex 0 "<relative/path>"
  V2 STATUS OK {stats json}
  ```
  Mode is octal including file-type bits (e.g. `100644`, `40755`).
  Times are ISO-8601 UTC with milliseconds. Path is JSON-quoted with `/`
  separators. The root directory entry has path `""`. Stats JSON keys:
  `skipped, folders, files, bytes, backedUp{files,bytes}, took` (ms).

## Compatibility checks actually run

- Blood backup → Blood verify/restore, byte-identical tree (`diff -r`),
  including duplicate content (4 files → 3 blobs), empty file, 100 KB
  random file, directory with a space in its name, excluded `*.log`.
  Second backup stored 0 new blobs.
- Independent fixture: a hash-v5 store built by hand with system
  `gzip` + `sha256sum` and a Node-style index line (`501:20:100644`)
  verifies and restores correctly in Blood.
- Blood-written index parsed by an independent reimplementation of
  Node `BackupLog.parse` logic; Blood blob decompressed by system gzip;
  hash matches `sha256sum`.
- Corrupt blob: `verify` prints `CORRUPT ...` and exits 1.

**Golden test run 2026-12-27:** the cross-implementation suite in
`tests-cross/` (see its README) ran Node ddb and Blood ddb against
each other on Muse's VM. It immediately found a real bug — Node
writes the directory's stat size in `D` index lines and Blood's
parser rejected non-zero directory sizes, so Blood could not read a
Node store. Fixed, with a unit test. Result after the fix: 32
passed, 3 expected failures (known Node divergences: bare-name
excludes anchored at root, no self-heal of missing/truncated
blobs), 0 failed — including Node store → Blood verify/restore and
Blood store → Node verify/restore, basic and large files.

Run it yourself:

```sh
blood build -o ddb
python3 tests-cross/run_cross_tests.py --blood ./ddb --node "node /path/to/ddb/ddb.js"
```

## Known gaps vs Node ddb

- Whole files are read into memory (no streaming yet); very large files
  will be slow/memory-heavy. Streaming hash+gzip is phase 2.
- uid/gid written empty (`::100644`, as Node does on Windows) — Blood's
  `Stat` does not expose them. Node's parser accepts this.
- Restore does not restore mode/mtime/ownership, and does not skip
  unchanged files. Node does both.
- No incremental shortcut: every file is hashed every backup (Node reuses
  the last index when mtime/ctime/size are unchanged).
- Symlinks and special files are skipped (counted), as in Node.
- No `list`/`clean`/`rm`/`cat`, no hash-v3/v4, no server/auth/remote.
- `current` is a copy of the newest index, not a hard link.
- Sizes are written in full; Node's `size|0` truncates above 2 GiB in the
  index (a Node bug this rewrite does not reproduce).

## Layout

- `main.blood` — CLI parsing and dispatch
- `backup.blood` — tree walk, index writing
- `restore.blood` — restore and verify
- `store.blood` — hash-v5 blob paths, config, gzip blob IO
- `index.blood` — V2 index entry format/parse
- `filter.blood` — include/exclude glob rules
- `util.blood` — hex, octal, ISO timestamps, path helpers

SHA-256 is `std.crypto.sha256`; gzip is `std.compress.gzip`. Both are in
Blood's std — nothing had to be implemented or faked. Note the pre-alpha
unaudited-crypto warning above applies to `std.crypto`.
