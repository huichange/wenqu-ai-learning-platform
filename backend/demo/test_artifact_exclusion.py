import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zipfile

if __package__:
    from .server import _read_secret_file
else:
    from server import _read_secret_file


class ArtifactExclusionTests(unittest.TestCase):
    def test_git_excludes_runtime_artifacts_from_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

            def git(*args, check=True):
                return subprocess.run(
                    ["git", "-c", f"core.excludesFile={os.devnull}", *args],
                    cwd=repo, env=env, capture_output=True, check=check,
                )

            git("init", "--template=")
            shutil.copyfile(Path(__file__).resolve().parents[2] / ".gitignore",
                            repo / ".gitignore")
            samples, controls = set(), set()
            for stem in ("backend/demo/demo.db", "custom/data/tenant.db",
                         "custom/data/tenant.sqlite3", "data/store"):
                parent = Path(stem).parent
                (repo / parent).mkdir(parents=True, exist_ok=True)
                suffixes = (".session_secret", ".session_secret.tmp.123",
                            ".migration-backup-001", ".init.lock", ".instance.lock")
                for suffix in suffixes:
                    name = stem + suffix
                    (repo / name).write_bytes(b"SAMPLE-NOT-SECRET")
                    samples.add(name)
                    result = git("check-ignore", "-q", "--", name, check=False)
                    self.assertTrue(result.returncode == 0, f"未忽略样本：{name}")

                control = (parent / "include-me.txt").as_posix()
                (repo / control).write_bytes(b"include-me")
                controls.add(control)

            git("add", "--all")
            tree = git("write-tree").stdout.decode("ascii").strip()
            with zipfile.ZipFile(io.BytesIO(git("archive", "--format=zip", tree).stdout)) as archive:
                members = set(archive.namelist())
            self.assertTrue(controls.issubset(members))
            self.assertTrue(samples.isdisjoint(members))

    def test_crash_residue_is_not_a_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            formal = Path(tmp) / "tenant.db.session_secret"
            residue = formal.with_name(formal.name + ".tmp.123")
            residue.write_bytes(b"SAMPLE-NOT-SECRET" * 2)
            residue.chmod(0o600)
            self.assertTrue(_read_secret_file(str(formal)) is None)
            try:
                rejected = _read_secret_file(str(residue)) is None
            except RuntimeError:
                rejected = True
            self.assertTrue(rejected)


if __name__ == "__main__":
    unittest.main()
