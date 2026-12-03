"""Assemble our plugins from the checkout into one runnable tree: `python3 -IB dev/build.py DEST`.

The sources live in plugin-pack/ (hash-locked, so nothing may be written next to them). The tree is what the
test suite runs in and what a local Hermes links to: `DEST/<plugin>` has no packaging step left to do, except
the codemode wheels (`bash DEST/scripts/codemode-deps.sh hermes`).
"""
import os
from pathlib import Path
import runpy
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / 'plugin-pack'
LAYOUT = {name: 'sources/' + name for name in
          ('agents-board', 'cache-monitor', 'codemode', 'data-toolkit', 'heartbeat', 'keep-going', 'subagents', 'workflows')} | {
    'soulcomposer': 'sources/soul-composer',
    'compaction/plugin': 'sources/compaction',
    'recall/plugin': 'sources/recall',
    'recall/hermes_recall': 'services/recall/hermes_recall',
    'harnessrunner': 'standalone/harness-runner/harnessrunner',
}


def copy_sources(stage):
    skip = shutil.ignore_patterns('__pycache__', '.DS_Store')
    shutil.copytree(ROOT / 'dev', stage, ignore=skip)
    (stage / 'build.py').unlink()
    for name, source in LAYOUT.items():
        shutil.copytree(PACK / source, stage / name, ignore=skip, dirs_exist_ok=True)
    shutil.copy2(PACK / 'standalone/harness-runner/scripts/uc', stage / 'scripts/uc')


def build(dest):
    if dest.exists() and not (dest / 'scripts/hermes_runner.py').is_file():
        sys.exit(f'{dest} is not a tree built by this script; nothing replaced')
    pack = runpy.run_path(str(PACK / 'install.py'))
    pack['verify']()
    stage = dest.with_name(dest.name + '.new')
    shutil.rmtree(stage, ignore_errors=True)
    copy_sources(stage)
    progress = pack['pkg_progress'](None, dict(os.environ))
    (stage / 'workflows/vendor/pi-subagents/progress.js').write_bytes(progress)
    old = dest.with_name(dest.name + '.old')
    shutil.rmtree(old, ignore_errors=True)
    if dest.exists():
        dest.rename(old)
    stage.rename(dest)
    print(dest)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    build(Path(sys.argv[1]).absolute())
