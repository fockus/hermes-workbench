"""The runnable tree: every owner-authored plugin is in it, complete, and an unrelated folder is never replaced."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
LAYOUT = runpy.run_path(str(ROOT / 'dev/build.py'))['LAYOUT']


class DevBuild(unittest.TestCase):
    def test_layout_covers_every_packaged_plugin(self):
        rows = json.loads((ROOT / 'plugin-pack/catalog.json').read_text())['registrations']
        packaged = {r['path'] for r in rows if r['channel'] == 'packaged'}
        self.assertEqual(packaged - set(LAYOUT.values()), set())
        for path in packaged:
            self.assertTrue((ROOT / 'plugin-pack' / path / 'plugin.yaml').is_file(), path)

    def test_unrelated_folder_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / 'mine'
            dest.mkdir()
            (dest / 'keep').write_text('x')
            r = subprocess.run([sys.executable, '-IB', ROOT / 'dev/build.py', dest], capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual((dest / 'keep').read_text(), 'x')


if __name__ == '__main__':
    unittest.main()
