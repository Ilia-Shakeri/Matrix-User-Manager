import io
import tarfile
import unittest
import zipfile

from tools.check_release import check_archive, release_section


class ReleaseTests(unittest.TestCase):
    def test_changelog_requires_one_real_date(self):
        heading = "## [3.0.0] - 2026-12-02\n"
        self.assertEqual(release_section(heading, "3.0.0").isoformat(), "2026-12-02")
        for invalid in ("## [3.0.0] - Unreleased\n", heading * 2, heading.replace("12-02", "02-30")):
            with self.subTest(changelog=invalid), self.assertRaises(ValueError):
                release_section(invalid, "3.0.0")

    def test_source_archive_must_match_each_tracked_file(self):
        files = {"CHANGELOG.md": b"dated release", "assets/menu.png": b"sample pixels"}
        for kind in ("zip", "tar.gz"):
            archive = self.make_archive(kind, files)
            with self.subTest(kind=kind):
                check_archive(archive, kind, files)
                for expected in ({}, {"CHANGELOG.md": files["CHANGELOG.md"]},
                                 {**files, "CHANGELOG.md": b"older release"}):
                    with self.assertRaises(ValueError):
                        check_archive(archive, kind, expected)

    @staticmethod
    def make_archive(kind, files):
        buffer = io.BytesIO()
        if kind == "zip":
            with zipfile.ZipFile(buffer, "w") as archive:
                for name, content in files.items():
                    archive.writestr("source/" + name, content)
        else:
            with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
                for name, content in files.items():
                    member = tarfile.TarInfo("source/" + name)
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
        return buffer.getvalue()
