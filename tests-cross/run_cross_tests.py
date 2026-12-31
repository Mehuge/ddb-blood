#!/usr/bin/env python3
"""Cross-implementation test suite for ddb (Node version and Blood version).

Runs backup / restore / verify / comparison scenarios against each
implementation on its own, and -- the point of the suite -- across them:
a store written by one must verify and restore with the other, because
both speak the hash-v5 store format.

Usage examples:

    # Blood only
    python3 run_cross_tests.py --blood ./ddb

    # Node only (ddb.js needs its npm dependencies installed)
    python3 run_cross_tests.py --node "node /path/to/ddb/ddb.js"

    # Both, including the golden cross-compatibility cases
    python3 run_cross_tests.py --blood ./ddb --node "node /path/to/ddb/ddb.js"

    # Windows
    py run_cross_tests.py --blood .\\ddb.exe --node "node C:\\dev\\ddb\\ddb.js"

Options:
    --blood CMD   command that runs the Blood ddb binary
    --node CMD    command that runs the Node ddb (e.g. "node .../ddb.js")
    --keep        keep the temporary working directory for inspection
    --only TEXT   only run cases whose name contains TEXT
    --list        list case names and exit

Exit code is 0 when every case passed (known Node divergences and
skips do not count), 1 otherwise. No third-party dependencies; tree comparison
(file lists, sizes, SHA-256 hashes) is done in this script, so it works
the same on Windows, macOS and Linux.
"""

import argparse
import gzip
import hashlib
import json
import os
import random
import re
import shlex
import stat as stat_module
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

class CaseFailure(Exception):
    """Raised by a case when an expectation is not met."""


class CaseSkip(Exception):
    """Raised by a case that cannot run on this platform."""


def check(condition, message):
    if not condition:
        raise CaseFailure(message)
    return True


def write_file(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    return path


def tree_snapshot(root):
    """Map of relative path -> (size, sha256) for files, plus dir set."""
    files = {}
    directories = set()
    for current, dir_names, file_names in os.walk(root):
        for dir_name in dir_names:
            directories.add(str((Path(current) / dir_name).relative_to(root)))
        for file_name in file_names:
            file_path = Path(current) / file_name
            relative = str(file_path.relative_to(root))
            digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
            files[relative] = (file_path.stat().st_size, digest)
    return files, directories


def check_trees_match(expected_root, actual_root, what):
    expected_files, expected_dirs = tree_snapshot(expected_root)
    actual_files, actual_dirs = tree_snapshot(actual_root)
    if actual_files != expected_files:
        missing = sorted(set(expected_files) - set(actual_files))
        extra = sorted(set(actual_files) - set(expected_files))
        changed = sorted(path for path in set(expected_files) & set(actual_files)
                         if expected_files[path] != actual_files[path])
        raise CaseFailure(
            "%s: file trees differ (expected %d files, actual %d)\n"
            "  missing: %s\n  extra: %s\n  changed: %s"
            % (what, len(expected_files), len(actual_files),
               missing[:10], extra[:10], changed[:10]))
    missing_dirs = expected_dirs - actual_dirs
    check(not missing_dirs,
          "%s: directories missing after restore: %s" % (what, sorted(missing_dirs)))


def blob_files(destination):
    files_db = Path(destination) / "files.db"
    if not files_db.is_dir():
        return []
    return sorted(p for p in files_db.rglob("*") if p.is_file())


def read_index_entries(destination, set_name="default", when="current"):
    """Parse a V2 index the way a human with grep would: split fields,
    JSON-decode the quoted path at the end."""
    index_path = Path(destination) / "backups" / ("%s.%s" % (set_name, when))
    check(index_path.is_file(), "index not found: %s" % index_path)
    entries = []
    for line in index_path.read_text(encoding="utf-8").splitlines():
        if not line.startswith(("F ", "D ")):
            continue
        fields = line.split(" ", 8)
        check(len(fields) == 9, "unparseable index line: %r" % line)
        kind, owner_mode, ctime, mtime, dash, size, hash_hex, variant, quoted = fields
        uid, gid, mode = owner_mode.split(":")
        entries.append({
            "kind": kind,
            "uid": uid,
            "gid": gid,
            "mode": mode,
            "size": int(size),
            "hash": hash_hex,
            "variant": int(variant),
            "path": json.loads(quoted),
        })
    return entries


def blob_path_for(destination, entry):
    hash_hex = entry["hash"]
    return (Path(destination) / "files.db" / hash_hex[0:2] / hash_hex[2:4]
            / ("%s.%d" % (hash_hex[4:], entry["size"])))


# --------------------------------------------------------------------------
# One implementation under test
# --------------------------------------------------------------------------

class Implementation:
    def __init__(self, name, command_text):
        self.name = name
        # posix=False on Windows keeps backslash paths intact.
        self.command = shlex.split(command_text, posix=(os.name != "nt"))
        self.command = [part.strip('"') for part in self.command]

    def run(self, arguments, timeout=300, cwd=None):
        completed = subprocess.run(
            self.command + [str(argument) for argument in arguments],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=timeout, cwd=cwd)
        return completed

    def run_bytes(self, arguments, timeout=300):
        """Like run(), but stdout/stderr stay bytes (cat is binary)."""
        return subprocess.run(
            self.command + [str(argument) for argument in arguments],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout)

    def run_expect_success(self, arguments, what, cwd=None):
        completed = self.run(arguments, cwd=cwd)
        check(completed.returncode == 0,
              "%s (%s) exited %d\nstdout:\n%s\nstderr:\n%s"
              % (what, self.name, completed.returncode,
                 completed.stdout, completed.stderr))
        return completed

    def backup(self, destination, source, set_name="default", extra=()):
        arguments = ["backup", destination, "--source", source,
                     "--set-name", set_name] + list(extra)
        return self.run_expect_success(arguments, "backup")

    def verify(self, destination, set_name="default", when="current",
               extra=()):
        return self.run(["verify", destination,
                         "--set-name", set_name, "--when", when]
                        + list(extra))

    def verify_expect_clean(self, destination, set_name="default", when="current"):
        completed = self.verify(destination, set_name, when)
        check(completed.returncode == 0,
              "verify (%s) exited %d\nstdout:\n%s\nstderr:\n%s"
              % (self.name, completed.returncode, completed.stdout, completed.stderr))
        check(not verify_reported_problem(completed),
              "verify (%s) reported a problem on a clean store:\n%s\n%s"
              % (self.name, completed.stdout, completed.stderr))
        return completed

    def restore(self, destination, output, set_name="default", when="current",
                extra=()):
        arguments = ["restore", destination, "--output", output,
                     "--set-name", set_name, "--when", when] + list(extra)
        return self.run_expect_success(arguments, "restore")


def verify_reported_problem(completed):
    """True when verify detected damage, however the implementation
    reports it. Blood exits non-zero; Node prints Damaged/Missing
    counts but still exits 0 (observed 2026-12-27)."""
    if completed.returncode != 0:
        return True
    output = completed.stdout + completed.stderr
    if re.search(r"^(ERROR|MISSING|CORRUPT) ", output, re.MULTILINE):
        return True
    for label in ("Damaged", "Missing"):
        match = re.search(label + r"\s+(\d+)", output)
        if match and int(match.group(1)) > 0:
            return True
    return False


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------

def make_basic_source(root):
    """A small tree exercising the everyday shapes."""
    write_file(root / "notes.txt", "hello backup\n")
    write_file(root / "sub" / "nested.txt", "nested content\n")
    write_file(root / "sub" / "deeper" / "deep.txt", "deep\n")
    write_file(root / "empty.txt", "")
    (root / "empty-dir").mkdir(parents=True, exist_ok=True)
    write_file(root / "dir with spaces" / "file with spaces.txt", "spaces\n")
    write_file(root / "ünïcode-文件.txt", "unicode name\n")
    return root


def make_large_source(root):
    """A few MB: incompressible random data and very compressible data."""
    random_bytes = random.Random(20261227).randbytes(3 * 1024 * 1024)
    write_file(root / "random.bin", random_bytes)
    write_file(root / "compressible.txt", "ddb deduplicates. " * 200000)
    write_file(root / "small.txt", "small\n")
    return root


# --------------------------------------------------------------------------
# Cases. Each takes (context, implementation) or (context, writer, reader)
# for cross cases, and raises CaseFailure on a failed expectation.
# --------------------------------------------------------------------------

class Context:
    def __init__(self, work_root):
        self.work_root = work_root
        self.case_number = 0

    def fresh_dir(self, label):
        self.case_number += 1
        path = self.work_root / ("%03d-%s" % (self.case_number, label))
        path.mkdir(parents=True)
        return path


def case_basic_backup_verify_restore(context, impl):
    case_dir = context.fresh_dir("basic-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    restored = case_dir / "restored"
    impl.backup(destination, source)
    impl.verify_expect_clean(destination)
    impl.restore(destination, restored)
    check_trees_match(source, restored, "basic restore (%s)" % impl.name)


def case_cross_backup_verify_restore(context, writer, reader):
    """The golden test: one implementation writes the store, the other
    verifies and restores it."""
    case_dir = context.fresh_dir("cross-%s-to-%s" % (writer.name, reader.name))
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    restored = case_dir / "restored"
    writer.backup(destination, source)
    reader.verify_expect_clean(destination)
    reader.restore(destination, restored)
    check_trees_match(source, restored,
                      "cross restore %s -> %s" % (writer.name, reader.name))
    # And the writer must still be happy with its own store afterwards.
    writer.verify_expect_clean(destination)


def make_newline_source(root):
    """A source directory whose name contains a newline, which
    breaks a plain SOURCE line in the index. POSIX only: Windows
    file names cannot contain a newline."""
    source = root / "line one\nline two"
    write_file(source / "notes.txt", "newline source\n")
    write_file(source / "sub" / "deep.txt", "deep\n")
    return source


def check_source_line_is_quoted(destination, what):
    index_text = (destination / "backups" / "default.current").read_text(
        encoding="utf-8")
    source_lines = [line for line in index_text.splitlines()
                    if line.startswith("SOURCE ")]
    check(len(source_lines) == 1,
          "expected one SOURCE line (%s), got %r" % (what, source_lines))
    quoted = source_lines[0][len("SOURCE "):]
    check(quoted.startswith('"') and "\\n" in quoted,
          "SOURCE root not JSON-quoted (%s): %r" % (what, source_lines[0]))
    check("\n" in json.loads(quoted),
          "SOURCE root lost its newline (%s): %r" % (what, quoted))


def case_newline_in_source_path(context, impl):
    """Backup, verify, restore --force and a second (reuse) backup
    from a source directory with a newline in its name."""
    if os.name == "nt":
        raise CaseSkip("newline in directory name is POSIX-only")
    case_dir = context.fresh_dir("newline-source-" + impl.name)
    source = make_newline_source(case_dir)
    destination = case_dir / "destination"
    impl.backup(destination, source)
    check_source_line_is_quoted(destination, impl.name)
    impl.verify_expect_clean(destination)
    # Second backup: previous SOURCE must decode to the same root
    # or incremental reuse silently turns off.
    second = impl.backup(destination, source, extra=("--verbose",))
    check("a+" not in second.stdout,
          "second backup re-added files (%s):\n%s"
          % (impl.name, second.stdout))
    # Restore --force writes over the recorded SOURCE root.
    write_file(source / "notes.txt", "tampered\n")
    impl.run_expect_success(
        ["restore", destination, "--force", "--set-name", "default",
         "--when", "current"], "restore --force")
    check((source / "notes.txt").read_text(encoding="utf-8")
          == "newline source\n",
          "restore --force did not heal notes.txt (%s)" % impl.name)


def case_cross_newline_in_source_path(context, writer, reader):
    """Each implementation reads the other's index when the SOURCE
    root contains a newline."""
    if os.name == "nt":
        raise CaseSkip("newline in directory name is POSIX-only")
    case_dir = context.fresh_dir(
        "cross-newline-%s-to-%s" % (writer.name, reader.name))
    source = make_newline_source(case_dir)
    destination = case_dir / "destination"
    restored = case_dir / "restored"
    writer.backup(destination, source)
    check_source_line_is_quoted(destination, writer.name)
    reader.verify_expect_clean(destination)
    reader.restore(destination, restored)
    check_trees_match(source, restored,
                      "cross newline restore %s -> %s"
                      % (writer.name, reader.name))


def case_large_files(context, impl):
    case_dir = context.fresh_dir("large-" + impl.name)
    source = make_large_source(case_dir / "source")
    destination = case_dir / "destination"
    restored = case_dir / "restored"
    impl.backup(destination, source)
    impl.verify_expect_clean(destination)
    impl.restore(destination, restored)
    check_trees_match(source, restored, "large restore (%s)" % impl.name)


def case_cross_large_files(context, writer, reader):
    case_dir = context.fresh_dir("cross-large-%s-to-%s" % (writer.name, reader.name))
    source = make_large_source(case_dir / "source")
    destination = case_dir / "destination"
    restored = case_dir / "restored"
    writer.backup(destination, source)
    reader.verify_expect_clean(destination)
    reader.restore(destination, restored)
    check_trees_match(source, restored,
                      "cross large restore %s -> %s" % (writer.name, reader.name))


def case_dedup_and_second_backup_stores_nothing(context, impl):
    case_dir = context.fresh_dir("dedup-" + impl.name)
    source = case_dir / "source"
    write_file(source / "one.txt", "same content\n")
    write_file(source / "two.txt", "same content\n")
    write_file(source / "sub" / "three.txt", "same content\n")
    write_file(source / "different.txt", "different\n")
    destination = case_dir / "destination"
    impl.backup(destination, source)
    blobs_after_first = blob_files(destination)
    check(len(blobs_after_first) == 2,
          "expected 2 blobs for 4 files (3 identical), found %d"
          % len(blobs_after_first))
    time.sleep(0.05)
    impl.backup(destination, source)
    blobs_after_second = blob_files(destination)
    check(blobs_after_second == blobs_after_first,
          "second backup stored new blobs: %s"
          % [str(p) for p in blobs_after_second if p not in blobs_after_first])
    restored = case_dir / "restored"
    impl.restore(destination, restored)
    check_trees_match(source, restored, "dedup restore (%s)" % impl.name)


def case_excludes_and_include_override(context, impl):
    case_dir = context.fresh_dir("excludes-" + impl.name)
    source = case_dir / "source"
    write_file(source / "real.txt", "keep me\n")
    write_file(source / "top.log", "log\n")
    write_file(source / "sub" / "deep.log", "log\n")
    write_file(source / "keep.log", "rescued by include\n")
    write_file(source / ".git" / "config", "root git\n")
    destination = case_dir / "destination"
    impl.backup(destination, source, extra=[
        "--exclude", ".git",
        "--exclude", "**/*.log",
        "--include", "keep.log",
    ])
    restored = case_dir / "restored"
    impl.restore(destination, restored)
    restored_files, _ = tree_snapshot(restored)
    check(sorted(restored_files) == ["keep.log", "real.txt"],
          "exclude/include restore (%s) has %s, expected keep.log + real.txt"
          % (impl.name, sorted(restored_files)))



def make_multi_sources(case_dir):
    """Two sources: identical shared.txt (dedup), a .log in each
    (per-source exclude isolation), a .tmp in each (global
    exclude)."""
    source_a = case_dir / "source-a"
    source_b = case_dir / "source-b"
    write_file(source_a / "shared.txt", "same content\n")
    write_file(source_b / "shared.txt", "same content\n")
    write_file(source_a / "only-a.txt", "a\n")
    write_file(source_b / "only-b.txt", "b\n")
    write_file(source_a / "skip.log", "excluded in a\n")
    write_file(source_b / "keep.log", "kept in b\n")
    write_file(source_a / "x.tmp", "globally excluded\n")
    write_file(source_b / "x.tmp", "globally excluded\n")
    return source_a, source_b


def multi_source_backup(impl, destination, source_a, source_b):
    impl.run_expect_success([
        "backup", destination, "--set-name", "default",
        "--exclude", "*.tmp",
        "--source", source_a, "--exclude", "*.log",
        "--source", source_b,
    ], "multi-source backup")


def check_multi_source_index(destination, source_a, source_b, what):
    index_text = (Path(destination) / "backups" / "default.current").read_text(
        encoding="utf-8")
    source_lines = [line for line in index_text.splitlines()
                    if line.startswith("SOURCE ")]
    check(len(source_lines) == 2,
          "%s: expected 2 SOURCE lines, got %r" % (what, source_lines))
    entries = read_index_entries(destination)
    file_paths = sorted(e["path"] for e in entries if e["kind"] == "F")
    check(file_paths == ["keep.log", "only-a.txt", "only-b.txt",
                         "shared.txt", "shared.txt"],
          "%s: index files %s" % (what, file_paths))
    # shared.txt stored once: 4 distinct contents, 4 blobs.
    check(len(blob_files(destination)) == 4,
          "%s: expected 4 blobs (dedup), got %d"
          % (what, len(blob_files(destination))))


def check_multi_source_restore(impl, destination, restored, what):
    impl.restore(destination, restored)
    restored_files, _ = tree_snapshot(restored)
    check(sorted(restored_files) == ["keep.log", "only-a.txt",
                                     "only-b.txt", "shared.txt"],
          "%s: restored %s" % (what, sorted(restored_files)))
    check((Path(restored) / "keep.log").read_text() == "kept in b\n",
          "%s: keep.log content" % what)


def case_multiple_sources(context, impl):
    case_dir = context.fresh_dir("multi-source-" + impl.name)
    source_a, source_b = make_multi_sources(case_dir)
    destination = case_dir / "destination"
    multi_source_backup(impl, destination, source_a, source_b)
    check_multi_source_index(destination, source_a, source_b,
                             "multi-source (%s)" % impl.name)
    impl.verify_expect_clean(destination)
    check_multi_source_restore(impl, destination, case_dir / "restored",
                               "multi-source (%s)" % impl.name)
    # Second backup reuses per-source previous entries and
    # stores nothing new.
    multi_source_backup(impl, destination, source_a, source_b)
    check(len(blob_files(destination)) == 4,
          "multi-source second backup (%s) stored new blobs" % impl.name)
    impl.verify_expect_clean(destination)


def case_cross_multiple_sources(context, writer, reader):
    case_dir = context.fresh_dir(
        "cross-multi-%s-to-%s" % (writer.name, reader.name))
    source_a, source_b = make_multi_sources(case_dir)
    destination = case_dir / "destination"
    multi_source_backup(writer, destination, source_a, source_b)
    check_multi_source_index(destination, source_a, source_b,
                             "cross multi %s" % writer.name)
    reader.verify_expect_clean(destination)
    check_multi_source_restore(reader, destination, case_dir / "restored",
                               "cross multi %s -> %s"
                               % (writer.name, reader.name))


def case_backup_comment(context, impl):
    case_dir = context.fresh_dir("comment-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source, extra=["--comment", "Before refactor"])
    lines = (destination / "backups" / "default.current").read_text(
        encoding="utf-8").splitlines()
    check(len(lines) > 1 and lines[1] == "# Before refactor",
          "comment (%s): second index line is %r"
          % (impl.name, lines[1] if len(lines) > 1 else None))
    impl.verify_expect_clean(destination)
    restored = case_dir / "restored"
    impl.restore(destination, restored)
    check_trees_match(source, restored, "comment restore (%s)" % impl.name)


def case_cross_backup_comment(context, writer, reader):
    case_dir = context.fresh_dir(
        "cross-comment-%s-to-%s" % (writer.name, reader.name))
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    writer.backup(destination, source, extra=["--comment", "Before refactor"])
    lines = (destination / "backups" / "default.current").read_text(
        encoding="utf-8").splitlines()
    check(len(lines) > 1 and lines[1].startswith("# "),
          "cross comment %s: second index line is %r"
          % (writer.name, lines[1] if len(lines) > 1 else None))
    if writer.name == "blood":
        check(lines[1] == "# Before refactor",
              "cross comment blood: line is %r" % lines[1])
    reader.verify_expect_clean(destination)
    restored = case_dir / "restored"
    reader.restore(destination, restored)
    check_trees_match(source, restored,
                      "cross comment restore %s -> %s"
                      % (writer.name, reader.name))



def case_verify_compare(context, impl):
    case_dir = context.fresh_dir("compare-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    # backup --compare verifies against the originals it just read.
    impl.backup(destination, source, extra=["--compare"])
    # verify --compare passes while originals are untouched.
    completed = impl.run(["verify", destination, "--set-name", "default",
                          "--when", "current", "--compare"])
    check(completed.returncode == 0,
          "verify --compare clean (%s) exited %d\n%s\n%s"
          % (impl.name, completed.returncode, completed.stdout,
             completed.stderr))
    # Changed original: CHANGED, non-zero exit.
    write_file(source / "notes.txt", "tampered original\n")
    completed = impl.run(["verify", destination, "--set-name", "default",
                          "--when", "current", "--compare"])
    check(completed.returncode != 0,
          "verify --compare changed original (%s) exited 0" % impl.name)
    check("CHANGED" in completed.stdout + completed.stderr,
          "verify --compare changed (%s) output:\n%s\n%s"
          % (impl.name, completed.stdout, completed.stderr))
    # Deleted original: DELETED, non-zero exit.
    (source / "notes.txt").unlink()
    completed = impl.run(["verify", destination, "--set-name", "default",
                          "--when", "current", "--compare"])
    check(completed.returncode != 0
          and "DELETED" in completed.stdout + completed.stderr,
          "verify --compare deleted (%s) rc=%d output:\n%s\n%s"
          % (impl.name, completed.returncode, completed.stdout,
             completed.stderr))
    # --compare-with a restored copy passes.
    restored = case_dir / "restored"
    impl.restore(destination, restored)
    completed = impl.run(["verify", destination, "--set-name", "default",
                          "--when", "current",
                          "--compare-with", restored])
    check(completed.returncode == 0,
          "verify --compare-with restored (%s) exited %d\n%s\n%s"
          % (impl.name, completed.returncode, completed.stdout,
             completed.stderr))


def case_backup_verify(context, impl):
    case_dir = context.fresh_dir("backup-verify-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    completed = impl.backup(destination, source,
                            extra=["--verify"])
    check("Verified" in completed.stdout + completed.stderr,
          "backup --verify (%s) output:\n%s\n%s"
          % (impl.name, completed.stdout, completed.stderr))
    impl.verify_expect_clean(destination)


def case_glob_anchoring(context, impl):
    """Gitignore-style anchoring, ruled 2026-12-31, both
    implementations identical: a pattern with no slash (trailing
    slash does not count) matches at any depth; a pattern with a
    slash elsewhere is root-anchored; whole-component matching."""
    case_dir = context.fresh_dir("glob-anchoring-" + impl.name)
    source = case_dir / "source"
    write_file(source / ".git" / "config", "root git\n")
    write_file(source / "repo" / ".git" / "config", "nested git\n")
    write_file(source / "repo" / "code.txt", "code\n")
    write_file(source / ".gitignore", "ignore\n")
    write_file(source / "repo" / ".gitignore", "nested ignore\n")
    write_file(source / "app.log", "root log\n")
    write_file(source / "sub" / "app.log", "nested log\n")
    write_file(source / "sub" / "keep.log", "rescued\n")
    write_file(source / "app.log.txt", "not a log\n")
    write_file(source / "dist" / "bundle.js", "root dist\n")
    write_file(source / "a" / "dist" / "bundle.js", "nested dist\n")
    write_file(source / "src" / "x.log", "src log\n")
    write_file(source / "a" / "src" / "x.log", "nested src log\n")
    write_file(source / "node_modules" / "pkg.js", "root modules\n")
    write_file(source / "a" / "node_modules" / "pkg.js", "nested modules\n")

    def backed_up_files(label, extra):
        destination = case_dir / label
        impl.backup(destination, source, extra=extra)
        return sorted(entry["path"]
                      for entry in read_index_entries(destination)
                      if entry["kind"] == "F")

    # Bare .git excludes at any depth; .gitignore survives.
    paths = backed_up_files("bare-git", ["--exclude", ".git"])
    check("repo/code.txt" in paths and ".gitignore" in paths
          and "repo/.gitignore" in paths,
          "bare .git (%s) kept wrong files: %s" % (impl.name, paths))
    check(not any("/.git/" in path or path.startswith(".git/")
                  for path in paths),
          "bare .git (%s) left a .git behind: %s" % (impl.name, paths))

    # Bare *.log any depth, include rescue any depth, app.log.txt kept.
    paths = backed_up_files("bare-log", ["--exclude", "*.log",
                                         "--include", "keep.log"])
    check("sub/keep.log" in paths and "app.log.txt" in paths,
          "*.log + keep.log (%s) kept wrong files: %s"
          % (impl.name, paths))
    check("app.log" not in paths and "sub/app.log" not in paths
          and "src/x.log" not in paths,
          "*.log (%s) left a log behind: %s" % (impl.name, paths))

    # Trailing slash: dist/ empties every dist folder, any depth.
    paths = backed_up_files("dist-slash", ["--exclude", "dist/"])
    check("dist/bundle.js" not in paths
          and "a/dist/bundle.js" not in paths
          and "repo/code.txt" in paths,
          "dist/ (%s) wrong files: %s" % (impl.name, paths))

    # Slash pattern anchored: src/*.log is root src only.
    paths = backed_up_files("anchored", ["--exclude", "src/*.log"])
    check("src/x.log" not in paths and "a/src/x.log" in paths,
          "src/*.log (%s) wrong files: %s" % (impl.name, paths))

    # Bare node_modules any depth.
    paths = backed_up_files("bare-modules",
                            ["--exclude", "node_modules"])
    check(not any("node_modules" in path for path in paths),
          "bare node_modules (%s) left modules: %s"
          % (impl.name, paths))


def case_verbose_indicators(context, impl):
    case_dir = context.fresh_dir("verbose-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "alpha\n")
    write_file(source / "copy-of-a.txt", "alpha\n")
    destination = case_dir / "destination"

    first = impl.backup(destination, source, extra=["--verbose"])
    first_lines = indicator_lines(first.stdout)
    check(any(line.startswith("a+ ") and line.endswith("a.txt")
              for line in first_lines),
          "first verbose backup (%s) lacks 'a+ ...a.txt':\n%s"
          % (impl.name, first.stdout))
    check(any(line.startswith("a= ") and line.endswith("copy-of-a.txt")
              for line in first_lines),
          "first verbose backup (%s) lacks 'a= ...copy-of-a.txt':\n%s"
          % (impl.name, first.stdout))

    time.sleep(0.05)
    second = impl.backup(destination, source, extra=["--verbose"])
    second_lines = indicator_lines(second.stdout)
    check(second_lines and all(line.startswith("--") or line.startswith("a-")
                               for line in second_lines),
          "unchanged second backup (%s) should list only -- lines:\n%s"
          % (impl.name, second.stdout))
    check(not any(line[1:2] == "+" for line in second_lines),
          "unchanged second backup (%s) stored something:\n%s"
          % (impl.name, second.stdout))

    write_file(source / "a.txt", "alpha, edited and longer\n")
    write_file(source / "new.txt", "brand new\n")
    time.sleep(0.05)
    third = impl.backup(destination, source, extra=["--verbose"])
    third_lines = indicator_lines(third.stdout)
    check(any(line.startswith("u+ ") and line.endswith("a.txt")
              for line in third_lines),
          "edited file (%s) lacks 'u+ ...a.txt':\n%s" % (impl.name, third.stdout))
    check(any(line.startswith("a+ ") and line.endswith("new.txt")
              for line in third_lines),
          "new file (%s) lacks 'a+ ...new.txt':\n%s" % (impl.name, third.stdout))


def case_incremental_reuse_and_check_hash(context, impl):
    """Second backup reuses unchanged files (--), --check-hash
    re-hashes them (c=), and a touched or resized file is updated
    (u). Both implementations speak this indicator language."""
    case_dir = context.fresh_dir("reuse-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "alpha\n")
    write_file(source / "sub" / "b.txt", "beta\n")
    destination = case_dir / "destination"
    impl.backup(destination, source)

    time.sleep(0.05)
    second = impl.backup(destination, source, extra=["--verbose"])
    second_lines = indicator_lines(second.stdout)
    check(any(line.startswith("-- ") and line.endswith("a.txt")
              for line in second_lines),
          "unchanged second backup (%s) lacks '-- ...a.txt':\n%s"
          % (impl.name, second.stdout))
    check(not any(line[0] in "auc" for line in second_lines),
          "unchanged second backup (%s) re-hashed or stored:\n%s"
          % (impl.name, second.stdout))

    time.sleep(0.05)
    checked = impl.backup(destination, source,
                          extra=["--verbose", "--check-hash"])
    checked_lines = indicator_lines(checked.stdout)
    check(any(line.startswith("c= ") and line.endswith("a.txt")
              for line in checked_lines)
          and any(line.startswith("c= ") and line.endswith("b.txt")
                  for line in checked_lines),
          "--check-hash backup (%s) lacks 'c= ...' lines:\n%s"
          % (impl.name, checked.stdout))
    check(not any(line[1:2] == "+" for line in checked_lines),
          "--check-hash backup (%s) stored something:\n%s"
          % (impl.name, checked.stdout))

    # Touching (mtime/ctime change, same content) defeats reuse but
    # the blob is already stored: u=.
    time.sleep(0.05)
    os.utime(source / "a.txt")
    touched = impl.backup(destination, source, extra=["--verbose"])
    touched_lines = indicator_lines(touched.stdout)
    check(any(line.startswith("u= ") and line.endswith("a.txt")
              for line in touched_lines),
          "touched file (%s) lacks 'u= ...a.txt':\n%s"
          % (impl.name, touched.stdout))
    check(any(line.startswith("-- ") and line.endswith("b.txt")
              for line in touched_lines),
          "untouched file (%s) should still reuse:\n%s"
          % (impl.name, touched.stdout))

    # Resizing defeats reuse and stores new content: u+.
    time.sleep(0.05)
    write_file(source / "a.txt", "alpha, now longer\n")
    resized = impl.backup(destination, source, extra=["--verbose"])
    resized_lines = indicator_lines(resized.stdout)
    check(any(line.startswith("u+ ") and line.endswith("a.txt")
              for line in resized_lines),
          "resized file (%s) lacks 'u+ ...a.txt':\n%s"
          % (impl.name, resized.stdout))
    impl.verify_expect_clean(destination)


def case_verify_restore_verbose(context, impl):
    case_dir = context.fresh_dir("verify-verbose-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "alpha\n")
    write_file(source / "sub" / "b.txt", "beta\n")
    destination = case_dir / "destination"
    impl.backup(destination, source)

    verified = impl.verify(destination, extra=["--verbose"])
    check(verified.returncode == 0,
          "verbose verify (%s) exited %d:\n%s\n%s"
          % (impl.name, verified.returncode,
             verified.stdout, verified.stderr))
    check(any(line.startswith("SOURCE ") and line.endswith("source")
              for line in verified.stdout.splitlines()),
          "verbose verify (%s) lacks 'SOURCE ...source':\n%s"
          % (impl.name, verified.stdout))
    ok_lines = [line for line in verified.stdout.splitlines()
                if line.startswith("OK ")]
    check(len(ok_lines) == 2
          and any(line.endswith(" a.txt") for line in ok_lines)
          and any(line.endswith("sub/b.txt") or line.endswith("sub\\b.txt")
                  for line in ok_lines),
          "verbose verify (%s) lacks OK lines for both files:\n%s"
          % (impl.name, verified.stdout))

    output = case_dir / "output"
    restored = impl.restore(destination, output, extra=["--verbose"])
    restored_lines = restored.stdout.splitlines()
    check(any(line.endswith("a.txt") for line in restored_lines)
          and any(line.endswith("b.txt") for line in restored_lines),
          "verbose restore (%s) lacks restored paths:\n%s"
          % (impl.name, restored.stdout))
    check_trees_match(source, output, "verbose restore")


def indicator_lines(stdout):
    lines = []
    for line in stdout.splitlines():
        if len(line) > 3 and line[0] in "au-c" and line[1] in "+=-" and line[2] == " ":
            lines.append(line)
    return lines


def case_modified_and_removed_between_backups(context, impl):
    case_dir = context.fresh_dir("modified-" + impl.name)
    source = case_dir / "source"
    write_file(source / "stays.txt", "stays\n")
    write_file(source / "changes.txt", "version one\n")
    write_file(source / "removed.txt", "gone soon\n")
    destination = case_dir / "destination"
    impl.backup(destination, source)

    write_file(source / "changes.txt", "version two, different size\n")
    (source / "removed.txt").unlink()
    write_file(source / "added.txt", "added later\n")
    time.sleep(0.05)
    impl.backup(destination, source)
    impl.verify_expect_clean(destination)

    restored = case_dir / "restored"
    impl.restore(destination, restored)
    check_trees_match(source, restored, "modified restore (%s)" % impl.name)
    check(not (restored / "removed.txt").exists(),
          "removed.txt came back in restore (%s)" % impl.name)


def case_multiple_sets_and_instances(context, impl):
    case_dir = context.fresh_dir("sets-" + impl.name)
    source = case_dir / "source"
    write_file(source / "file.txt", "first version\n")
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="alpha")
    first_stamps = instance_stamps(destination, "alpha")
    check(len(first_stamps) == 1, "expected 1 alpha instance, got %s" % first_stamps)

    write_file(source / "file.txt", "second version, longer\n")
    time.sleep(0.05)
    impl.backup(destination, source, set_name="alpha")
    write_file(source / "other.txt", "beta only\n")
    impl.backup(destination, source, set_name="beta")

    impl.verify_expect_clean(destination, set_name="alpha")
    impl.verify_expect_clean(destination, set_name="beta")

    restored_first = case_dir / "restored-first"
    impl.restore(destination, restored_first,
                 set_name="alpha", when=first_stamps[0])
    check((restored_first / "file.txt").read_text() == "first version\n",
          "restore --when %s (%s) gave wrong content" % (first_stamps[0], impl.name))
    check(not (restored_first / "other.txt").exists(),
          "beta file leaked into alpha restore (%s)" % impl.name)

    restored_beta = case_dir / "restored-beta"
    impl.restore(destination, restored_beta, set_name="beta")
    check((restored_beta / "other.txt").exists(),
          "beta restore (%s) missing other.txt" % impl.name)


def instance_stamps(destination, set_name):
    backups_dir = Path(destination) / "backups"
    stamps = []
    for index_file in sorted(backups_dir.iterdir()):
        prefix = set_name + "."
        if not index_file.name.startswith(prefix):
            continue
        stamp = index_file.name[len(prefix):]
        if stamp not in ("current", "running"):
            stamps.append(stamp)
    return stamps


def case_corrupt_blob_detected(context, impl):
    case_dir = context.fresh_dir("corrupt-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source)
    impl.verify_expect_clean(destination)

    victim = blob_files(destination)[0]
    corrupted = bytearray(victim.read_bytes())
    corrupted[len(corrupted) // 2] ^= 0xFF
    victim.write_bytes(bytes(corrupted))

    completed = impl.verify(destination)
    check(verify_reported_problem(completed),
          "verify (%s) did not detect corrupt blob %s (exit %d):\n%s\n%s"
          % (impl.name, victim, completed.returncode,
             completed.stdout, completed.stderr))


def case_missing_blob_detected(context, impl):
    case_dir = context.fresh_dir("missing-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source)
    blob_files(destination)[0].unlink()
    completed = impl.verify(destination)
    check(verify_reported_problem(completed),
          "verify (%s) did not detect missing blob (exit %d):\n%s\n%s"
          % (impl.name, completed.returncode, completed.stdout, completed.stderr))


def case_rerun_self_heals_missing_blob(context, impl):
    """Delete a blob, back up again: the store must heal itself."""
    case_dir = context.fresh_dir("self-heal-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source)
    blob_files(destination)[0].unlink()
    check(verify_reported_problem(impl.verify(destination)),
          "setup: verify should notice the missing blob (%s)" % impl.name)
    time.sleep(0.05)
    impl.backup(destination, source)
    impl.verify_expect_clean(destination)
    restored = case_dir / "restored"
    impl.restore(destination, restored)
    check_trees_match(source, restored, "self-healed restore (%s)" % impl.name)


def case_rerun_self_heals_truncated_blob(context, impl):
    """Simulate a backup killed while writing a blob: truncate one,
    back up again, and the store must heal itself."""
    case_dir = context.fresh_dir("truncated-blob-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source)
    victim = max(blob_files(destination), key=lambda path: path.stat().st_size)
    original_blob = victim.read_bytes()
    victim.write_bytes(original_blob[:max(1, len(original_blob) // 3)])
    check(verify_reported_problem(impl.verify(destination)),
          "setup: verify should notice the truncated blob (%s)" % impl.name)
    # A plain rerun reuses unchanged files without reading their
    # blobs, so a corrupt-but-present blob survives it in both
    # implementations; --check-hash is what catches and heals it.
    time.sleep(0.05)
    impl.backup(destination, source)
    check(verify_reported_problem(impl.verify(destination)),
          "plain rerun (%s) unexpectedly healed a corrupt-but-present "
          "blob; reuse should not read it" % impl.name)
    time.sleep(0.05)
    impl.backup(destination, source, extra=["--check-hash"])
    impl.verify_expect_clean(destination)
    restored = case_dir / "restored"
    impl.restore(destination, restored)
    check_trees_match(source, restored, "truncated-blob healed restore (%s)" % impl.name)


def case_abort_then_rerun(context, impl):
    """Kill a backup mid-flight (if it runs long enough), then rerun:
    the rerun must complete and verify/restore cleanly."""
    case_dir = context.fresh_dir("abort-" + impl.name)
    source = case_dir / "source"
    for index in range(400):
        write_file(source / ("dir%02d" % (index % 20)) / ("file%03d.bin" % index),
                   random.Random(index).randbytes(64 * 1024))
    destination = case_dir / "destination"

    process = subprocess.Popen(
        impl.command + ["backup", str(destination), "--source", str(source),
                        "--set-name", "default"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.3)
    killed_mid_backup = process.poll() is None
    if killed_mid_backup:
        process.kill()
    process.wait(timeout=60)

    impl.backup(destination, source)
    impl.verify_expect_clean(destination)
    restored = case_dir / "restored"
    impl.restore(destination, restored)
    check_trees_match(source, restored,
                      "abort-then-rerun restore (%s, killed=%s)"
                      % (impl.name, killed_mid_backup))


def case_merge_destinations(context, first_impl, second_impl):
    """Merge two stores by copying files.db and backups, then verify
    and restore both sets. With two implementations, each writes one
    store and reads the merged result."""
    case_dir = context.fresh_dir("merge")
    source_alpha = case_dir / "source-alpha"
    write_file(source_alpha / "alpha.txt", "alpha content\n")
    source_beta = case_dir / "source-beta"
    write_file(source_beta / "beta.txt", "beta content\n")
    write_file(source_beta / "shared.txt", "alpha content\n")

    destination_one = case_dir / "destination-one"
    destination_two = case_dir / "destination-two"
    first_impl.backup(destination_one, source_alpha, set_name="alpha")
    second_impl.backup(destination_two, source_beta, set_name="beta")

    # The merge itself: plain file copying, no ddb involved.
    shutil.copytree(destination_two / "files.db", destination_one / "files.db",
                    dirs_exist_ok=True)
    shutil.copytree(destination_two / "backups", destination_one / "backups",
                    dirs_exist_ok=True)

    for impl in {first_impl.name: first_impl, second_impl.name: second_impl}.values():
        impl.verify_expect_clean(destination_one, set_name="alpha")
        impl.verify_expect_clean(destination_one, set_name="beta")
        restored_alpha = case_dir / ("restored-alpha-" + impl.name)
        impl.restore(destination_one, restored_alpha, set_name="alpha")
        check_trees_match(source_alpha, restored_alpha,
                          "merged alpha restore (%s)" % impl.name)
        restored_beta = case_dir / ("restored-beta-" + impl.name)
        impl.restore(destination_one, restored_beta, set_name="beta")
        check_trees_match(source_beta, restored_beta,
                          "merged beta restore (%s)" % impl.name)


def case_hand_restore_blob_with_gzip(context, impl):
    """No ddb needed: find a file in the index, gunzip its blob."""
    case_dir = context.fresh_dir("hand-restore-" + impl.name)
    source = case_dir / "source"
    write_file(source / "precious.txt", "restore me by hand\n")
    write_file(source / "other.txt", "other\n")
    destination = case_dir / "destination"
    impl.backup(destination, source)

    entries = read_index_entries(destination)
    precious = [entry for entry in entries if entry["path"] == "precious.txt"]
    check(len(precious) == 1, "precious.txt not in index (%s)" % impl.name)
    blob = blob_path_for(destination, precious[0])
    check(blob.is_file(), "blob for precious.txt missing: %s" % blob)
    decompressed = gzip.decompress(blob.read_bytes())
    check(decompressed == b"restore me by hand\n",
          "hand-restored blob content mismatch (%s): %r" % (impl.name, decompressed))
    check(hashlib.sha256(decompressed).hexdigest() == precious[0]["hash"],
          "index hash does not match blob content (%s)" % impl.name)


def case_index_is_human_readable(context, impl):
    """The index is plain text: header, SOURCE line, grep-able entries,
    STATUS line. Config names the format."""
    case_dir = context.fresh_dir("readable-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source)

    config = json.loads((destination / "config.json").read_text(encoding="utf-8"))
    check(config.get("fstype") == "hash-v5",
          "config.json fstype is %r (%s)" % (config.get("fstype"), impl.name))

    index_text = (destination / "backups" / "default.current").read_text(
        encoding="utf-8")
    lines = index_text.splitlines()
    check(lines[0].startswith("V2 "), "index header missing (%s): %r"
          % (impl.name, lines[0]))
    check(any(line.startswith("SOURCE ") for line in lines),
          "SOURCE line missing (%s)" % impl.name)
    check(any('"notes.txt"' in line for line in lines),
          "notes.txt not grep-able in index (%s)" % impl.name)
    check(any(line.startswith("V2 STATUS OK ") for line in lines),
          "STATUS line missing (%s)" % impl.name)



# A fixed past time for mode/mtime cases: 2020-01-02T03:04:05Z.
FIXED_MTIME = 1577934245


def set_mode_and_mtime(path, mode, mtime=FIXED_MTIME):
    if os.name != "nt":
        os.chmod(path, mode)
    os.utime(path, (mtime, mtime))


def check_mode_and_mtime(path, mode, what, mtime=FIXED_MTIME):
    actual = path.stat()
    check(int(actual.st_mtime) == mtime,
          "%s: mtime %d, expected %d" % (what, int(actual.st_mtime), mtime))
    if os.name != "nt":
        actual_mode = stat_module.S_IMODE(actual.st_mode)
        check(actual_mode == mode,
              "%s: mode %o, expected %o" % (what, actual_mode, mode))


def case_restore_mode_and_mtime(context, impl):
    """Restored files get the mode and mtime recorded in the index."""
    case_dir = context.fresh_dir("mode-mtime-" + impl.name)
    source = case_dir / "source"
    write_file(source / "private.txt", "private\n")
    write_file(source / "tool.sh", "#!/bin/sh\ntrue\n")
    set_mode_and_mtime(source / "private.txt", 0o640)
    set_mode_and_mtime(source / "tool.sh", 0o755)
    destination = case_dir / "destination"
    impl.backup(destination, source)
    restored = case_dir / "restored"
    impl.restore(destination, restored)
    check_mode_and_mtime(restored / "private.txt", 0o640,
                         "restored private.txt (%s)" % impl.name)
    check_mode_and_mtime(restored / "tool.sh", 0o755,
                         "restored tool.sh (%s)" % impl.name)


def case_ownership_recorded_and_restored(context, impl):
    """Backup records uid/gid in the index (empty on Windows, as
    Node ddb writes them there), list shows them, and restore puts
    ownership back -- including fixing group drift on a file that
    is otherwise unchanged, when another group is available to
    drift to. Same-user ownership, so chown succeeds unprivileged
    on both implementations."""
    case_dir = context.fresh_dir("ownership-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "alpha\n")
    write_file(source / "sub" / "b.txt", "beta\n")
    destination = case_dir / "destination"
    impl.backup(destination, source)

    entries = {entry["path"]: entry
               for entry in read_index_entries(destination)}
    for relative in ("a.txt", "sub/b.txt", "sub", ""):
        entry = entries[relative]
        source_path = source / relative if relative else source
        if os.name == "nt":
            check(entry["uid"] == "" and entry["gid"] == "",
                  "index owner for %r (%s) is %s:%s, expected empty "
                  "on Windows" % (relative, impl.name,
                                  entry["uid"], entry["gid"]))
        else:
            source_stat = source_path.stat()
            check(entry["uid"] == str(source_stat.st_uid)
                  and entry["gid"] == str(source_stat.st_gid),
                  "index owner for %r (%s) is %s:%s, expected %d:%d"
                  % (relative, impl.name, entry["uid"], entry["gid"],
                     source_stat.st_uid, source_stat.st_gid))

    listed = impl.run(["list", destination, "--when", "current"])
    check(listed.returncode == 0,
          "list --when current (%s) exited %d:\n%s\n%s"
          % (impl.name, listed.returncode, listed.stdout, listed.stderr))
    if os.name == "nt":
        check("-:-" in listed.stdout,
              "list (%s) does not show -:- owners on Windows:\n%s"
              % (impl.name, listed.stdout))
    else:
        # Node ddb parses uid/gid as numbers and prints '-' for a
        # falsy value, so root's 0:0 lists as -:- there; Blood
        # prints the recorded 0:0. Accept Node's rendering.
        uid_text = str(source.stat().st_uid)
        gid_text = str(source.stat().st_gid)
        if impl.name == "node":
            uid_text = uid_text if source.stat().st_uid else "-"
            gid_text = gid_text if source.stat().st_gid else "-"
        owner_text = "%s:%s" % (uid_text, gid_text)
        check(owner_text in listed.stdout,
              "list (%s) does not show owner %s:\n%s"
              % (impl.name, owner_text, listed.stdout))

    restored = case_dir / "restored"
    impl.restore(destination, restored)
    if os.name != "nt":
        for relative in ("a.txt", "sub/b.txt", "sub"):
            restored_stat = (restored / relative).stat()
            source_stat = (source / relative).stat()
            check((restored_stat.st_uid, restored_stat.st_gid)
                  == (source_stat.st_uid, source_stat.st_gid),
                  "restored %s owner (%s) is %d:%d, expected %d:%d"
                  % (relative, impl.name, restored_stat.st_uid,
                     restored_stat.st_gid, source_stat.st_uid,
                     source_stat.st_gid))

        # Group drift on an otherwise unchanged file is fixed up
        # by a re-restore, like mode/mtime drift. Only when the
        # user belongs to another group they may chgrp to.
        current_gid = (restored / "a.txt").stat().st_gid
        other_groups = [gid for gid in os.getgroups()
                        if gid != current_gid]
        if other_groups:
            try:
                os.chown(restored / "a.txt", -1, other_groups[0])
            except OSError:
                other_groups = []
        if other_groups:
            again = impl.restore(destination, restored)
            check("not changed" in again.stdout,
                  "re-restore (%s) did not report not changed:\n%s"
                  % (impl.name, again.stdout))
            check((restored / "a.txt").stat().st_gid == current_gid,
                  "re-restore (%s) did not fix group drift on a.txt"
                  % impl.name)

    # A plain re-restore reports no ownership errors: already-
    # correct ownership is left alone, not chowned noisily.
    again = impl.restore(destination, restored)
    check("could not set ownership" not in again.stderr,
          "re-restore (%s) reported ownership errors:\n%s"
          % (impl.name, again.stderr))


def case_restore_directory_mode_and_mtime(context, impl):
    """Restored directories get their recorded mode and mtime, set
    after their children so writing children does not bump them.
    Node ddb sets directory mode only at mkdir and never restores
    directory mtimes, so this is a known divergence there."""
    case_dir = context.fresh_dir("dir-mode-mtime-" + impl.name)
    source = case_dir / "source"
    write_file(source / "sub" / "deep" / "c.txt", "deep\n")
    write_file(source / "sub" / "b.txt", "nested\n")
    set_mode_and_mtime(source / "sub" / "deep", 0o700)
    set_mode_and_mtime(source / "sub", 0o750)
    destination = case_dir / "destination"
    impl.backup(destination, source)
    restored = case_dir / "restored"
    impl.restore(destination, restored)
    check_mode_and_mtime(restored / "sub", 0o750,
                         "restored sub (%s)" % impl.name)
    check_mode_and_mtime(restored / "sub" / "deep", 0o700,
                         "restored sub/deep (%s)" % impl.name)


def case_restore_skips_unchanged_and_heals_changed(context, impl):
    """Re-restoring over an up-to-date tree rewrites nothing (the
    existing files are hashed and reported not changed, with mode
    and mtime still fixed up); a same-size tampered file is healed;
    a file not in the index is left alone."""
    case_dir = context.fresh_dir("skip-unchanged-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "alpha\n")
    write_file(source / "sub" / "b.txt", "beta\n")
    set_mode_and_mtime(source / "a.txt", 0o640)
    destination = case_dir / "destination"
    impl.backup(destination, source)
    restored = case_dir / "restored"
    impl.restore(destination, restored)

    # Drift the mode and mtime without changing content.
    if os.name != "nt":
        os.chmod(restored / "a.txt", 0o600)
    os.utime(restored / "a.txt", (FIXED_MTIME + 86400, FIXED_MTIME + 86400))
    write_file(restored / "extra.txt", "not in the index\n")
    again = impl.restore(destination, restored)
    check("not changed" in again.stdout,
          "re-restore (%s) did not report files not changed:\n%s"
          % (impl.name, again.stdout))
    check_mode_and_mtime(restored / "a.txt", 0o640,
                         "re-restored a.txt (%s)" % impl.name)
    check((restored / "extra.txt").read_text() == "not in the index\n",
          "extra.txt was touched by re-restore (%s)" % impl.name)

    # Same size, different content: the hash check must catch it.
    write_file(restored / "a.txt", "ALPHA\n")
    impl.restore(destination, restored)
    check((restored / "a.txt").read_text() == "alpha\n",
          "tampered a.txt was not healed (%s)" % impl.name)


def case_restore_force_over_source(context, impl):
    """Restore without --output is refused without --force; with
    --force it writes over the recorded source root, overwriting
    listed paths only; --output plus --force uses --output."""
    case_dir = context.fresh_dir("force-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "alpha\n")
    write_file(source / "sub" / "b.txt", "beta\n")
    destination = case_dir / "destination"
    impl.backup(destination, source)

    refused = impl.run(["restore", destination])
    check(refused.returncode != 0,
          "restore over source without --force (%s) exited 0:\n%s\n%s"
          % (impl.name, refused.stdout, refused.stderr))
    check("cowardly refusing" in refused.stdout + refused.stderr,
          "refusal (%s) lacks the cowardly-refusing message:\n%s\n%s"
          % (impl.name, refused.stdout, refused.stderr))

    write_file(source / "a.txt", "vandalised and longer\n")
    (source / "sub" / "b.txt").unlink()
    write_file(source / "extra.txt", "keep me\n")
    forced = impl.run(["restore", destination, "--force"])
    check(forced.returncode == 0,
          "--force restore (%s) exited %d:\n%s\n%s"
          % (impl.name, forced.returncode, forced.stdout, forced.stderr))
    check((source / "a.txt").read_text() == "alpha\n",
          "--force restore (%s) did not heal a.txt" % impl.name)
    check((source / "sub" / "b.txt").read_text() == "beta\n",
          "--force restore (%s) did not bring back sub/b.txt" % impl.name)
    check((source / "extra.txt").read_text() == "keep me\n",
          "--force restore (%s) touched a file not in the index" % impl.name)

    output = case_dir / "output"
    both = impl.run(["restore", destination,
                     "--output", output, "--force"])
    check(both.returncode == 0,
          "--output --force restore (%s) exited %d:\n%s\n%s"
          % (impl.name, both.returncode, both.stdout, both.stderr))
    check((output / "a.txt").read_text() == "alpha\n"
          and (output / "sub" / "b.txt").read_text() == "beta\n",
          "--output --force restore (%s) wrote the wrong tree" % impl.name)
    check(not (output / "extra.txt").exists(),
          "--output --force restore (%s) invented extra.txt" % impl.name)


def case_restore_filter(context, impl):
    """Restore honours --exclude/--include patterns, last rule wins."""
    case_dir = context.fresh_dir("restore-filter-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "alpha\n")
    write_file(source / "sub" / "b.txt", "beta\n")
    write_file(source / "sub" / "deep" / "c.txt", "deep\n")
    destination = case_dir / "destination"
    impl.backup(destination, source)

    without_sub = case_dir / "without-sub"
    impl.restore(destination, without_sub, extra=["--exclude", "sub/**"])
    restored_files, _ = tree_snapshot(without_sub)
    check(sorted(restored_files) == ["a.txt"],
          "restore --exclude sub/** (%s) has %s, expected a.txt only"
          % (impl.name, sorted(restored_files)))

    only_a = case_dir / "only-a"
    impl.restore(destination, only_a,
                 extra=["--exclude", "**", "--include", "a.txt"])
    restored_files, _ = tree_snapshot(only_a)
    check(sorted(restored_files) == ["a.txt"],
          "restore --exclude ** --include a.txt (%s) has %s, "
          "expected a.txt only" % (impl.name, sorted(restored_files)))


def make_two_set_destination(context, impl, label):
    """Alpha set with a.txt + sub/b.txt, beta set with c.txt."""
    case_dir = context.fresh_dir(label + "-" + impl.name)
    alpha_source = case_dir / "alpha-source"
    write_file(alpha_source / "a.txt", "alpha a\n")
    write_file(alpha_source / "sub" / "b.txt", "alpha b\n")
    beta_source = case_dir / "beta-source"
    write_file(beta_source / "c.txt", "beta c\n")
    destination = case_dir / "destination"
    impl.backup(destination, alpha_source, set_name="alpha")
    impl.backup(destination, beta_source, set_name="beta")
    return case_dir, destination


def case_list_sets_instances_files(context, impl):
    case_dir, destination = make_two_set_destination(context, impl, "list")

    # No --when: instance summaries grouped by set.
    listed = impl.run_expect_success(["list", destination], "list")
    check("Backup Set: alpha" in listed.stdout
          and "Backup Set: beta" in listed.stdout,
          "list (%s) lacks set headers:\n%s" % (impl.name, listed.stdout))
    check(re.search(r"^\d{4}-\d{2}-\d{2}T.* 2 files .* MB took .* seconds$",
                    listed.stdout, re.MULTILINE),
          "list (%s) lacks alpha summary line:\n%s"
          % (impl.name, listed.stdout))
    check(re.search(r"^\d{4}-\d{2}-\d{2}T.* 1 files .* MB took .* seconds$",
                    listed.stdout, re.MULTILINE),
          "list (%s) lacks beta summary line:\n%s"
          % (impl.name, listed.stdout))

    # One set, no header, and its instance files with --when.
    listed_alpha = impl.run_expect_success(
        ["list", destination, "--set-name", "alpha"], "list alpha")
    check("Backup Set:" not in listed_alpha.stdout,
          "list --set-name alpha (%s) should have no header:\n%s"
          % (impl.name, listed_alpha.stdout))
    files = impl.run_expect_success(
        ["list", destination, "--set-name", "alpha", "--when", "current"],
        "list alpha current")
    check(any(line.endswith(" a.txt") for line in files.stdout.splitlines())
          and any(line.endswith("sub/b.txt") or line.endswith("sub\\b.txt")
                  for line in files.stdout.splitlines()),
          "list alpha current (%s) lacks file lines:\n%s"
          % (impl.name, files.stdout))
    check(re.search(r"^\d{4}-\d{2}-\d{2}T\S+ \S+:\S+ \d+ +\d+ a\.txt$",
                    files.stdout, re.MULTILINE),
          "list alpha current (%s) file line shape wrong:\n%s"
          % (impl.name, files.stdout))

    # Exclude patterns apply to the file listing.
    filtered = impl.run_expect_success(
        ["list", destination, "--set-name", "alpha", "--when", "current",
         "--exclude", "sub/**"], "list alpha filtered")
    check("a.txt" in filtered.stdout and "b.txt" not in filtered.stdout,
          "list --exclude sub/** (%s) wrong:\n%s"
          % (impl.name, filtered.stdout))


def case_list_when_current_all_sets(context, impl):
    # --when alone lists every set's matching instance. Node stops
    # after the first set (known divergence, XFAIL there).
    case_dir, destination = make_two_set_destination(
        context, impl, "list-when")
    listed = impl.run_expect_success(
        ["list", destination, "--when", "current"], "list --when current")
    check("a.txt" in listed.stdout and "c.txt" in listed.stdout,
          "list --when current (%s) should list both sets:\n%s"
          % (impl.name, listed.stdout))


def case_cat_files(context, impl):
    case_dir = context.fresh_dir("cat-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "cat me\n")
    binary_content = random.Random(20261229).randbytes(100000)
    write_file(source / "sub" / "rand.bin", binary_content)
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="alpha")

    catted = impl.run_bytes(
        ["cat", destination, "--set-name", "alpha", "a.txt"])
    check(catted.returncode == 0 and catted.stdout == b"cat me\n",
          "cat a.txt (%s) exit %d stdout %r stderr %r"
          % (impl.name, catted.returncode, catted.stdout, catted.stderr))

    # Binary-safe, and multiple paths concatenate in order.
    catted_both = impl.run_bytes(
        ["cat", destination, "--set-name", "alpha",
         "sub/rand.bin", "a.txt"])
    check(catted_both.returncode == 0
          and catted_both.stdout == binary_content + b"cat me\n",
          "cat rand.bin a.txt (%s) exit %d, %d bytes out, expected %d"
          % (impl.name, catted_both.returncode, len(catted_both.stdout),
             len(binary_content) + 7))

    # A path not in the index, and a directory path, both fail.
    # (Node crashes on the first; Blood errors cleanly. Either way
    # the exit code must be non-zero.)
    missing = impl.run_bytes(
        ["cat", destination, "--set-name", "alpha", "nope.txt"])
    check(missing.returncode != 0,
          "cat missing path (%s) exited 0" % impl.name)
    directory = impl.run_bytes(
        ["cat", destination, "--set-name", "alpha", "sub"])
    check(directory.returncode != 0,
          "cat directory path (%s) exited 0" % impl.name)


def append_garbage_to_blob(destination, set_name, path):
    """Append plain text after a blob's gzip data, as in the manual
    Windows test of 2026-12-30 (echo HELLO >> blob). The inflated
    content is unchanged; the trailing bytes are not valid gzip."""
    entries = read_index_entries(destination, set_name=set_name)
    entry = [e for e in entries if e["path"] == path][0]
    blob = blob_path_for(destination, entry)
    with open(blob, "ab") as blob_file:
        blob_file.write(b"HELLO\n")
    return blob


def case_cat_blob_with_appended_garbage(context, impl):
    # Cat of a blob with garbage appended after its gzip data must
    # report CORRUPT and exit non-zero. The correct content has
    # already streamed to stdout by then; the exit code and the
    # CORRUPT report are the signal.
    case_dir = context.fresh_dir("cat-appended-garbage-" + impl.name)
    source = case_dir / "source"
    binary_content = bytes(range(256)) * 40
    write_file(source / "bin.dat", binary_content)
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="alpha")
    append_garbage_to_blob(destination, "alpha", "bin.dat")

    catted = impl.run_bytes(
        ["cat", destination, "--set-name", "alpha", "bin.dat"])
    check(catted.returncode != 0 and b"CORRUPT" in catted.stderr
          and catted.stdout == binary_content,
          "cat appended-garbage blob (%s) exit %d, %d bytes out, "
          "stderr %r" % (impl.name, catted.returncode,
                         len(catted.stdout), catted.stderr))


def case_identical_file_heals_appended_garbage_blob(context, impl):
    """A new source file byte-identical to a corrupt blob's content,
    backed up plainly (no --check-hash), must rewrite that blob:
    storing content checks the existing blob under its hash and
    replaces it if damaged (temp file renamed over the existing
    blob -- the rename-over-existing proof on Windows)."""
    case_dir = context.fresh_dir("identical-heals-" + impl.name)
    source = case_dir / "source"
    binary_content = bytes(range(256)) * 40
    write_file(source / "bin.dat", binary_content)
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="alpha")
    append_garbage_to_blob(destination, "alpha", "bin.dat")
    check(verify_reported_problem(
        impl.verify(destination, set_name="alpha")),
        "setup: verify should notice the appended garbage (%s)"
        % impl.name)

    write_file(source / "copy.dat", binary_content)
    time.sleep(0.05)
    impl.backup(destination, source, set_name="alpha")

    for path in ("bin.dat", "copy.dat"):
        catted = impl.run_bytes(
            ["cat", destination, "--set-name", "alpha", path])
        check(catted.returncode == 0 and catted.stdout == binary_content,
              "cat %s after identical-file heal (%s) exit %d, "
              "%d bytes out, stderr %r"
              % (path, impl.name, catted.returncode,
                 len(catted.stdout), catted.stderr))
    impl.verify_expect_clean(destination, set_name="alpha")
    fsck = impl.run(["verify", destination])
    check(fsck.returncode == 0 and not verify_reported_problem(fsck),
          "fsck after identical-file heal (%s) exit %d:\\n%s\\n%s"
          % (impl.name, fsck.returncode, fsck.stdout, fsck.stderr))
    restored = case_dir / "restored"
    impl.restore(destination, restored, set_name="alpha")
    check_trees_match(source, restored,
                      "identical-file healed restore (%s)" % impl.name)


def case_verify_fsck(context, impl):
    case_dir, destination = make_two_set_destination(context, impl, "fsck")

    # Bare verify is a whole-store fsck with totals.
    clean = impl.run(["verify", destination])
    check(clean.returncode == 0
          and re.search(r"Total 3 Verified 3 Orphaned 0 Damaged 0 Missing 0",
                        clean.stdout),
          "fsck clean (%s) exit %d:\n%s\n%s"
          % (impl.name, clean.returncode, clean.stdout, clean.stderr))

    # Plant an orphaned blob: reported, but not damage.
    orphan_dir = destination / "files.db" / "ff" / "ff"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan_hash = "f" * 64
    (orphan_dir / (("f" * 60) + ".4")).write_bytes(gzip.compress(b"junk"))
    orphaned = impl.run(["verify", destination])
    check("ORPHANED %s.0.4" % orphan_hash in orphaned.stdout
          and re.search(r"Orphaned 1 Damaged 0 Missing 0", orphaned.stdout),
          "fsck orphan (%s):\n%s\n%s"
          % (impl.name, orphaned.stdout, orphaned.stderr))

    # Delete a referenced blob: Missing is reported.
    entries = read_index_entries(destination, set_name="alpha")
    victim = blob_path_for(
        destination, [e for e in entries if e["path"] == "a.txt"][0])
    victim.unlink()
    missing = impl.run(["verify", destination])
    check(verify_reported_problem(missing)
          and re.search(r"Missing 1", missing.stdout),
          "fsck missing (%s) exit %d:\n%s\n%s"
          % (impl.name, missing.returncode, missing.stdout, missing.stderr))

    # Corrupt another referenced blob: Damaged is reported.
    entries = [e for e in read_index_entries(destination, set_name="beta")
               if e["kind"] == "F"]
    victim = blob_path_for(destination, entries[0])
    corrupted = bytearray(victim.read_bytes())
    corrupted[len(corrupted) // 2] ^= 0xFF
    victim.write_bytes(bytes(corrupted))
    damaged = impl.run(["verify", destination])
    # Node also counts the damaged blob as Missing (it only marks
    # a hash seen when verification succeeds), hence Missing 1 or 2.
    check(verify_reported_problem(damaged)
          and re.search(r"Damaged 1 Missing [12]", damaged.stdout),
          "fsck damaged (%s) exit %d:\n%s\n%s"
          % (impl.name, damaged.returncode, damaged.stdout, damaged.stderr))


def case_verify_when_current_all_sets(context, impl):
    # --when alone verifies every set's matching instance, and a
    # stamp no set has is an error, not silent success. Node
    # silently ignores --when without --set-name and fscks the
    # whole store instead (known divergence, XFAIL there).
    case_dir, destination = make_two_set_destination(
        context, impl, "verify-when")

    verified = impl.run(["verify", destination, "--when", "current"])
    check(verified.returncode == 0
          and "alpha" in verified.stdout and "beta" in verified.stdout
          and verified.stdout.count("Verified") == 2,
          "verify --when current (%s) exit %d:\n%s\n%s"
          % (impl.name, verified.returncode, verified.stdout,
             verified.stderr))

    # Damage beta only: --when current must catch it via beta, and
    # --set-name alpha alone must still pass.
    entries = [e for e in read_index_entries(destination, set_name="beta")
               if e["kind"] == "F"]
    blob_path_for(destination, entries[0]).unlink()
    verified = impl.run(["verify", destination, "--when", "current"])
    check(verify_reported_problem(verified),
          "verify --when current (%s) missed beta damage:\n%s\n%s"
          % (impl.name, verified.stdout, verified.stderr))
    impl.verify_expect_clean(destination, set_name="alpha")

    no_match = impl.run(
        ["verify", destination, "--when", "20260101T000000000Z"])
    check(no_match.returncode != 0,
          "verify --when <no such stamp> (%s) exited 0:\n%s"
          % (impl.name, no_match.stdout))



def plant_orphan_blob(destination):
    """A well-formed blob no index references, in its own aa/bb dirs."""
    orphan_dir = Path(destination) / "files.db" / "ff" / "ff"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan = orphan_dir / (("f" * 60) + ".4")
    orphan.write_bytes(gzip.compress(b"junk"))
    return orphan


def stamp_epoch_seconds(stamp):
    """Epoch seconds named by an instance stamp (UTC, millisecond part
    dropped)."""
    import calendar
    parts = (int(stamp[0:4]), int(stamp[4:6]), int(stamp[6:8]),
             int(stamp[9:11]), int(stamp[11:13]), int(stamp[13:15]),
             0, 0, 0)
    return calendar.timegm(parts) + int(stamp[15:18]) / 1000.0


def index_stats(destination, set_name="default", when="current"):
    index_path = Path(destination) / "backups" / ("%s.%s" % (set_name, when))
    for line in index_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("V2 STATUS OK "):
            return json.loads(line[len("V2 STATUS OK "):])
    raise CaseFailure("no STATUS line in %s" % index_path)


def case_clean_deletes_orphans_with_yes(context, impl):
    case_dir, destination = make_two_set_destination(context, impl, "clean")
    orphan = plant_orphan_blob(destination)
    referenced_before = blob_files(destination)
    check(orphan in referenced_before, "orphan was not planted")

    cleaned = impl.run_expect_success(["clean", destination, "--yes"], "clean")
    check(not orphan.exists(),
          "clean --yes (%s) left the orphan blob:\n%s"
          % (impl.name, cleaned.stdout))
    check(not (destination / "files.db" / "ff" / "ff").exists(),
          "clean --yes (%s) left empty blob directories" % impl.name)
    check(len(blob_files(destination)) == len(referenced_before) - 1,
          "clean --yes (%s) removed a referenced blob" % impl.name)
    fsck = impl.run(["verify", destination])
    check(fsck.returncode == 0
          and re.search(r"Orphaned 0 Damaged 0 Missing 0", fsck.stdout),
          "fsck after clean (%s):\n%s\n%s"
          % (impl.name, fsck.stdout, fsck.stderr))


def case_clean_dry_run_deletes_nothing(context, impl):
    # Preview is the default and --dry-run spells it out: nothing is
    # deleted until --yes, and files that are not well-formed blobs
    # are reported and left alone even then. Node's clean drops its
    # options on the way through (BackupTarget.clean takes none), so
    # --dry-run deletes immediately, stray files included (known
    # divergence, XFAIL there; verified 2026-12-30).
    case_dir, destination = make_two_set_destination(
        context, impl, "clean-dry")
    orphan = plant_orphan_blob(destination)
    stray = destination / "files.db" / "stray.txt"
    stray.write_text("not a blob\n")

    preview = impl.run_expect_success(
        ["clean", destination, "--dry-run"], "clean --dry-run")
    check(orphan.exists() and stray.exists(),
          "clean --dry-run (%s) deleted something:\n%s"
          % (impl.name, preview.stdout))
    bare = impl.run_expect_success(["clean", destination], "clean")
    check(orphan.exists(),
          "bare clean (%s) deleted the orphan without --yes:\n%s"
          % (impl.name, bare.stdout))

    cleaned = impl.run_expect_success(["clean", destination, "--yes"], "clean")
    check(not orphan.exists(),
          "clean --yes (%s) left the orphan:\n%s"
          % (impl.name, cleaned.stdout))
    check(stray.exists(),
          "clean --yes (%s) deleted a stray non-blob file" % impl.name)


def case_clean_refuses_corrupt_index(context, impl):
    # A corrupt index means the reference set cannot be trusted, so
    # clean must refuse rather than guess. Node ignores the garbage
    # line and deletes the orphan anyway (known divergence, XFAIL
    # there; verified 2026-12-30).
    case_dir, destination = make_two_set_destination(
        context, impl, "clean-corrupt")
    orphan = plant_orphan_blob(destination)
    stamps = instance_stamps(destination, "alpha")
    index_path = destination / "backups" / ("alpha." + stamps[0])
    with open(index_path, "a", encoding="utf-8") as index_file:
        index_file.write("GARBAGE LINE\n")

    cleaned = impl.run(["clean", destination, "--yes"])
    check(cleaned.returncode != 0 and orphan.exists(),
          "clean (%s) with a corrupt index exited %d, orphan exists=%s:\n%s\n%s"
          % (impl.name, cleaned.returncode, orphan.exists(),
             cleaned.stdout, cleaned.stderr))


def case_rm_removes_entries_from_all_instances(context, impl):
    case_dir = context.fresh_dir("rm-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "alpha a\n")
    write_file(source / "sub" / "nested.txt", "nested\n")
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="alpha")
    write_file(source / "a.txt", "alpha a, longer\n")
    time.sleep(0.05)
    impl.backup(destination, source, set_name="alpha")
    stamps = instance_stamps(destination, "alpha")
    check(len(stamps) == 2, "expected 2 alpha instances, got %s" % stamps)
    nested_entry = [e for e in read_index_entries(destination, set_name="alpha")
                    if e["path"] == "sub/nested.txt"][0]
    nested_blob = blob_path_for(destination, nested_entry)

    # Preview first: explicit --dry-run for both, and for Blood the
    # bare form previews too (Node's bare rm prompts per entry).
    preview = impl.run_expect_success(
        ["rm", destination, "--dry-run", "sub/nested.txt"], "rm --dry-run")
    check("sub/nested.txt" in preview.stdout,
          "rm --dry-run (%s) did not list the entry:\n%s"
          % (impl.name, preview.stdout))
    if impl.name == "blood":
        bare = impl.run_expect_success(
            ["rm", destination, "sub/nested.txt"], "rm")
        check("WOULD REMOVE" in bare.stdout,
              "bare rm (blood) did not preview:\n%s" % bare.stdout)
    for stamp in stamps + ["current"]:
        paths = [e["path"] for e in
                 read_index_entries(destination, set_name="alpha", when=stamp)]
        check("sub/nested.txt" in paths,
              "rm preview (%s) already removed the entry from %s"
              % (impl.name, stamp))

    removed = impl.run_expect_success(
        ["rm", destination, "--yes", "sub/nested.txt"], "rm --yes")
    for stamp in stamps + ["current"]:
        paths = [e["path"] for e in
                 read_index_entries(destination, set_name="alpha", when=stamp)]
        check("sub/nested.txt" not in paths and "a.txt" in paths,
              "rm --yes (%s) left %s in %s" % (impl.name, paths, stamp))
    stats = index_stats(destination, set_name="alpha")
    check(stats["files"] == 1,
          "rm --yes (%s) left stale stats files=%s"
          % (impl.name, stats.get("files")))

    # Index mtimes stay at their instance timestamps, so ls by date
    # sorts in backup order (Blood sets them exactly; Node preserves
    # the original mtime, which is within a second or so).
    for stamp in stamps:
        index_path = destination / "backups" / ("alpha." + stamp)
        drift = abs(index_path.stat().st_mtime - stamp_epoch_seconds(stamp))
        check(drift < 5,
              "index %s (%s) mtime drifted %.3fs from its stamp"
              % (stamp, impl.name, drift))
    current_path = destination / "backups" / "alpha.current"
    drift = abs(current_path.stat().st_mtime
                - stamp_epoch_seconds(stamps[-1]))
    check(drift < 5,
          "current index (%s) mtime drifted %.3fs from newest stamp"
          % (impl.name, drift))

    # rm edits indexes only; the blob stays until clean.
    check(nested_blob.exists(),
          "rm --yes (%s) deleted the blob itself" % impl.name)
    restored = case_dir / "restored"
    impl.restore(destination, restored, set_name="alpha")
    check((restored / "a.txt").exists()
          and not (restored / "sub" / "nested.txt").exists(),
          "restore after rm (%s) has the wrong files" % impl.name)
    impl.run_expect_success(["clean", destination, "--yes"], "clean")
    check(not nested_blob.exists(),
          "clean after rm (%s) left the orphaned blob" % impl.name)
    fsck = impl.run(["verify", destination])
    check(fsck.returncode == 0
          and re.search(r"Orphaned 0 Damaged 0 Missing 0", fsck.stdout),
          "fsck after rm+clean (%s):\n%s\n%s"
          % (impl.name, fsck.stdout, fsck.stderr))


def case_rm_when_current_edits_newest_instance(context, impl):
    # --when current removes from the newest timestamped instance
    # and refreshes current from it; older instances keep the entry.
    # Node edits only the .current log itself, leaving every
    # timestamped instance untouched (known divergence, XFAIL there;
    # verified 2026-12-30).
    case_dir = context.fresh_dir("rm-current-" + impl.name)
    source = case_dir / "source"
    write_file(source / "a.txt", "alpha a\n")
    write_file(source / "sub" / "nested.txt", "nested\n")
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="alpha")
    write_file(source / "a.txt", "alpha a, longer\n")
    time.sleep(0.05)
    impl.backup(destination, source, set_name="alpha")
    stamps = instance_stamps(destination, "alpha")
    check(len(stamps) == 2, "expected 2 alpha instances, got %s" % stamps)

    impl.run_expect_success(
        ["rm", destination, "--set-name", "alpha", "--when", "current",
         "--yes", "sub/nested.txt"], "rm --when current --yes")
    newest_paths = [e["path"] for e in read_index_entries(
        destination, set_name="alpha", when=stamps[-1])]
    current_paths = [e["path"] for e in
                     read_index_entries(destination, set_name="alpha")]
    oldest_paths = [e["path"] for e in read_index_entries(
        destination, set_name="alpha", when=stamps[0])]
    check("sub/nested.txt" not in newest_paths
          and "sub/nested.txt" not in current_paths,
          "rm --when current (%s) left the entry in newest/current: %s / %s"
          % (impl.name, newest_paths, current_paths))
    check("sub/nested.txt" in oldest_paths,
          "rm --when current (%s) removed the entry from the older "
          "instance too" % impl.name)



# --------------------------------------------------------------------------
# Remote cases: servers on ephemeral ports, torn down reliably
# --------------------------------------------------------------------------

def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class RunningServer:
    """One implementation's server over a store directory, with an
    auth.json requiring the test access key."""

    def __init__(self, impl, destination, access_key="test-access-key",
                 scheme="http", extra_arguments=()):
        self.impl = impl
        self.destination = Path(destination)
        self.destination.mkdir(parents=True, exist_ok=True)
        (self.destination / "auth.json").write_text(json.dumps(
            {"keys": {access_key: {"userid": "alice",
                                   "allow": ["127.0.0.1"]}}}))
        self.access_key = access_key
        self.port = free_port()
        self.url = "%s://127.0.0.1:%d/" % (scheme, self.port)
        arguments = impl.command + ["server", str(self.destination),
                                    "--port", str(self.port),
                                    "--bind", "127.0.0.1"]
        if impl.name == "node" and scheme == "http":
            arguments.append("--http")
        arguments += [str(argument) for argument in extra_arguments]
        self.process = subprocess.Popen(
            arguments, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True)
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.process.poll() is not None:
                output = self.process.stdout.read()
                raise CaseFailure("server (%s) exited early:\n%s"
                                  % (impl.name, output))
            try:
                with socket.create_connection(("127.0.0.1", self.port),
                                              timeout=1):
                    return
            except OSError:
                time.sleep(0.1)
        self.stop()
        raise CaseFailure("server (%s) did not start listening" % impl.name)

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)


def case_remote_v1_blood_client_node_server(context, impls):
    """Blood client against a Node server (v1): backup, reuse,
    list, verify, restore; cat/rm/clean-preview refused cleanly;
    --require-v2 refuses; wrong key refused; the store the Node
    server wrote verifies locally with both implementations."""
    blood = impls["blood"]
    node = impls["node"]
    root = context.fresh_dir("remote-v1")
    source = make_basic_source(root / "source")
    destination = root / "destination"
    server = RunningServer(node, destination)
    try:
        key = ["--access-key", server.access_key]
        first = blood.run(["backup", server.url, "--source", source,
                           "--set-name", "test"] + key)
        check(first.returncode == 0,
              "v1 backup failed:\n%s\n%s" % (first.stdout, first.stderr))
        check("v1" in first.stderr,
              "v1 fallback was not loud:\n%s" % first.stderr)
        second = blood.run(["backup", server.url, "--source", source,
                            "--set-name", "test", "--verbose"] + key)
        check(second.returncode == 0 and "stored 0 new blobs" in second.stdout,
              "second v1 backup did not reuse:\n%s\n%s"
              % (second.stdout, second.stderr))
        listed = blood.run(["list", server.url, "--set-name", "test",
                            "--when", "current"] + key)
        check(listed.returncode == 0 and "notes.txt" in listed.stdout,
              "v1 list failed:\n%s\n%s" % (listed.stdout, listed.stderr))
        verified = blood.run(["verify", server.url, "--set-name", "test"] + key)
        check(verified.returncode == 0,
              "v1 verify failed:\n%s\n%s" % (verified.stdout, verified.stderr))
        output = root / "restored"
        restored = blood.run(["restore", server.url, "--set-name", "test",
                              "--output", output] + key)
        check(restored.returncode == 0,
              "v1 restore failed:\n%s\n%s" % (restored.stdout, restored.stderr))
        check_trees_match(source, output, "v1 restore")
        for command, extra in (("cat", ["notes.txt"]), ("rm", ["notes.txt"])):
            refused = blood.run([command, server.url, "--set-name", "test"]
                                + extra + key)
            check(refused.returncode != 0,
                  "v1 %s should refuse cleanly, exited 0:\n%s"
                  % (command, refused.stdout))
        preview = blood.run(["clean", server.url] + key)
        check(preview.returncode == 0 and "Dry run" in preview.stdout,
              "v1 clean preview failed:\n%s\n%s"
              % (preview.stdout, preview.stderr))
        cleaned = blood.run(["clean", server.url, "--yes"] + key)
        check(cleaned.returncode == 0 and "Cleaned" in cleaned.stdout,
              "v1 clean --yes failed:\n%s\n%s"
              % (cleaned.stdout, cleaned.stderr))
        required = blood.run(["list", server.url, "--require-v2"] + key)
        check(required.returncode != 0,
              "--require-v2 against a Node server should fail")
        wrong = blood.run(["list", server.url, "--access-key", "wrong-key"])
        check(wrong.returncode != 0, "wrong access key should fail")
    finally:
        server.stop()
    # The store on disk is a plain hash-v5 store (under alice/ for
    # the index, as Node lays out authenticated backups).
    check((destination / "backups" / "alice" / "test.current").is_file(),
          "Node server did not write alice/test.current")
    local = node.run(["verify", destination, "--set-name", "test",
                      "--userid", "alice", "--verbose"])
    check(local.returncode == 0 and "CORRUPT" not in local.stdout,
          "local Node verify of the remotely-written store failed:\n%s\n%s"
          % (local.stdout, local.stderr))



def case_remote_node_client_node_server(context, impls):
    """Node client against a Node server: backup, cat in order,
    rm/clean preview then --yes, no unauthenticated /dump, corrupt
    upload refused, and a server with no auth.json refuses to
    start (fail-closed)."""
    import urllib.error
    import urllib.request
    node = impls["node"]
    root = context.fresh_dir("remote-node")
    source = make_basic_source(root / "source")
    destination = root / "destination"
    server = RunningServer(node, destination)
    try:
        key = ["--access-key", server.access_key]
        backed_up = node.run(["backup", server.url, "--source", source,
                              "--set-name", "test"] + key)
        check(backed_up.returncode == 0,
              "node remote backup failed:\n%s\n%s"
              % (backed_up.stdout, backed_up.stderr))
        catted = node.run_bytes(["cat", server.url, "--set-name", "test",
                                 "notes.txt", "sub/nested.txt"] + key)
        expected = (source / "notes.txt").read_bytes() \
            + (source / "sub" / "nested.txt").read_bytes()
        check(catted.returncode == 0 and catted.stdout == expected,
              "node remote cat failed exit %d, %d bytes, stderr %r"
              % (catted.returncode, len(catted.stdout), catted.stderr))
        preview = node.run(["rm", server.url, "--set-name", "test",
                            "notes.txt"] + key)
        check(preview.returncode == 0 and "WOULD REMOVE" in preview.stdout,
              "node remote rm preview failed:\n%s\n%s"
              % (preview.stdout, preview.stderr))
        removed = node.run(["rm", server.url, "--set-name", "test",
                            "--yes", "notes.txt"] + key)
        check(removed.returncode == 0,
              "node remote rm --yes failed:\n%s\n%s"
              % (removed.stdout, removed.stderr))
        clean_preview = node.run(["clean", server.url] + key)
        check(clean_preview.returncode == 0
              and "WOULD REMOVE" in clean_preview.stdout,
              "node remote clean preview failed:\n%s\n%s"
              % (clean_preview.stdout, clean_preview.stderr))
        cleaned = node.run(["clean", server.url, "--yes"] + key)
        check(cleaned.returncode == 0 and "Cleaned 1" in cleaned.stdout,
              "node remote clean --yes failed:\n%s\n%s"
              % (cleaned.stdout, cleaned.stderr))
        # No unauthenticated /dump.
        try:
            urllib.request.urlopen(server.url + "dump", timeout=5)
            check(False, "unauthenticated /dump should be refused")
        except urllib.error.HTTPError as error:
            check(error.code == 403, "/dump status %d" % error.code)
        # A corrupt upload is refused and leaves no blob behind.
        login = urllib.request.urlopen(urllib.request.Request(
            server.url + "auth/login",
            data=server.access_key.encode(), method="POST"), timeout=5)
        token = login.msg
        content = b"upload me properly\n"
        digest = hashlib.sha256(content).hexdigest()
        headers = {"Authorization": "token " + token}
        try:
            urllib.request.urlopen(urllib.request.Request(
                server.url + "fs/put/%s/%d" % (digest, len(content)),
                data=gzip.compress(b"different content\n"),
                headers=headers, method="POST"), timeout=5)
            check(False, "corrupt upload should be refused")
        except urllib.error.HTTPError as error:
            check(error.code != 200, "corrupt upload status %d" % error.code)
        try:
            urllib.request.urlopen(urllib.request.Request(
                server.url + "fs/has/%s.0.%d" % (digest, len(content)),
                headers=headers), timeout=5)
            check(False, "refused upload left a blob behind")
        except urllib.error.HTTPError as error:
            check(error.code == 404, "has after refused upload %d" % error.code)
    finally:
        server.stop()
    # Fail-closed: no auth.json, no server.
    bare = root / "bare-destination"
    bare.mkdir(parents=True, exist_ok=True)
    refused = subprocess.run(
        node.command + ["server", str(bare), "--port", str(free_port()),
                        "--bind", "127.0.0.1", "--http"],
        capture_output=True, text=True, timeout=30)
    check(refused.returncode != 0 and "auth.json" in refused.stderr,
          "server without auth.json should refuse to start:\n%s\n%s"
          % (refused.stdout, refused.stderr))


def case_remote_v2_blood_client_blood_server(context, impls):
    """Blood client against a Blood server (v2): every command,
    batch backup with reuse, cat/rm/clean preview then --yes,
    auth refused with no/wrong key, --require-v2 satisfied, an
    aborted upload leaves no poisoned blob, a Node client fails
    cleanly (unsupported by design), and the store verifies
    locally afterwards. The server also refuses to start at all
    without auth.json (fail-closed, where Node fails open)."""
    blood = impls["blood"]
    node = impls["node"]
    root = context.fresh_dir("remote-v2")
    source = make_basic_source(root / "source")
    destination = root / "destination"
    # No auth.json: server must refuse, not serve wide open.
    unauthenticated = root / "unauthenticated"
    refused_start = blood.run(["server", unauthenticated,
                               "--port", str(free_port()),
                               "--bind", "127.0.0.1"], timeout=30)
    check(refused_start.returncode != 0
          and "auth.json" in refused_start.stderr,
          "v2 server without auth.json should refuse to start:\n%s\n%s"
          % (refused_start.stdout, refused_start.stderr))
    server = RunningServer(blood, destination)
    try:
        key = ["--access-key", server.access_key]
        first = blood.run(["backup", server.url, "--source", source,
                           "--set-name", "test", "--require-v2"] + key)
        check(first.returncode == 0 and "v2" in first.stderr,
              "v2 backup failed:\n%s\n%s" % (first.stdout, first.stderr))
        second = blood.run(["backup", server.url, "--source", source,
                            "--set-name", "test"] + key)
        check(second.returncode == 0 and "stored 0 new blobs" in second.stdout,
              "second v2 backup did not reuse:\n%s\n%s"
              % (second.stdout, second.stderr))
        listed = blood.run(["list", server.url] + key)
        check(listed.returncode == 0 and "Backup Set: test" in listed.stdout,
              "v2 list failed:\n%s\n%s" % (listed.stdout, listed.stderr))
        listed_files = blood.run(["list", server.url, "--set-name", "test",
                                  "--when", "current"] + key)
        check(listed_files.returncode == 0
              and "notes.txt" in listed_files.stdout,
              "v2 list --when failed:\n%s\n%s"
              % (listed_files.stdout, listed_files.stderr))
        verified = blood.run(["verify", server.url] + key)
        check(verified.returncode == 0 and "Damaged 0" in verified.stdout,
              "v2 fsck failed:\n%s\n%s" % (verified.stdout, verified.stderr))
        verified_set = blood.run(["verify", server.url, "--set-name",
                                  "test"] + key)
        check(verified_set.returncode == 0 and "0 bad" in verified_set.stdout,
              "v2 verify set failed:\n%s\n%s"
              % (verified_set.stdout, verified_set.stderr))
        catted = blood.run(["cat", server.url, "--set-name", "test",
                            "notes.txt"] + key)
        check(catted.returncode == 0 and catted.stdout == "hello backup\n",
              "v2 cat failed:\n%s\n%s" % (catted.stdout, catted.stderr))
        output = root / "restored"
        restored = blood.run(["restore", server.url, "--set-name", "test",
                              "--output", output] + key)
        check(restored.returncode == 0,
              "v2 restore failed:\n%s\n%s" % (restored.stdout, restored.stderr))
        check_trees_match(source, output, "v2 restore")
        # rm previews, then deletes under --yes; clean likewise.
        rm_preview = blood.run(["rm", server.url, "--set-name", "test",
                                "sub/*"] + key)
        check(rm_preview.returncode == 0
              and "WOULD REMOVE" in rm_preview.stdout,
              "v2 rm preview failed:\n%s\n%s"
              % (rm_preview.stdout, rm_preview.stderr))
        rm_yes = blood.run(["rm", server.url, "--set-name", "test",
                            "sub/*", "--yes"] + key)
        check(rm_yes.returncode == 0 and "Removed" in rm_yes.stdout,
              "v2 rm --yes failed:\n%s\n%s" % (rm_yes.stdout, rm_yes.stderr))
        clean_preview = blood.run(["clean", server.url] + key)
        check(clean_preview.returncode == 0
              and "WOULD REMOVE" in clean_preview.stdout,
              "v2 clean preview failed:\n%s\n%s"
              % (clean_preview.stdout, clean_preview.stderr))
        clean_yes = blood.run(["clean", server.url, "--yes"] + key)
        check(clean_yes.returncode == 0 and "Cleaned" in clean_yes.stdout,
              "v2 clean --yes failed:\n%s\n%s"
              % (clean_yes.stdout, clean_yes.stderr))
        verified_after = blood.run(["verify", server.url] + key)
        check(verified_after.returncode == 0
              and "Orphaned 0" in verified_after.stdout,
              "v2 fsck after rm/clean failed:\n%s\n%s"
              % (verified_after.stdout, verified_after.stderr))
        # Auth: no key and wrong key both refused.
        no_key = blood.run(["list", server.url])
        check(no_key.returncode != 0, "v2 list without a key should fail")
        wrong = blood.run(["list", server.url, "--access-key", "wrong-key"])
        check(wrong.returncode != 0, "v2 list with wrong key should fail")
        # Aborted upload: a partial batch frame must not leave a
        # blob (or temp file) under the claimed hash.
        import urllib.request
        login = urllib.request.Request(server.url + "v2/login",
                                       data=server.access_key.encode())
        token = urllib.request.urlopen(login, timeout=10).read().decode().strip()
        claimed_hash = "a" * 64
        body = ("%s 9 100\nshort" % claimed_hash).encode()
        with socket.create_connection(("127.0.0.1", server.port),
                                      timeout=10) as aborted:
            aborted.sendall(
                ("POST /v2/put-batch HTTP/1.1\r\nHost: x\r\n"
                 "Authorization: token %s\r\n"
                 "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                 "%x\r\n" % (token, len(body))).encode() + body + b"\r\n")
        time.sleep(0.5)
        leftovers = [path for path in blob_files(destination)
                     if claimed_hash[4:] in path.name
                     or "partial" in path.name]
        check(not leftovers,
              "aborted upload left files behind: %s" % leftovers)
        still_good = blood.run(["verify", server.url] + key)
        check(still_good.returncode == 0,
              "server did not survive aborted upload:\n%s\n%s"
              % (still_good.stdout, still_good.stderr))
        # Node client against a Blood server: unsupported by
        # design; it must fail, not half-work.
        node_attempt = node.run(["list", server.url,
                                 "--access-key", server.access_key],
                                timeout=60)
        check(node_attempt.returncode != 0,
              "Node client against v2 server should fail:\n%s\n%s"
              % (node_attempt.stdout, node_attempt.stderr))
    finally:
        server.stop()
    check((destination / "backups" / "alice" / "test.current").is_file(),
          "v2 server did not write alice/test.current")
    local = blood.run(["verify", destination])
    check(local.returncode == 0 and "Damaged 0" in local.stdout,
          "local verify of v2-written store failed:\n%s\n%s"
          % (local.stdout, local.stderr))



def make_self_signed_cert(directory, stem):
    """A self-signed server certificate (CA:FALSE leaf, usable as
    its own trust anchor) and key, via openssl."""
    cert = directory / (stem + "-cert.pem")
    key = directory / (stem + "-key.pem")
    completed = subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec",
         "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
         "-keyout", str(key), "-out", str(cert), "-days", "365",
         "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
         "-addext", "basicConstraints=critical,CA:FALSE",
         "-addext", "keyUsage=critical,digitalSignature",
         "-addext", "extendedKeyUsage=serverAuth"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    check(completed.returncode == 0,
          "openssl cert generation failed:\n%s" % completed.stderr)
    return cert, key


def case_remote_https(context, impls):
    """https for both protocols: Blood client to a Blood server
    with --tls-cert/--tls-key (v2) and to a Node --https server
    (v1), verifying against --tls-ca. A wrong CA, the system
    trust store (self-signed cert is not in it), and plain http
    to the https port are all refused, with no fallback."""
    if shutil.which("openssl") is None:
        raise CaseSkip("openssl not available to make a test certificate")
    blood = impls["blood"]
    node = impls["node"]
    root = context.fresh_dir("remote-https")
    source = make_basic_source(root / "source")
    cert, key = make_self_signed_cert(root, "server")
    wrong_cert, _wrong_key = make_self_signed_cert(root, "wrong")
    # Node's --cert is a filename prefix: <prefix>cert.pem and
    # <prefix>key.pem, which the names above already match.
    server = RunningServer(
        blood, root / "destination", scheme="https",
        extra_arguments=["--tls-cert", cert, "--tls-key", key])
    try:
        key_args = ["--access-key", server.access_key,
                    "--tls-ca", str(cert)]
        backup = blood.run(["backup", server.url, "--source", source,
                            "--set-name", "test", "--require-v2"]
                           + key_args)
        check(backup.returncode == 0 and "v2" in backup.stderr,
              "https v2 backup failed:\n%s\n%s"
              % (backup.stdout, backup.stderr))
        output = root / "restored"
        restored = blood.run(["restore", server.url, "--set-name", "test",
                              "--output", output] + key_args)
        check(restored.returncode == 0,
              "https v2 restore failed:\n%s\n%s"
              % (restored.stdout, restored.stderr))
        check_trees_match(source, output, "https v2 restore")
        verified = blood.run(["verify", server.url] + key_args)
        check(verified.returncode == 0 and "Damaged 0" in verified.stdout,
              "https v2 verify failed:\n%s\n%s"
              % (verified.stdout, verified.stderr))
        wrong_ca = blood.run(
            ["backup", server.url, "--source", source,
             "--access-key", server.access_key,
             "--tls-ca", str(wrong_cert)])
        check(wrong_ca.returncode != 0
              and "TLS handshake failed" in wrong_ca.stderr
              and "not falling back" in wrong_ca.stderr,
              "wrong --tls-ca should be refused without fallback:\n%s\n%s"
              % (wrong_ca.stdout, wrong_ca.stderr))
        system_roots = blood.run(
            ["list", server.url, "--access-key", server.access_key])
        check(system_roots.returncode != 0
              and "TLS handshake failed" in system_roots.stderr,
              "self-signed cert should fail system-root verification:\n%s\n%s"
              % (system_roots.stdout, system_roots.stderr))
        plain = blood.run(
            ["list", "http://127.0.0.1:%d/" % server.port,
             "--access-key", server.access_key])
        check(plain.returncode != 0,
              "plain http to an https server should fail:\n%s\n%s"
              % (plain.stdout, plain.stderr))
        # The server survived every refused handshake above.
        still_up = blood.run(["list", server.url] + key_args)
        check(still_up.returncode == 0,
              "https server did not survive refused handshakes:\n%s\n%s"
              % (still_up.stdout, still_up.stderr))
    finally:
        server.stop()
    node_server = RunningServer(
        node, root / "node-destination", scheme="https",
        extra_arguments=["--https", "--cert", str(root / "server-")])
    try:
        key_args = ["--access-key", node_server.access_key,
                    "--tls-ca", str(cert)]
        backup = blood.run(["backup", node_server.url, "--source", source,
                            "--set-name", "test"] + key_args)
        check(backup.returncode == 0 and "v1" in backup.stderr,
              "https v1 backup failed:\n%s\n%s"
              % (backup.stdout, backup.stderr))
        output = root / "node-restored"
        restored = blood.run(["restore", node_server.url,
                              "--set-name", "test",
                              "--output", output] + key_args)
        check(restored.returncode == 0,
              "https v1 restore failed:\n%s\n%s"
              % (restored.stdout, restored.stderr))
        check_trees_match(source, output, "https v1 restore")
    finally:
        node_server.stop()



# --------------------------------------------------------------------------
# CLI gap cases (2026-12-31): --subdir, list --since/--sources,
# aliases, --userid, backup --clean/--no-backup, --older-than,
# server --config/--cert/--https/--http.
# --------------------------------------------------------------------------

def make_subdir_source(root):
    write_file(root / "root.txt", "root\n")
    write_file(root / "sub" / "a.txt", "a\n")
    write_file(root / "sub" / "deep" / "c.txt", "c\n")
    write_file(root / "other" / "b.txt", "b\n")
    return root


def case_subdir(context, impl):
    case_dir = context.fresh_dir("subdir-" + impl.name)
    source = make_subdir_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.run_expect_success(
        ["backup", destination, "--set-name", "work",
         "--source", source, "--subdir", "sub"], "subdir backup")
    entries = read_index_entries(destination, "work")
    paths = sorted(entry["path"] for entry in entries)
    check(paths == ["sub", "sub/a.txt", "sub/deep", "sub/deep/c.txt"],
          "subdir index paths (%s): %r" % (impl.name, paths))
    restored = case_dir / "restored"
    impl.restore(destination, restored, set_name="work")
    check((restored / "sub" / "a.txt").read_text() == "a\n",
          "subdir restore missing sub/a.txt (%s)" % impl.name)
    check(not (restored / "root.txt").exists()
          and not (restored / "other").exists(),
          "subdir restore brought in files outside sub (%s)" % impl.name)
    # Global --subdir (before any --source) applies to every
    # source. Node parses it and silently drops it, backing up
    # everything (known divergence, XFAIL there).
    global_destination = case_dir / "global-destination"
    impl.run_expect_success(
        ["backup", global_destination, "--set-name", "work",
         "--subdir", "sub", "--source", source], "global subdir backup")
    global_paths = sorted(
        entry["path"] for entry in read_index_entries(global_destination, "work"))
    check(global_paths == paths,
          "global --subdir paths (%s): %r" % (impl.name, global_paths))
    # Escaping the source is refused, not followed.
    refused = impl.run(
        ["backup", case_dir / "escape-destination", "--set-name", "work",
         "--source", source, "--subdir", "../outside"])
    check(refused.returncode != 0,
          "--subdir ../outside should refuse (%s)" % impl.name)


def case_cross_subdir(context, writer, reader):
    case_dir = context.fresh_dir(
        "cross-subdir-%s-to-%s" % (writer.name, reader.name))
    source = make_subdir_source(case_dir / "source")
    destination = case_dir / "destination"
    writer.run_expect_success(
        ["backup", destination, "--set-name", "work",
         "--source", source, "--subdir", "sub"], "cross subdir backup")
    reader.verify_expect_clean(destination, set_name="work")
    restored = case_dir / "restored"
    reader.restore(destination, restored, set_name="work")
    check((restored / "sub" / "deep" / "c.txt").read_text() == "c\n",
          "cross subdir restore (%s -> %s)" % (writer.name, reader.name))
    check(not (restored / "root.txt").exists(),
          "cross subdir restore brought in root.txt (%s -> %s)"
          % (writer.name, reader.name))


def case_list_since_and_sources(context, impl):
    case_dir = context.fresh_dir("list-since-sources-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="work")
    listed = impl.run_expect_success(
        ["list", destination, "--set-name", "work",
         "--since", "2020-01-01", "--sources"], "list --since --sources")
    check("files" in listed.stdout and str(source) in listed.stdout,
          "list --since --sources output (%s):\n%s"
          % (impl.name, listed.stdout))
    future = impl.run_expect_success(
        ["list", destination, "--set-name", "work",
         "--since", "2999-01-01"], "list --since future")
    check("files" not in future.stdout,
          "list --since 2999 should show no instances (%s):\n%s"
          % (impl.name, future.stdout))
    current_sources = impl.run_expect_success(
        ["list", destination, "--set-name", "work",
         "--when", "current", "--sources"], "list current --sources")
    check(str(source) in current_sources.stdout
          and "notes.txt" not in current_sources.stdout,
          "list --when current --sources should show roots only (%s):\n%s"
          % (impl.name, current_sources.stdout))
    invalid = impl.run(
        ["list", destination, "--set-name", "work", "--since", "banana"])
    check(invalid.returncode != 0,
          "list --since banana should fail (%s)" % impl.name)


def case_flag_aliases(context, impl):
    case_dir = context.fresh_dir("aliases-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.run_expect_success(
        ["backup", destination, "--setname", "work",
         "--source", source, "--verify-and-compare"],
        "backup --setname --verify-and-compare")
    listed = impl.run_expect_success(
        ["list", destination, "--setname", "work", "--current"],
        "list --setname --current")
    check("notes.txt" in listed.stdout,
          "list --current output (%s):\n%s" % (impl.name, listed.stdout))
    stamps = [path.name.split(".", 1)[1]
              for path in (destination / "backups").glob("work.*")]
    stamp = [name for name in stamps if name not in ("current", "running")][0]
    restored = case_dir / "restored"
    impl.run_expect_success(
        ["restore", destination, "--setname", "work",
         "--instance", stamp, "--output", restored],
        "restore --instance")
    check_trees_match(source, restored, "restore --instance (%s)" % impl.name)


def case_userid(context, impl):
    case_dir = context.fresh_dir("userid-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="work")
    # Move the indexes under backups/alice/, the server layout.
    alice_dir = destination / "backups" / "alice"
    alice_dir.mkdir(parents=True)
    for index_file in (destination / "backups").glob("work.*"):
        index_file.rename(alice_dir / index_file.name)
    listed = impl.run_expect_success(
        ["list", destination, "--userid", "alice", "--set-name", "work"],
        "list --userid")
    check("files" in listed.stdout,
          "list --userid output (%s):\n%s" % (impl.name, listed.stdout))
    verified = impl.run(
        ["verify", destination, "--userid", "alice", "--set-name", "work"])
    check(verified.returncode == 0
          and not verify_reported_problem(verified),
          "verify --userid (%s):\n%s\n%s"
          % (impl.name, verified.stdout, verified.stderr))
    # Node ignores --userid for restore/cat/rm, so these fail
    # there looking at the top level (known divergence, XFAIL).
    catted = impl.run_bytes(
        ["cat", destination, "--userid", "alice", "--set-name", "work",
         "notes.txt"])
    check(catted.returncode == 0 and catted.stdout == b"hello backup\n",
          "cat --userid (%s) exit %d out %r"
          % (impl.name, catted.returncode, catted.stdout))
    restored = case_dir / "restored"
    impl.run_expect_success(
        ["restore", destination, "--userid", "alice", "--set-name", "work",
         "--output", restored], "restore --userid")
    check_trees_match(source, restored, "restore --userid (%s)" % impl.name)
    preview = impl.run_expect_success(
        ["rm", destination, "--userid", "alice", "--set-name", "work",
         "notes.txt"], "rm --userid preview")
    check("WOULD REMOVE" in preview.stdout and "notes.txt" in preview.stdout,
          "rm --userid preview (%s):\n%s" % (impl.name, preview.stdout))


def case_backup_clean_and_no_backup(context, impl):
    case_dir = context.fresh_dir("backup-clean-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="work")
    # Plant an orphan blob: a real blob copied under a fake hash
    # name is not well-formed content, so instead back up a file,
    # rm it from every instance, leaving its blob orphaned.
    write_file(source / "orphan.txt", "orphan content\n")
    impl.backup(destination, source, set_name="work")
    impl.run_expect_success(
        ["rm", destination, "--set-name", "work", "--yes", "orphan.txt"],
        "rm orphan.txt")
    (source / "orphan.txt").unlink()
    blobs_before = len(blob_files(destination))
    # --clean previews by default: orphan stays.
    preview = impl.run_expect_success(
        ["backup", destination, "--set-name", "work",
         "--source", source, "--clean"], "backup --clean preview")
    check("WOULD REMOVE" in preview.stdout or "Dry run" in preview.stdout,
          "backup --clean should preview (%s):\n%s"
          % (impl.name, preview.stdout))
    check(len(blob_files(destination)) == blobs_before,
          "backup --clean preview deleted blobs (%s)" % impl.name)
    # --clean --yes deletes the orphan before backing up. Node
    # calls clean() with no yes and previews regardless (known
    # divergence, XFAIL there).
    cleaned = impl.run_expect_success(
        ["backup", destination, "--set-name", "work",
         "--source", source, "--clean", "--yes"], "backup --clean --yes")
    check(len(blob_files(destination)) == blobs_before - 1,
          "backup --clean --yes should delete 1 orphan (%s): %d -> %d"
          % (impl.name, blobs_before, len(blob_files(destination))))
    # --no-backup --verify checks the existing instance and
    # writes no new one.
    stamps_before = sorted(
        path.name for path in (destination / "backups").glob("work.*"))
    verified = impl.run_expect_success(
        ["backup", destination, "--set-name", "work",
         "--no-backup", "--verify"], "backup --no-backup --verify")
    check("Verified" in verified.stdout,
          "--no-backup --verify output (%s):\n%s"
          % (impl.name, verified.stdout))
    stamps_after = sorted(
        path.name for path in (destination / "backups").glob("work.*"))
    check(stamps_before == stamps_after,
          "--no-backup wrote a new instance (%s)" % impl.name)


def case_older_than_refused(context, impl):
    case_dir = context.fresh_dir("older-than-" + impl.name)
    source = make_basic_source(case_dir / "source")
    destination = case_dir / "destination"
    impl.backup(destination, source, set_name="work")
    # --older-than was never implemented in Node either; both
    # refuse it loudly now.
    refused = impl.run(["clean", destination, "--older-than", "30d"])
    check(refused.returncode != 0 and "older-than" in refused.stderr,
          "--older-than should refuse loudly (%s) exit %d:\n%s\n%s"
          % (impl.name, refused.returncode, refused.stdout, refused.stderr))


def case_backup_config(context, impl):
    # .ddb.json in cwd drives a bare backup in both
    # implementations; --config names another file; CLI flags
    # override; missing explicit file and invalid config refuse.
    case_dir = context.fresh_dir("backup-config-" + impl.name)
    write_file(case_dir / "src" / "a.txt", "alpha\n")
    write_file(case_dir / "src" / "skip.log", "skip\n")
    write_file(case_dir / "src" / "sub" / "b.txt", "beta\n")
    write_file(case_dir / "other" / "c.txt", "gamma\n")
    write_file(case_dir / ".ddb.json",
               '{"destination": "dest", "setname": "cfgset",'
               ' "sources": [{"src": "src", "filters": ["-*.log"]}],'
               ' "filters": ["-sub"]}')
    impl.run_expect_success(["backup"], "backup from .ddb.json",
                            cwd=str(case_dir))
    index = (case_dir / "dest" / "backups" / "cfgset.current").read_text()
    check('"a.txt"' in index and "skip.log" not in index
          and "b.txt" not in index,
          ".ddb.json backup index wrong (%s):\n%s" % (impl.name, index))
    write_file(case_dir / "alt.json",
               '{"destination": "dest-alt", "setname": "altset",'
               ' "source": "src"}')
    impl.run_expect_success(
        ["backup", "--config", "alt.json", "--set-name", "cliset",
         "--source", str(case_dir / "other")],
        "backup --config with CLI override", cwd=str(case_dir))
    index = (case_dir / "dest-alt" / "backups"
             / "cliset.current").read_text()
    check('"c.txt"' in index and '"a.txt"' not in index,
          "--config CLI override index wrong (%s):\n%s"
          % (impl.name, index))
    missing = impl.run(["backup", "--config", "nope.json"],
                       cwd=str(case_dir))
    check(missing.returncode != 0,
          "missing explicit --config should refuse (%s)" % impl.name)
    write_file(case_dir / "bad.json", "{not json")
    bad = impl.run(["backup", "--config", "bad.json"], cwd=str(case_dir))
    check(bad.returncode != 0,
          "invalid --config should refuse (%s)" % impl.name)
    write_file(case_dir / "bad2.json", '{"sources": "src"}')
    bad2 = impl.run(["backup", "--config", "bad2.json"],
                    cwd=str(case_dir))
    check(bad2.returncode != 0,
          "structurally invalid --config should refuse (%s)" % impl.name)


def case_server_config_and_cert_spellings(context, impls):
    """Blood server --config (JSON, flags override) and Node's
    --cert/--https/--http spellings. Node has no --config at all
    (its parser ignores the flag), so this is Blood-only."""
    blood = impls["blood"]
    root = context.fresh_dir("server-config")
    source = make_basic_source(root / "source")
    destination = root / "destination"
    destination.mkdir(parents=True)
    (destination / "auth.json").write_text(json.dumps(
        {"keys": {"test-access-key": {"userid": "alice",
                                      "allow": ["127.0.0.1"]}}}))
    # Self-signed cert as <prefix>cert.pem/<prefix>key.pem.
    cert_prefix = root / "certs" / "ddb-"
    cert_prefix.parent.mkdir(parents=True)
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec",
         "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
         "-keyout", str(cert_prefix) + "key.pem",
         "-out", str(cert_prefix) + "cert.pem", "-days", "2",
         "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
         "-addext", "basicConstraints=critical,CA:FALSE",
         "-addext", "keyUsage=critical,digitalSignature",
         "-addext", "extendedKeyUsage=serverAuth"],
        check=True, capture_output=True, text=True)
    port = free_port()
    config_path = root / "server.json"
    config_path.write_text(json.dumps({
        "destination": str(destination),
        "port": port,
        "bind": "127.0.0.1",
        "cert": str(cert_prefix),
    }))
    process = subprocess.Popen(
        blood.command + ["server", "--config", str(config_path)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.time() + 30
        while True:
            if process.poll() is not None:
                raise CaseFailure(
                    "server --config exited early:\n%s"
                    % process.stdout.read())
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                check(time.time() < deadline,
                      "server --config did not start listening")
                time.sleep(0.1)
        url = "https://127.0.0.1:%d/" % port
        backed_up = blood.run(
            ["backup", url, "--source", source, "--set-name", "test",
             "--access-key", "test-access-key",
             "--tls-ca", str(cert_prefix) + "cert.pem"])
        check(backed_up.returncode == 0,
              "backup to --config/--cert https server failed:\n%s\n%s"
              % (backed_up.stdout, backed_up.stderr))
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
    check((destination / "backups" / "alice" / "test.current").is_file(),
          "config server did not write alice/test.current")
    # --http contradicting --cert refuses instead of serving plain.
    refused = subprocess.run(
        blood.command + ["server", str(destination), "--port",
                         str(free_port()), "--bind", "127.0.0.1",
                         "--http", "--cert", str(cert_prefix)],
        capture_output=True, text=True, timeout=30)
    check(refused.returncode != 0 and "--http" in refused.stderr,
          "--http with --cert should refuse:\n%s\n%s"
          % (refused.stdout, refused.stderr))


# --------------------------------------------------------------------------
# Case registry and runner
# --------------------------------------------------------------------------

# (name, kind, function) -- kind "single" runs once per implementation,
# "cross" runs writer->reader in both directions, "pair" runs once with
# both implementations (or twice with the same one if only one is given).
CASES = [
    ("basic backup/verify/restore", "single", case_basic_backup_verify_restore),
    ("large files", "single", case_large_files),
    ("dedup + second backup stores nothing", "single",
     case_dedup_and_second_backup_stores_nothing),
    ("excludes + include override", "single", case_excludes_and_include_override),
    ("multiple sources", "single", case_multiple_sources),
    ("backup comment", "single", case_backup_comment),
    ("verify compare", "single", case_verify_compare),
    ("backup verify", "single", case_backup_verify),
    ("cross multiple sources", "cross", case_cross_multiple_sources),
    ("cross backup comment", "cross", case_cross_backup_comment),
    ("glob anchoring gitignore-style", "single",
     case_glob_anchoring),
    ("verbose indicators", "single", case_verbose_indicators),
    ("incremental reuse + check-hash", "single",
     case_incremental_reuse_and_check_hash),
    ("verify/restore verbose", "single", case_verify_restore_verbose),
    ("restore mode and mtime", "single", case_restore_mode_and_mtime),
    ("ownership recorded and restored", "single",
     case_ownership_recorded_and_restored),
    ("restore directory mode and mtime", "single",
     case_restore_directory_mode_and_mtime),
    ("restore skips unchanged, heals changed", "single",
     case_restore_skips_unchanged_and_heals_changed),
    ("restore --force over source", "single",
     case_restore_force_over_source),
    ("restore filter", "single", case_restore_filter),
    ("list sets instances files", "single", case_list_sets_instances_files),
    ("list --when current all sets", "single",
     case_list_when_current_all_sets),
    ("cat files", "single", case_cat_files),
    ("cat blob with appended garbage", "single",
     case_cat_blob_with_appended_garbage),
    ("identical file heals appended-garbage blob", "single",
     case_identical_file_heals_appended_garbage_blob),
    ("verify fsck whole store", "single", case_verify_fsck),
    ("verify --when current all sets", "single",
     case_verify_when_current_all_sets),
    ("clean deletes orphans with --yes", "single",
     case_clean_deletes_orphans_with_yes),
    ("clean dry-run deletes nothing", "single",
     case_clean_dry_run_deletes_nothing),
    ("clean refuses corrupt index", "single",
     case_clean_refuses_corrupt_index),
    ("rm removes entries from all instances", "single",
     case_rm_removes_entries_from_all_instances),
    ("rm --when current edits newest instance", "single",
     case_rm_when_current_edits_newest_instance),
    ("modified/added/removed between backups", "single",
     case_modified_and_removed_between_backups),
    ("multiple sets and instances", "single", case_multiple_sets_and_instances),
    ("corrupt blob detected", "single", case_corrupt_blob_detected),
    ("missing blob detected", "single", case_missing_blob_detected),
    ("rerun self-heals missing blob", "single", case_rerun_self_heals_missing_blob),
    ("rerun self-heals truncated blob", "single",
     case_rerun_self_heals_truncated_blob),
    ("abort then rerun", "single", case_abort_then_rerun),
    ("hand-restore blob with gzip", "single", case_hand_restore_blob_with_gzip),
    ("index is human readable", "single", case_index_is_human_readable),
    ("newline in source path", "single", case_newline_in_source_path),
    ("cross newline in source path", "cross",
     case_cross_newline_in_source_path),
    ("GOLDEN cross backup/verify/restore", "cross",
     case_cross_backup_verify_restore),
    ("GOLDEN cross large files", "cross", case_cross_large_files),
    ("merge destinations by copying", "pair", case_merge_destinations),
    ("remote v1 blood client node server", "remote",
     case_remote_v1_blood_client_node_server),
    ("remote node client node server", "remote",
     case_remote_node_client_node_server),
    ("remote v2 blood client blood server", "remote",
     case_remote_v2_blood_client_blood_server),
    ("remote https blood and node servers", "remote",
     case_remote_https),
    ("subdir", "single", case_subdir),
    ("cross subdir", "cross", case_cross_subdir),
    ("list --since and --sources", "single", case_list_since_and_sources),
    ("flag aliases", "single", case_flag_aliases),
    ("userid", "single", case_userid),
    ("backup --clean and --no-backup", "single",
     case_backup_clean_and_no_backup),
    ("--older-than refused", "single", case_older_than_refused),
    ("backup .ddb.json config", "single", case_backup_config),
    ("server --config and --cert spellings", "remote",
     case_server_config_and_cert_spellings),
]

# Cases where an implementation is known to diverge from the manual /
# expected behaviour. A failure there is reported as XFAIL (expected),
# and a pass as XPASS so the divergence notice can be removed.
KNOWN_DIVERGENCES = {
    # Empty since 2026-12-31: Node ddb fixed the last divergences
    # (--comment "# undefined", global --subdir dropped and ../
    # followed, --userid ignored for restore/cat/rm, backup
    # --clean previewing under --yes, --older-than silently
    # ignored), so every case asserts the same behaviour for both
    # implementations.
}


def build_runs(implementations, only_text):
    """Expand the registry into concrete (label, callable, divergence) runs."""
    runs = []
    for case_name, kind, function in CASES:
        if only_text and only_text.lower() not in case_name.lower():
            continue
        if kind == "single":
            for impl in implementations:
                label = "%s [%s]" % (case_name, impl.name)
                divergence = KNOWN_DIVERGENCES.get((case_name, impl.name))
                runs.append((label, lambda ctx, f=function, i=impl: f(ctx, i),
                             divergence))
        if kind == "cross":
            if len(implementations) < 2:
                runs.append(("%s [needs both implementations]" % case_name,
                             None, None))
                continue
            for writer in implementations:
                for reader in implementations:
                    if writer is reader:
                        continue
                    label = "%s [%s -> %s]" % (case_name, writer.name, reader.name)
                    runs.append((label,
                                 lambda ctx, f=function, w=writer, r=reader: f(ctx, w, r),
                                 None))
        if kind == "remote":
            impls = {impl.name: impl for impl in implementations}
            if len(impls) < 2:
                runs.append(("%s [needs both implementations]" % case_name,
                             None, None))
                continue
            runs.append((case_name,
                         lambda ctx, f=function, i=impls: f(ctx, i), None))
        if kind == "pair":
            first = implementations[0]
            second = implementations[-1]
            label = "%s [%s + %s]" % (case_name, first.name, second.name)
            runs.append((label,
                         lambda ctx, f=function, a=first, b=second: f(ctx, a, b),
                         None))
    return runs


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Cross-implementation test suite for ddb (Node + Blood).")
    parser.add_argument("--blood", metavar="CMD",
                        help='command running the Blood ddb, e.g. ./ddb')
    parser.add_argument("--node", metavar="CMD",
                        help='command running Node ddb, e.g. "node /path/ddb.js"')
    parser.add_argument("--keep", action="store_true",
                        help="keep the temporary working directory")
    parser.add_argument("--only", metavar="TEXT",
                        help="only run cases whose name contains TEXT")
    parser.add_argument("--list", action="store_true",
                        help="list case names and exit")
    arguments = parser.parse_args(argv)

    if arguments.list:
        for case_name, kind, _function in CASES:
            print("%-45s %s" % (case_name, kind))
        return 0

    implementations = []
    if arguments.blood:
        implementations.append(Implementation("blood", arguments.blood))
    if arguments.node:
        implementations.append(Implementation("node", arguments.node))
    if not implementations:
        parser.error("give at least one of --blood or --node "
                     "(both, for the golden cross cases)")

    work_root = Path(tempfile.mkdtemp(prefix="ddb-cross-tests-"))
    print("Working directory: %s" % work_root)
    print("Implementations: %s"
          % ", ".join("%s (%s)" % (impl.name, " ".join(impl.command))
                      for impl in implementations))
    if len(implementations) < 2:
        print("NOTE: only one implementation given; golden cross cases "
              "will be skipped.")

    context = Context(work_root)
    runs = build_runs(implementations, arguments.only)
    passed = failed = skipped = known_divergences = 0
    failures = []

    for label, run_case, divergence in runs:
        if run_case is None:
            print("SKIP  %s" % label)
            skipped += 1
            continue
        try:
            run_case(context)
        except CaseSkip as error:
            print("SKIP  %s\n      %s" % (label, error))
            skipped += 1
            continue
        except Exception as error:  # CaseFailure or an unexpected error
            if divergence:
                print("XFAIL %s\n      known divergence: %s\n      %s"
                      % (label, divergence, error))
                known_divergences += 1
                continue
            print("FAIL  %s\n      %s" % (label, error))
            failures.append(label)
            failed += 1
            continue
        if divergence:
            print("XPASS %s\n      known divergence did not reproduce "
                  "this run (timing-dependent, or fixed -- if fixed, "
                  "remove it from KNOWN_DIVERGENCES)" % label)
            passed += 1
            continue
        print("PASS  %s" % label)
        passed += 1

    print()
    print("Passed %d, failed %d, known Node divergences %d, skipped %d, total %d"
          % (passed, failed, known_divergences, skipped, len(runs)))
    if failures:
        print("Failing cases:")
        for label in failures:
            print("  - %s" % label)

    if arguments.keep:
        print("Kept working directory: %s" % work_root)
    if not arguments.keep:
        shutil.rmtree(work_root, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
