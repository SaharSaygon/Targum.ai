"""walk_tree base_path: a course-folder root keeps its course segment.

Regression for the 2026-10-01 runs: root_folder_id pointed at the
שדות אלקטרומגנטיים course folder itself, walk_tree dropped the root's name, and
exam PDFs whose filenames don't name the course were routed to General.
Run: .venv/bin/python -m tests.test_prepass
"""
import unittest

from core import prepass

COURSE = "שדות אלקטרומגנטיים"
TREE = {
    "root": [{"id": "exams", "name": "מבחנים", "type": "folder"}],
    "exams": [{"id": "f1", "name": "2024 קיץ מועד ב.pdf", "type": "file",
               "md5Checksum": "m1"}],
}


def lister(fid):
    return TREE.get(fid, [])


class WalkTreeBasePath(unittest.TestCase):
    def test_default_omits_root(self):
        [f] = prepass.walk_tree("root", lister)
        self.assertEqual(f["parent_path"], ["מבחנים"])

    def test_base_path_prefixes_every_file(self):
        [f] = prepass.walk_tree("root", lister, base_path=[COURSE])
        self.assertEqual(f["parent_path"], [COURSE, "מבחנים"])

    def test_root_base_path_course_root(self):
        self.assertEqual(
            prepass.root_base_path(COURSE, {COURSE: "Electromagnetic Fields"}),
            [COURSE])

    def test_root_base_path_semester_root(self):
        self.assertEqual(
            prepass.root_base_path("סמסטר א", {COURSE: "Electromagnetic Fields"}),
            [])


class UnsupportedGate(unittest.TestCase):
    """Regression for the 2026-10-30 run: ten Systems Programming .zip files
    were never recorded, so every run re-offered them and --limit 10 never
    reached the other 36 worklist files."""
    FILES = [{"id": "z1", "name": "PS4 - code.zip", "parent_path": [],
              "md5": "m1"}]

    def _entry(self, **kw):
        e = {"drive_file_id": "z1", "drive_file_name": "PS4 - code.zip",
             "model": "unsupported", "source_md5": "m1", "md_path": None,
             "formats_version": prepass.dedup.FORMATS_VERSION}
        e.update(kw)
        return [e]

    def test_recorded_unsupported_dropped(self):
        self.assertEqual(prepass.diff_tree(self.FILES, self._entry()), [])

    def test_changed_bytes_reoffered(self):
        self.assertEqual(len(prepass.diff_tree(self.FILES, self._entry(source_md5="m0"))), 1)

    def test_renamed_reoffered(self):
        self.assertEqual(len(prepass.diff_tree(self.FILES, self._entry(drive_file_name="old.zip"))), 1)

    def test_older_formats_version_reoffered(self):
        self.assertEqual(len(prepass.diff_tree(
            self.FILES, self._entry(formats_version=prepass.dedup.FORMATS_VERSION - 1))), 1)


if __name__ == "__main__":
    unittest.main()
