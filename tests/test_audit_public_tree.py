"""Release audit tests using disposable Git and export trees."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

AUDITOR = Path(__file__).resolve().parents[1] / 'tools' / 'audit_public_tree.py'


class PublicTreeTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        (self.root / 'README.md').write_text('Public source fixture\n', encoding='utf-8')
        (self.root / 'tools').mkdir()
        self.auditor = self.root / 'tools' / AUDITOR.name
        self.auditor.write_bytes(AUDITOR.read_bytes())

    def audit(self):
        return subprocess.run(
            [sys.executable, '-B', str(self.auditor), '--check-files', '--check-sensitive', '--strict'],
            cwd=self.root, env=self.env, capture_output=True, text=True, check=False)

    def test_initialized_worktree_ignores_only_root_metadata(self):
        subprocess.run(['git', 'init', '-q'], cwd=self.root, env=self.env, check=True)
        synthetic = 'sk-' + 'a' * 24
        (self.root / '.git' / 'fixture.txt').write_text(synthetic, encoding='utf-8')
        result = self.audit()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        (self.root / 'tools' / '.git').mkdir()
        (self.root / 'data').mkdir()
        (self.root / 'runtime.log').touch()
        result = self.audit()
        self.assertEqual(result.returncode, 1)
        for path in ('tools/.git', 'data:', 'runtime.log'):
            self.assertIn(path, result.stdout)
        self.assertNotIn('.git/fixture.txt', result.stdout)
        self.assertNotIn(synthetic, result.stdout)

    def test_export_checks_git_artifacts_and_credential_fields(self):
        self.assertEqual(self.audit().returncode, 0)
        (self.root / '.git').mkdir()
        (self.root / 'config.json').write_text(
            '{"llm": {"key": "fixture-value${ENV_NAME}"}}', encoding='utf-8')
        (self.root / 'linked.md').symlink_to('README.md')
        result = self.audit()
        self.assertEqual(result.returncode, 1)
        self.assertIn('.git:', result.stdout)
        self.assertIn('llm.key', result.stdout)
        self.assertIn('linked.md:', result.stdout)
        self.assertNotIn('fixture-value', result.stdout)


if __name__ == '__main__':
    unittest.main()
