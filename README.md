# ddb in Blood — phase 1

A rewrite (not a line-by-line port) of [Mehuge/ddb](https://github.com/mehuge/ddb)
in the [Blood](https://github.com/anomalyco/blood) language, binary compatible
with the **hash-v5** store format. Phase 1 is the sync local core only:
`backup`, `restore`, `verify`. No server, no auth, no remote.

> Blood is early pre-alpha and its crypto/TLS are unaudited. This is a
> learning project — do not point it at backups you cannot afford to lose
> until the golden test against Node ddb (below) has been run.

## Try it (macOS)

Needs Blood installed (`~/.blood/bin` on PATH) and Clang 16+
(Xcode Command Line Tools).

```sh
cd ddb-blood
blood test
blood check
blood lint
blood run -- backup  --from ~/Documents --to /tmp/ddb-dest --exclude '*.log'
blood run -- verify  --to /tmp/ddb-dest
blood run -- restore --to /tmp/ddb-dest --output /tmp/ddb-out
```

Options: `--set-name NAME` (default `default`), `--when current|STAMP`
(restore/verify), `--exclude PATTERN` (repeatable; exact path, directory
prefix, `*.ext`, single-`*` wildcard — a subset of Node's filter). A bare
name with no slash or star, e.g. `--exclude .git`, matches that name at
any depth, so every repo's `.git` under the source is pruned.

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

**Not run:** the true golden test (Node ddb creates a store, Blood reads
it, and vice versa). The cloned Node repo was flagged by an execution-risk
check in this environment, so it was read as text only and never executed.
That test still needs running — on a Mac it is two commands each way.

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
- Exclude patterns are a subset of Node's glob filter (no `**` semantics).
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
- `util.blood` — hex, octal, ISO timestamps, exclude matching

SHA-256 is `std.crypto.sha256`; gzip is `std.compress.gzip`. Both are in
Blood's std — nothing had to be implemented or faked. Note the pre-alpha
unaudited-crypto warning above applies to `std.crypto`.
