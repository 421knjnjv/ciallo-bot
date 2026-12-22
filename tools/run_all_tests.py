#!/usr/bin/env python3
"""Run each framework test module in its own process, then the emotion suite."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    root = Path(__file__).resolve().parents[1]
    python = [sys.executable, '-B']
    with tempfile.TemporaryDirectory(prefix='ciallo-tests-') as workspace:
        paths = [str(root), str(root / 'plugins' / 'emotion'), *sys.path]
        env = {
            'PATH': os.environ.get('PATH', os.defpath),
            'PYTHONPATH': os.pathsep.join(dict.fromkeys(path for path in paths if path)),
            'PYTHONDONTWRITEBYTECODE': '1',
            'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1',
            'TMPDIR': workspace,
            'HOME': workspace,
        }
        scripts = sorted((root / 'tests').glob('test_*.py'))
        commands = [(script.name, [str(script)]) for script in scripts]
        commands.append(('emotion', ['-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                                     str(root / 'plugins' / 'emotion' / 'tests')]))
        failures = []
        for label, arguments in commands:
            result = subprocess.run(python + arguments, cwd=workspace, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            print(f'{label}: {result.returncode}', flush=True)
            if result.returncode:
                failures.append(label)
                print(result.stdout, flush=True)
        print(f'{len(commands) - len(failures)}/{len(commands)} suites passed')
        return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(main())
