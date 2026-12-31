# ddb in Blood — phases 1–6

A rewrite (not a line-by-line port) of [Mehuge/ddb](https://github.com/mehuge/ddb)
— the original ddb, written in Node.js ("Node ddb" below) — in the
[Blood](https://github.com/anomalyco/blood) language, binary compatible
with the **hash-v5** store format. `backup`, `restore`, `verify`,
`list`, `cat`, `clean`, `rm` and `server`, all streaming
(phase 2), with incremental reuse of unchanged files (phase 3),
restore fidelity — mode, mtime, skip-unchanged, `--force`
(phase 4), ownership recorded and restored on Linux/macOS
(extra phase), read-only inspection — list
sets/instances/files, cat a file out of a backup, whole-store
fsck — the destructive half, `clean`/`rm`, previewing by
default and deleting only under `--yes` (phase 5), and
server/remote over HTTP (phase 6, below).

> Blood is early pre-alpha and its crypto/TLS are unaudited. This is a
> learning project — do not point it at backups you cannot afford to lose
> until it has more mileage, golden test (below) notwithstanding.

## Try it (macOS)

Needs Blood 0.0.28 installed (`~/.blood/bin` on PATH) and Clang 16+
(Xcode Command Line Tools).

```sh
cd ddb-blood
blood test
blood check
blood lint
blood run -- backup  /tmp/ddb-dest --source ~/Documents --exclude '*.log'
blood run -- list    /tmp/ddb-dest
blood run -- verify  /tmp/ddb-dest
blood run -- restore /tmp/ddb-dest --output /tmp/ddb-out
```

Multiple sources in one backup set, as in Node ddb: repeat
`--source`. `--exclude`/`--include` after a `--source` apply to
that source only; before any `--source` they apply to every
source (global rules first, then the source's own, so a
per-source rule wins). The index holds one `SOURCE` section per
source, paths relative to that section's root, stats combined;
identical content across sources is stored once. Restore with
`--output` merges every section under that directory, as Node
does; `--force` restores each section to its own source root.
`--comment TEXT` attaches a comment to the instance, written as
a `# TEXT` line after the index header (single line only).

`backup --verify` verifies the instance after backing up;
`--compare` implies it and also compares every file against
its original (hash against the index entry), as does
`verify --compare`; `verify --compare-with DIR` compares
against that folder instead of the SOURCE roots (a restored
copy, say) and implies `--compare`. A changed original reports
CHANGED, a missing one DELETED, both non-zero exit, in Node's
wording. `--compare` needs a named instance and a local
destination: Node silently ignores it in a whole-store fsck
and remotely, this refuses loudly instead. Node's `--fast`
is deliberately dropped, not accepted: hash-v5 blobs are
content-addressed and an existing blob is checked before it
is trusted either way, so the flag would change nothing.

Options: `--set-name NAME`, `--when current|STAMP`
(restore/verify/list/cat/rm), `--exclude PATTERN` /
`--include PATTERN` (repeatable, interleaved in argument order;
backup, restore and list), `--deep-scan`, `--check-hash`,
`--force` (restore, below), `--dry-run` / `--yes` (clean/rm,
below), `--verbose` and `--terse` (backup only; `--verbose` also
works on verify/restore, below). Which set/instance a command
acts on when the flags are omitted differs by command — see
verify and rm below; backup, restore and cat default to set
`default`, instance `current`, and list defaults to every set.
Aliases `--setname`, `--instance STAMP`, `--current` and
`--verify-and-compare` work as in Node.

`--subdir DIR` (repeatable) backs up only that sub-directory of
a source, paths still relative to the source root; placement
follows the filter rule (after a `--source` it is that source's,
before any `--source` it applies to every source). A `--subdir` escaping
its source (`../`) is refused. `list --since DATE` shows only
instances at/after the date (partial dates pad out as Node's
do, so `2024-08-01` is that midnight UTC); `list --sources`
prints SOURCE roots instead of files, or under each summary
line without `--when`. `--userid ID` scopes local
list/verify/restore/cat/rm to a server user's
`backups/<userid>/` indexes. `backup --clean` cleans orphaned
blobs before backing up, previewing unless `--yes`;
`backup --no-backup --verify`/`--compare` checks the existing
instance without writing a new one. `--older-than` is refused:
it was never implemented in Node either, and is removed there.

`backup` reads `.ddb.json` in the current directory when
present, or the file named by `backup --config FILE`: the same
format as Node ddb (`destination`, `setname`, `sources`
[{`src`, `subdirs`, `filters`}], `source` fallback, global
`subdirs`/`filters`; filter strings signed `-pattern` /
`+pattern`). Flags override it — destination/set-name replace,
`--source` replaces the configured sources, global rules add.
A missing explicit file or invalid config refuses loudly.
`server --config FILE` is a different file for a different job:
JSON (`destination`, `port`, `bind`, `https`, `cert`,
`tlsCert`, `tlsKey`) configuring the server, flags overriding.
Node has no server config file; its manual used to claim one.
Node's server spellings work too: `--https` loads
`key.pem`/`cert.pem`, `--cert PREFIX` loads
`<prefix>key.pem`/`<prefix>cert.pem` and implies https, a port
ending in 443 implies https, and `--http` is plain (refused
alongside `--cert`/`--tls-cert` rather than silently serving
plain). `--tls-cert`/`--tls-key` name the files directly.

Include/exclude patterns follow Node ddb's `filter.js` with
gitignore-style anchoring (ruled 2026-12-31; both implementations
agree): rules are evaluated in order, the last matching rule wins,
and anything unmatched is included. Exclude and include work the
same way. A pattern with no slash in it matches at any depth, root
included; a trailing slash does not count, it just means "folders
only". A pattern with a slash anywhere else, or a leading `/` or
`./`, is anchored at the source root.

| Pattern | Matches |
|---|---|
| `node_modules` | That file or folder at any depth, plus its contents |
| `**/node_modules` | The same, spelled out |
| `*.log` | `.log` files at any depth |
| `dist/` | Contents of any `dist` folder (`dist` itself is kept) |
| `src/*.log` | `.log` files directly in root `src/` only |
| `/dist` | Root `dist` only, plus its contents |
| `src/**` | Everything under `src/` (`src` itself is kept) |
| `**` | Everything |

`*` matches within one path component; `**` as a whole component
matches across components. A pattern matching a folder matches
everything under it. Matching is by whole component, so
`--exclude .git` excludes nested repository folders as well as the
root one, but never `.gitignore`; likewise `--exclude '*.log'
--include keep.log` drops logs everywhere except any `keep.log`
(quote patterns so the shell does not expand them; `**\.git` also
works). Only `*` is a wildcard: `?`, `[ ]`, `+` are literal, and
`**` inside a component (`a**b`) behaves like `*`.

Like Node ddb, an excluded folder is pruned, so a later `--include`
beneath it is never seen — unless `--deep-scan` is given, which scans
excluded folders for subfolders a later rule re-includes (files
sitting directly in an excluded folder are not rescued, as in Node ddb).

`--verbose` lists every directory and file backed up on stdout, with
Node ddb's two-character indicator and the full path:

```
a- /home/user/Documents
a+ /home/user/Documents/notes.txt
a= /home/user/Documents/copy-of-notes.txt
-- /home/user/Documents/unchanged.txt
c= /home/user/Documents/rehashed.txt
u+ /home/user/Documents/edited.txt
```

First character: `a` added (not in the previous backup of this set),
`u` updated, `-` unchanged (same size, ctime and mtime as the
previous index, and not modified after that backup), `c` unchanged
but re-hashed because `--check-hash` was given. Second character:
`+` blob newly stored, `=` blob already in the store, `-` nothing
stored (reused files, and directories always). Excluded and skipped
entries are not listed. A brand-new directory in a later backup
shows `--`, not `a-`; that is Node ddb's behaviour, kept as-is.

Unchanged files are not read at all: their hash is reused from the
previous index, as in Node ddb. One deliberate improvement on Node
ddb, which trusts the index blindly and so never notices a missing
blob: the blob's existence is still checked with a cheap stat, and
a missing blob is rewritten on an ordinary rerun, showing `-+`.
A corrupt-but-present blob is not read on the reuse path, so only
`--check-hash` (which re-hashes everything and checks each existing
blob, rewriting any that are corrupt or missing, showing `c+`) or
`verify` catches that. `--terse` prints only files whose blob
was newly stored, in the same format, and is overridden by
`--verbose`. The periodic progress line is suppressed under both,
since verbose already lists everything and terse means minimal
output; the start line (stderr) is suppressed under `--terse` only.

`verify --verbose` lists each file checked on stdout, as Node ddb does:
a `SOURCE <root>` line, then `OK <hash> <variant> <size> <path>` per
file (problems print `MISSING`/`CORRUPT` in the same shape, on stderr,
and verify still exits non-zero). `restore --verbose` prints each
directory and file path as it is restored, also as Node ddb does.

Which instances `verify` checks depends on which flags are given —
absent is not the same as given-the-default:

| Invocation | Checks |
|---|---|
| `verify DEST` | Whole store (fsck, below) |
| `verify DEST --set-name foo` | foo's current instance |
| `verify DEST --set-name foo --when STAMP` | foo at that instance |
| `verify DEST --when current` | Every set's current instance |
| `verify DEST --when STAMP` | Every set with an instance at that stamp |

The last two rows are a deliberate difference from Node ddb, which
branches on setname alone and silently ignores `--when` without
it, fscking the whole store instead. A `--when` no set matches is
an error (exit 1), not silent success. Multi-set verify labels
each section `Backup Set: <name> (<when>)`. Note the behaviour
change from earlier phases: bare `verify DEST` used to check the
default set's current instance and now fscks the whole store, as
Node ddb does.

The fsck inflates and hash-checks every blob a timestamped index
references (once, however many indexes reference it), reports
blobs no index references as `ORPHANED <hash>.0.<size>`, absent
ones as `MISSING`, corrupt ones as `DAMAGED`, and ends with Node
ddb's totals line: `Total N Verified N Orphaned N Damaged N
Missing N`. Orphaned alone exits 0 (pruning them is `clean`'s
job, below); damaged or missing exits 1, where Node ddb
exits 0. A `running` index refuses the fsck rather than racing a
backup in progress, as in Node ddb. Files under `files.db` that
are not well-formed blob paths (leftover temp files) report as
orphaned by their relative path.

`list DEST` prints one summary line per timestamped instance,
grouped under `Backup Set: <name>` headers, in Node ddb's format:
`<instance time> <files> files <MB> MB took <seconds> seconds`,
from the index stats. `--set-name` restricts to one set (no
header). `list DEST --when current|STAMP` lists that instance's
files instead — `<mtime> <uid>:<gid> <mode> <size> <path>`, owners
not recorded printing as `-:-` — honouring
`--exclude`/`--include`; with no `--set-name` it lists every
set's matching instance (Node ddb stops after the first set).
No matching instance, or a `--set-name` that does not exist, is
an error (exit 1).

`cat DEST [--set-name NAME] [--when current|STAMP] PATH...`
streams exact index paths to stdout in argument order,
binary-safe, hash-checked while streaming. A path not in the
index, a directory path, a missing blob and a corrupt blob are
all clean errors with exit 1 (Node ddb crashes on a missing path,
and starts multiple paths' pipes concurrently so their output
order is not guaranteed). For a corrupt blob the bytes have
already streamed past when the hash check fails, so the exit
code is the signal not to trust them.

`clean DEST` deletes blobs no timestamped index references, and
`rm DEST PATH...` removes entries from indexes. Both are the
only destructive operations in the tool, and both **preview by
default**: they print `WOULD REMOVE ...` lines and a dry-run
summary, and delete only under `--yes` (`--dry-run` spells the
preview explicitly, for scripts; `--yes --dry-run` together is
an error). Node ddb originally deleted immediately and silently
ignored `--dry-run`; it adopted the same preview default on
2026-12-31. There is no
per-entry prompt mode; the preview is the check and `--yes` is
the commitment. Both refuse while a `running` index exists,
rather than pruning against an incomplete reference set or
racing a backup.

`clean` takes its reference set from every timestamped index
(`current` is a copy of the newest instance, so it adds
nothing). A corrupt index refuses the whole clean — guessing at
references is how live blobs get deleted. Only well-formed orphan
blobs are deleted, with their now-empty `aa/bb` directories
pruned; files under `files.db` that are not well-formed blob
paths (leftover temp files, strays) are reported `KEEP ...`
and left alone. Deleting prints Node ddb's
`REMOVE <hash>.0.<size>` lines and `Cleaned N orphaned hashes`.

`rm` patterns are the include/exclude language: an exact path
selects itself, a folder selects itself and its contents,
`**/*.log` selects logs at any depth; the root entry is never
removed. Which instances are edited follows the flags: neither
flag means every timestamped instance of every set (pruning a
path from history is the usual reason), `--set-name` alone
every instance of that set, `--when STAMP` alone every set's
instance at that stamp, `--when current` the newest instance of
each set, and `--when all` is Node ddb's spelling of no
`--when`. `current` itself is never edited directly — it is
refreshed from the newest instance after a rewrite that touched
it.
Everything is planned before anything is written: a corrupt
index, or a pattern matching nothing in any selected instance
(a likely typo), refuses the whole rm with exit 1. Rewritten
indexes go to a temporary file renamed over the original, so
there is no window with no index; the original
mode is preserved, stats are recalculated from the surviving
entries (files, bytes and folders), and an index emptied by rm is kept with zero counts
rather than deleting the instance. `rm` edits indexes only —
blobs it orphans are left for `clean`, so the two steps preview
separately.

Index file mtimes are the timestamp in their file name, exactly:
backup sets the stamped index and `current` to the instance
stamp, and an rm rewrite (and the `current` refresh) restores
the same mtime instead of drifting to now, so `ls` by date
sorts instances in backup order.

Restore puts back each file's recorded mode and mtime (atime is set
to now), as Node ddb's chstat does, and directory mode and mtime
too, applied after the children, deepest first, so writing children
does not bump a parent directory's mtime — Node ddb never restores
directory times. Directory modes gain owner execute (`mode|0o100`,
as Node ddb's mkdir does) so a restored directory is always
enterable. Ownership is recorded and restored on Linux/macOS:
backup writes each entry's real uid/gid into the index (Node ddb's
format, decimal, no padding), and restore chowns files and
directories back — only when an owner is recorded and differs from
who owns the target now, and before mode is set, because chown
clears setuid/setgid bits. On Windows uid/gid are written empty
(`::100644`, as Node ddb does there) and ownership is skipped;
indexes with no recorded owner restore as before. Ownership, mode
and times are best-effort in the Node sense — a permission failure
(chown usually only succeeds as root, or within limits for your
own files) is reported on stderr and the restore carries on, since
the content is already in place. Note the trust implication of
restoring as root: the index chooses who owns the restored files,
so only restore indexes you trust with that power. On Windows,
file mode restore is only the read-only attribute (that is what Blood's
`std.sys.set_file_mode` maps the write bits to there) and directory
mode is skipped — Windows has no directory permission bits, and
opening a directory to set them fails there. Times still apply to
files and directories alike.

A file already at the restore target with the same size is hashed
in full, as Node ddb does; same hash means it is reported
`<path> not changed` (always, not only under `--verbose`, as in
Node ddb), its content is left alone, and only ownership, mode and mtime are
fixed up. So re-restoring over an up-to-date tree rewrites nothing,
at the cost of hashing every existing file; a fresh restore hashes
nothing. A changed file is rewritten via the temporary-file rename,
and files not in the index are never touched.

Restore without `--output` writes over the SOURCE root recorded in
the index and is refused without `--force` ("cowardly refusing to
restore backup over source, use either --output or --force", exit
1), as in Node ddb. With `--output` given, `--force` is irrelevant.
An index with no SOURCE root and no `--output` is refused as
corrupt. Restore honours `--exclude`/`--include` with the same
pattern rules as backup, last matching rule wins.

Backup prints a start line and a progress line about once a second
(files/folders/bytes/stored/skipped) to stderr, and writes
`backups/<set>.running` from the start, refreshing it as it goes — an
interrupted backup leaves that file (no `STATUS` line) showing how far
it got. Ctrl-C is safe: blobs already stored are deduped on the rerun,
and a corrupt leftover blob is detected and rewritten. A destination
inside the source is skipped rather than backed up into itself.

## hash-v5 format, as verified from the Node ddb source (@ 8e0d770)

Evidence: `lib/hash-filesystem-v5.js`, `lib/backup-log.js`,
`lib/local-backup.js`, `lib/backup-source.js`, `lib/fs.js` in Mehuge/ddb.

- Destination layout: `config.json`, `files.db/`, `backups/`.
- `config.json`: `{"version":1,"fstype":"hash-v5","saved":"<ISO-8601 ms UTC>"}`
  (`JSON.stringify(config, '  ')` in the original ignores the string
  replacer, so it is compact JSON.) Stores created here add `"chunkSize":1048576` — the
  streaming chunk size in bytes, editable per destination (1024 to
  64 MiB; absent means the 1 MiB default). Node ddb only checks `fstype`
  and preserves unknown fields when it rewrites the config, verified
  by backing up into a Blood-created store with Node ddb and back.
- Blob path: `files.db/aa/bb/<hash[4..]>.<size>` where `aa`/`bb` are the
  first 4 hex digits of the file's SHA-256 (lowercase hex, whole file) and
  `size` is the uncompressed byte count. Variant was originally for hash clashes; dropped as expensive and unnecessary, kept in the index only for backward compatibility (index variant
  field is always `0`).
- Blob body: a plain gzip stream (Node `zlib.createGzip()` defaults).
  Any gzip reader reads it; Blood's `std.compress.gzip` output is likewise
  readable by system `gzip -dc` (verified). Since phase 2, a blob over
  one chunk is several gzip members concatenated, one per chunk —
  still one valid gzip stream (RFC 1952), read happily by Node's zlib,
  system gzip and Blood's decoder, at about 0.1% of blob size.
- Instance index: `backups/<setname>.<when>` where `when` is `running`,
  `current` (hard link to newest in Node ddb; a copy here), or a timestamp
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
  separators. The root directory entry has path `""`. The SOURCE root
  is plain text, except a root containing a newline/CR (or starting
  with a quote) is JSON-quoted like entry paths, so the line-based
  format survives it; both implementations write and read that
  encoding, and normal roots stay byte-identical to older indexes.
  Stats JSON keys:
  `skipped, folders, files, bytes, backedUp{files,bytes}, took` (ms).

## Compatibility checks actually run

- Blood backup → Blood verify/restore, byte-identical tree (`diff -r`),
  including duplicate content (4 files → 3 blobs), empty file, 100 KB
  random file, directory with a space in its name, excluded `*.log`.
  Second backup stored 0 new blobs.
- Independent fixture: a hash-v5 store built by hand with system
  `gzip` + `sha256sum` and a Node ddb-style index line (`501:20:100644`)
  verifies and restores correctly in Blood.
- Blood-written index parsed by an independent reimplementation of
  Node ddb's `BackupLog.parse` logic; Blood blob decompressed by system gzip;
  hash matches `sha256sum`.
- Corrupt blob: `verify` prints `CORRUPT ...` and exits 1.

**Golden test run 2026-12-27:** the cross-implementation suite in
`tests-cross/` (see its README) ran Node ddb and Blood ddb against
each other on Muse's VM. It immediately found a real bug — Node ddb
writes the directory's stat size in `D` index lines and Blood's
parser rejected non-zero directory sizes, so Blood could not read a
Node ddb store. Fixed, with a unit test. Result after the fix: 32
passed, 3 known Node divergences (no self-heal
of missing/truncated blobs), 0 failed — including Node ddb store →
Blood verify/restore and Blood store → Node ddb verify/restore,
basic and large files.

Run it yourself:

```sh
blood build -o ddb
python3 tests-cross/run_cross_tests.py --blood ./ddb --node "node /path/to/ddb/ddb.js"
```

(On Windows, if the `node ...\ddb.js` form does not work, point
`--node` at the Bun-bundled ddb executable instead — see
tests-cross/README.md.)

## Known gaps vs Node ddb

- None in the CLI surface as of 2026-12-31: `--subdir`,
  `list --since`/`--sources`, the flag aliases, `--userid`,
  `server --config`, `--cert`/`--https`/`--http` and backup
  `--clean`/`--no-backup` all work (cross-tested). Deliberately
  not carried over: `--fstype` (hash-v5 only, never v3/v4),
  `--fast` (above), and `--older-than` (never implemented;
  refused loudly in both).
- Symlinks and special files are skipped (counted), as in Node ddb.
- TLS is 1.3 only (Blood's tls packages); a peer offering
  only TLS 1.2 is refused. See phase 6 below.
  No hash-v3/v4 (never).
- `current` is a copy of the newest index, not a hard link.
- Sizes are written in full; Node ddb's `size|0` truncates above 2 GiB in the
  index (a Node ddb bug this rewrite does not reproduce).

## Roadmap

Phase 1 (done): local `backup`/`restore`/`verify`, hash-v5 compatible,
cross-tested against Node ddb in both directions. Foundations first,
destructive commands last; every phase ends with the cross-implementation
suite still passing.

### Phase 2 — streaming + atomic blobs (done 2026-12-28)

Files are hashed first, streaming with incremental SHA-256; the blob
is deflated only if the store does not already have good content
under that hash, so duplicates and unchanged files cost a hash and
nothing more. Blood's std has no streaming gzip encoder, so deflate
works in chunks (1 MiB by default, `chunkSize` in config.json): each
chunk becomes its own gzip member and the members are concatenated
into a temporary blob, renamed into place when complete. An
interrupted backup leaves at most a temp file, never a truncated
blob under a real hash name (the Node ddb bug the cross-tests found).
The source is hashed again while deflating, so a file that changes
mid-backup fails the backup instead of storing content that does not
match its hash. Restore and verify stream through the gzip decoder
the same way; restore writes to a temporary file beside the target
and renames only once the hash checks out, so a corrupt blob leaves
no partial file behind.

Measured on the VM: backing up a 60 MiB file peaked at about 11 MiB
of memory. Cross-suite after the change: 35 passed, 2 expected
failures (known Node ddb divergences), 0 failed, including 3 MiB files
crossing in both directions.

### Phase 3 — incremental reuse + `--check-hash` (done 2026-12-29)

Unchanged files are no longer re-hashed: when size, mtime and ctime
all match the previous index entry (and the file was not modified
after that backup), the previous hash is reused without reading the
file, as Node ddb does, with Node ddb's `-`/`c` verbose indicators
and `--check-hash` to force re-hashing everything. Reused files
count in the stats' files/bytes but not in backedUp, as in Node ddb.
One deliberate improvement on Node ddb: it trusts the index blindly,
which is why it never self-heals a missing blob. Here the hash is
reused but the blob's existence is still cheaply stat-checked, and
a missing blob is rewritten — self-healing preserved at near-zero
cost. A corrupt-but-present blob is still only caught by
`--check-hash` or `verify`.

Cross-suite after the change: 36 passed, 3 known Node divergences, 0 failed.

### Phase 4 — restore fidelity (done 2026-12-29)

Restored files get their recorded mode (`std.sys.set_file_mode`,
which masks the file-type bits) and mtime (`std.sys.Fs.set_times`,
atime now), Node-faithful down to the `<path> not changed` line for
files already up to date at the target — those are hashed in full
and left alone apart from mode/mtime fix-up, so a re-restore
rewrites nothing and a fresh restore hashes nothing. `--force`
restores over the recorded SOURCE root, refused without it in Node
ddb's words; `--output` plus `--force` uses `--output`. Restore
filtering by include/exclude pattern is in, same rules as backup.
One deliberate improvement on Node ddb: directory mode and mtime
are restored after the children, deepest first (Node ddb sets
directory mode only at mkdir and never restores directory times).
Windows file mode restore is the read-only attribute only and
directory mode is skipped there (opening a directory to set it
fails on Windows; directory times still apply). Ownership was
left out then and added later; see the extra phase below.

Cross-suite after the change: 45 passed, 4 known Node divergences
(now including directory mtimes), 0 failed.

### Phase 5 — `list` / `cat` / verify-all, then `clean` / `rm` (done 2026-12-29/30)

The read-only half landed 2026-12-29: `list`
sets/instances/files, `cat` exact paths out of a backup, and
`verify` covering the whole store (fsck) with no flags, one set
with `--set-name`, and every set's matching instance with
`--when` alone — that last row ruled on 2026-12-29, superseding
Node ddb's silently ignoring `--when` without a set name.
Cross-suite after that change: 52 passed, 7 known Node divergences, 0 failed.

The destructive half landed 2026-12-30, on the approved scope:
`clean` and `rm` both preview by default and delete only under
`--yes`, refuse while a backup is running, and `rm` rewrites
indexes atomically with recalculated stats and refreshes
`current` from the newest instance instead of editing it
separately; index mtimes are corrected to the filename
timestamp so `ls` by date sorts properly. Scoping it against
Node ddb found that Node's `clean --dry-run` still deletes (the
options are dropped on the way through) and deletes stray
non-blob files as invented-key orphans, that its `rm --when
current` edits only the `.current` log, and that its clean
ignores a garbage index line — all verified live and asserted
as known divergences in the cross-suite, alongside the
read-only ones: `--when`-alone verify and list cover every set
(Node fscks / stops after the first set), cat streams paths in
argument order and errors cleanly on a missing path (Node races
the pipes and crashes), fsck and verify exit 1 on damage (Node
exits 0), and a damaged blob is not also counted missing.

### Extra phase — ownership (done 2026-12-30)

uid/gid are recorded on backup and restored with chown, on
Linux/macOS; Windows keeps writing them empty, as Node ddb does
there. Blood's `std.sys.Stat` omits uid/gid, but std binds `lstat`
and ships `stat_uid`/`stat_gid` readers for the raw buffer, so
recording needs no hand-rolled stat layout; restoring uses one
`extern service` declaration for libc `chown` (`ownership.blood`),
gated by the `ffi` symbol list in `package.blood`. No new
dependency — both symbols are in the libc already linked. Chown is
best-effort, only when the recorded owner differs from the
target's current owner, and runs before mode restore because chown
clears setuid/setgid bits. An ownership-only change shows `u` on
the next backup and is re-hashed: chown bumps ctime, and ctime is
part of the reuse comparison, exactly as in Node ddb.

### Phase 6 — server / remote (done 2026-12-30)

The halfway house, as designed in chat: **the Blood server speaks
only v2** (`/v2/...` endpoints), **a Node ddb server is v1**
(implied, unversioned), and **the Blood client speaks both** —
it tries a v2 login first, falls back to v1 loudly (a warning on
stderr every run), and `--require-v2` refuses the fallback. A
Node ddb client cannot use a Blood server; that is the accepted
cost. Migration order is therefore: Blood clients first (they
work against the existing Node server over v1), then swap the
server to Blood whenever ready.

```sh
# server: DEST must contain auth.json (below)
ddb server /srv/backups --port 4444 --bind 0.0.0.0
# client: DEST is the server URL
ddb backup  http://backuphost:4444/ --source ~/Documents --access-key KEY
ddb restore http://backuphost:4444/ --output /tmp/out --access-key KEY
ddb list    http://backuphost:4444/ --access-key KEY
ddb verify  http://backuphost:4444/ --access-key KEY
ddb cat     http://backuphost:4444/ notes.txt --access-key KEY
ddb clean   http://backuphost:4444/ --access-key KEY          # preview
ddb clean   http://backuphost:4444/ --yes --access-key KEY    # delete
ddb rm      http://backuphost:4444/ 'sub/*' --access-key KEY  # preview
```

**https (TLS 1.3) is supported for both protocols.** Give the
server a certificate chain and key, both or neither, and it
speaks only https; point the client at an `https://` URL:

```sh
ddb server /srv/backups --port 4444 --bind 0.0.0.0 \
    --tls-cert cert.pem --tls-key key.pem
ddb backup https://backuphost:4444/ --source ~/Documents \
    --access-key KEY --tls-ca cert.pem
```

The client verifies the server certificate for the host in the
URL against the system trust store, or against `--tls-ca FILE`
(a PEM bundle: a self-signed server certificate, or a private
CA) when given. Verification failure is final — the actual
reason is printed (unknown issuer, name mismatch) and there is
no fall back to plain HTTP and no accept-any-certificate
option. `--tls-ca` with a plain `http://` URL is an error, as
is giving only one of `--tls-cert`/`--tls-key`. A Node server
started with `--https` works too, over v1; Node's own client
verifies against the system store only, so a self-signed Blood
server needs a publicly trusted certificate for Node clients
(or `NODE_EXTRA_CA_CERTS`).

For a self-signed home server, the certificate must be a leaf
(`CA:FALSE`) with the host name/IP in its SANs; the same file
then serves as the client's `--tls-ca` anchor:

```sh
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 \
  -nodes -keyout key.pem -out cert.pem -days 365 \
  -subj /CN=backuphost \
  -addext subjectAltName=DNS:backuphost,IP:192.168.1.10 \
  -addext basicConstraints=critical,CA:FALSE \
  -addext keyUsage=critical,digitalSignature \
  -addext extendedKeyUsage=serverAuth
```

Plain `http://` remains available for trusted networks, access
keys and session tokens in clear, exactly as Node ddb over
http. TLS itself is Blood's own `tls`/`tls.io` packages —
early pre-alpha and unaudited, like Blood itself (see the
warning at the top). It is TLS 1.3 only. Building now fetches
those two packages at the locked version (`package.lock`);
`blood build` needs them in the package cache, fetched by
`blood pkg lock`/`blood pkg fetch` with network access once.

Auth reuses Node ddb's `auth.json` shape, so an existing Node
server's file carries over, but fails closed where Node fails
open (a missing or malformed `auth.json` there leaves the server
wide open with no warning — verified in its `lib/auth-db.js`).
Here the file must exist in the store root, parse, and hold at
least one key, or the server refuses to start:

```json
{"keys": {"<access-key>": {"userid": "alice",
                           "allow": ["127.0.0.1", "192.168.0.0/16"]}}}
```

`allow` is optional; when present it must be non-empty and the
peer address must match an entry (exact IPv4, IPv4 CIDR, or
`*`). The peer address is IPv4-only on every platform, so an
IPv6 peer is unknown, `::1` allow entries never match — list
`127.0.0.1` instead — and an unknown peer only matches `*`,
failing closed.
Indexes live under `backups/<userid>/`, as Node lays them out;
blobs are shared. Local commands read those userid
subdirectories too, so a server-written (or migrated Node) store
verifies, lists, cleans and rms locally. Every v2 endpoint
requires a login token (15 minutes idle expiry, as Node)
except `GET /v2/probe`, which answers 401 with the protocol
version and nothing else. There is no `/dump` (Node's is
unauthenticated and logs tokens).

What v2 fixes over v1:

- **Batch has/put.** A backup is three requests however many
  files: one batch has (every candidate hash), one batch put
  (every missing blob, framed gzip in a single chunked body),
  one index upload. Node is 2–3 round trips per file.
- **Hash-checked uploads.** Each blob lands in a temp file, is
  inflated and hash-checked, and only then renamed into place;
  an aborted or corrupt upload cannot poison a hash. (Node
  servers do the same since 2026-12-31.)
  The index is stored only after the server checks every blob
  it references is present and good, and batch has reports a
  corrupt blob as missing so the client re-uploads and heals it.
- **Remote cat/rm/clean with local semantics.** Preview by
  default, `--yes` to delete, refuse while a backup is running.
  Current Node servers support the same via their own client;
  this client does not speak cat/rm over v1 yet and refuses
  cleanly, while clean previews/deletes via POST /clean.
- **Fail-closed auth**, above.

Against a Node (v1) server: backup/restore/list/verify work,
clean previews by default and deletes only under `--yes`
(POST /clean; an old Node server without that endpoint fails
the clean rather than deleting), and cat/rm are refused cleanly
by this client. Current Node servers require auth.json, check
uploads against their hash, and heal missing/corrupt blobs on
rerun, matching the local semantics above.

The server is single-threaded, one request per connection:
batch-shaped requests make that a non-issue for backups, and
concurrent clients queue on the listen backlog. Hash, set and
stamp names are validated strictly before they touch a path,
control bodies are size-capped, and blobs stream both ways —
the HTTP layer is hand-rolled over raw sockets (`http.blood`,
plain or TLS-wrapped) because Blood's http package cannot
stream an upload, and no blob is ever held whole in RAM.

Cross-suite after the change: 65 passed, 12 known Node divergences, 0 failed, including Blood client
against a real Node server (v1) and against a Blood server
(v2, every command, auth refusal, aborted upload, Node client
failing cleanly). Unit tests 48/48.

### Later

Swap the TLS backend from `tls.Unaudited` (Blood's own
pure-Blood, unaudited TLS) to `tls.awslc` (AWS-LC, Amazon's
audited crypto library) once Blood itself is past alpha.
While the whole program is built on pre-alpha code, unaudited
TLS fits in; the service layer already abstracts the backend,
so the swap should be small when the time comes. FFI archive
per platform and binary size to check then.

### Never

hash-v3/v4 stores, and hash-clash handling for the index `variant`
field (kept only for backward compatibility, always `0`).

## Layout

- `main.blood` — CLI parsing and dispatch
- `backup.blood` — tree walk, index writing
- `restore.blood` — restore
- `inspect.blood` — list, cat, verify and whole-store fsck
- `prune.blood` — clean and rm (the destructive commands)
- `store.blood` — hash-v5 blob paths, config, streaming hash/gzip blob IO
- `index.blood` — V2 index entry format/parse
- `filter.blood` — include/exclude glob rules
- `ownership.blood` — uid/gid recording (std `lstat`) and restore (`chown` FFI)
- `http.blood` — minimal streaming HTTP/1.1 over raw sockets, client and server
- `remote.blood` — remote client: v1 (Node protocol) and v2, negotiation
- `server.blood` — the v2 server: auth, batch has/put, index receive, reports
- `util.blood` — hex, octal, ISO timestamps, path helpers

SHA-256 is `std.crypto.sha256`; gzip is `std.compress.gzip`. Both are in
Blood's std — nothing had to be implemented or faked. Note the pre-alpha
unaudited-crypto warning above applies to `std.crypto`.
