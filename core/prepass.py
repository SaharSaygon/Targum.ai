"""Deterministic routing pre-pass (PHASE2_NOTES #11).

Runs BEFORE the agent loop. Diffs the Drive tree against the manifest by md5 —
cheap metadata, NO byte downloads, NO Opus, NO naming, NO skip-keyword logic —
and hands the loop a worklist of only NEW or CHANGED files. Unchanged files
(already translated, or deliberately skipped) drop out: absence from the worklist
IS the "unchanged" signal.

Layered so the decision logic is unit-testable without Drive/OAuth:
  - diff_tree(files, entries)        PURE — md5 diff via dedup.py, no I/O.
  - walk_tree(root, list_children)   recursion over an injected lister, no I/O of
                                     its own (the lister does the Drive calls).
  - build_worklist(root_folder_id)   wires the real drive lister + manifest.

The pre-pass is NAMING-BLIND and SKIP-BLIND: it never recognizes a course or a
"solution" file. A solved-homework file stays cheap because its bytes are
UNCHANGED (dedup), not because the pre-pass understands it. All semantic routing
(classify / translate / deliberate-skip) remains the agent loop's job.

md5-only by design: dedup.hash_dedup needs the content hash, which needs a
download — that would defeat the point for unchanged files. hash_dedup stays the
post-download authority INSIDE the loop (read_file_logic); the pre-pass uses the
md5 gates (md5_gate for translated, skip_unchanged for deliberate skips).
"""
from core import courses, dedup, drive, manifest


def walk_tree(root_folder_id, list_children, base_path=()):
    """Recurse the Drive tree from root, collecting every FILE (folders are
    traversed, not emitted).

    list_children(folder_id) -> list of child dicts {id, name, type, md5Checksum}
    (type is "folder"/"file"). Injected so tests can pass a mock tree.

    Returns [{id, name, parent_path, md5}], where parent_path is the list of Hebrew
    folder names from the first level down to the file's immediate parent, prefixed
    by base_path. The root folder's own name is NOT added here: a semester root's
    name is not a course, so build_worklist passes it as base_path only when the
    root is itself a course folder. The loop classifies course + type from
    parent_path + name."""
    files = []

    def rec(folder_id, path):
        for c in list_children(folder_id):
            if c["type"] == "folder":
                rec(c["id"], path + [c["name"]])
            else:
                files.append({
                    "id": c["id"],
                    "name": c["name"],
                    "parent_path": path,
                    "md5": c.get("md5Checksum"),
                    # freshness fallback for native Google files (md5 None)
                    "modified_time": c.get("modifiedTime"),
                })

    rec(root_folder_id, list(base_path))
    return files


def diff_tree(files, entries):
    """PURE md5 diff. Returns the worklist: the files that are NEW to the manifest
    or whose bytes CHANGED. A file is EXCLUDED (not in the worklist) iff the
    manifest already accounts for its current bytes — either translated and
    unchanged (dedup.md5_gate) or deliberately skipped and unchanged
    (dedup.skip_unchanged). Everything else (no entry, changed md5, or a
    not_translated_yet placeholder with no md5) goes in the worklist. A
    deliberately-skipped file that was RENAMED since (e.g. to add the לתרגם /
    "to_translate" override) counts as changed and is re-offered.

    Naming-blind, skip-blind, no I/O. `files` come from walk_tree; `entries` from
    manifest.load_log()."""
    worklist = []
    for f in files:
        fid, md5 = f["id"], f["md5"]
        if dedup.md5_gate(entries, fid, md5) is not None:
            continue   # already translated, bytes unchanged
        if dedup.skip_unchanged(entries, fid, md5, drive_name=f["name"]):
            continue   # deliberately skipped, bytes AND name unchanged
        if dedup.unsupported_unchanged(entries, fid, md5, drive_name=f["name"]):
            continue   # format can't be translated (yet), bytes AND name unchanged
        if md5 is None and dedup.modified_unchanged(
                entries, fid, f.get("modified_time"), drive_name=f["name"]):
            continue   # native Google file, untouched since last handled
        worklist.append({
            "file_id": fid,
            "name": f["name"],
            "parent_path": f["parent_path"],
        })
    return worklist


def root_base_path(root_name, mapping):
    """[root_name] when the scanned root IS a course folder (its name is an
    approved course mapping), else []. Without this, a course-folder root yields
    paths with no course segment and the loop can only guess the course from the
    filename — files that don't name it fall to General."""
    return [root_name] if root_name in mapping else []


def build_worklist(root_folder_id):
    """Wire the real Drive walk + manifest into diff_tree. Returns
    (worklist, total_files_scanned). The only function here that does I/O."""
    base = root_base_path(drive.folder_name(root_folder_id),
                          courses.load_courses())
    files = walk_tree(
        root_folder_id,
        lambda fid: drive.list_folder_children(fid, include_md5=True),
        base_path=base,
    )
    entries = manifest.load_log()
    return diff_tree(files, entries), len(files)
