"""Make the production release zip for engineering: python deploy/make_release.py [--out FOLDER] [--skip-tests]

Development and production are separate: we own the code and the repository; engineering only builds
and deploys, from a zip, without git. Releases follow engineering's numbering, steps of 0.05: 1.0, 1.05,
1.10 ... (project lead, 15 Dec 2026), each a git tag (v1.05) on the commit released. Tag the commit first; untagged, this script stops and prints
the next number and the commands to tag it. Then, from a clean checkout of the tagged commit, it:

1. exports that commit with git archive (only committed files; git writes the commit into VERSION) and
   writes the release number into RELEASE;
2. runs every offline test on that export (the same commands as CLAUDE.md), unless --skip-tests;
3. arranges it for production: compose.yaml at the top is the production one (deploy/compose.production.yaml,
   its image tagged with the release number), with .env.example, deploy.sh, backup.sh, twilio-fallback.xml
   and DEPLOY.md beside it. The staff-testing compose file and PC-only files are left out;
4. writes lspvoice-<release>.zip (one folder, lspvoice-<release>/) and prints its SHA-256.

Engineering unzips it on the VPS and runs ./deploy.sh in the folder (DEPLOY.md).
"""
import argparse
from decimal import Decimal
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

REPO = Path(__file__).resolve().parents[1]
VOICE_TESTS = ['test_pilot', 'test_claude', 'test_stages', 'test_harness', 'test_pilot_loop', 'test_dashboard',
               'test_flows', 'test_knowledge_edit', 'test_flow_edit', 'test_listening', 'test_auth']
BACKEND_TESTS = ['test_static_inventory', 'test_vouchers']
# deploy/ file -> where it goes at the top of the release
TOP_LEVEL = {'compose.production.yaml': 'compose.yaml', '.env.production.example': '.env.example',
             'deploy.sh': 'deploy.sh', 'backup.sh': 'backup.sh', 'twilio-fallback.xml': 'twilio-fallback.xml',
             'DEPLOY.md': 'DEPLOY.md'}
# Not for production: the staff-testing compose file and settings (replaced above), PC-only and
# development files, and this script.
LEFT_OUT = ['deploy', 'scripts', 'voice-agent/run.ps1', 'mock-backend/run.ps1', 'mock-backend/run.sh', 'CLAUDE.md']
EXECUTABLE = {'deploy.sh', 'backup.sh'}
UNRELEASED_TAG = 'image: lspvoice:unreleased'
RELEASE_TAG = re.compile(r'v(\d+\.\d+)')
STEP = Decimal('0.05')  # engineering's numbering: 1.0, 1.05, 1.10 ...


def git(*args):
    return subprocess.run(['git', *args], cwd=REPO, capture_output=True, check=True).stdout


def release_numbers(tags):
    """The release numbers of the release tags (v1.0, v1.05) among tags, as written, lowest first."""
    return sorted((m.group(1) for m in map(RELEASE_TAG.fullmatch, tags) if m), key=Decimal)


def next_release(tags):
    found = release_numbers(tags)
    return '1.0' if not found else f'{Decimal(found[-1]) + STEP:.2f}'


def release_of_head():
    """The release number of the commit checked out (its vX.Y tag), or None."""
    found = release_numbers(git('tag', '--points-at', 'HEAD').decode().split())
    return found[-1] if found else None


def export(commit, release, folder):
    """The commit as git archive gives it (VERSION filled in), unpacked into folder/lspvoice-<release>,
    with the release number written into RELEASE."""
    data = git('archive', '--format=tar', f'--prefix=lspvoice-{release}/', commit)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(folder, filter='data')
    root = folder / f'lspvoice-{release}'
    version = (root / 'VERSION').read_text(encoding='utf-8').strip()
    if not version.startswith(commit):
        raise SystemExit(f'VERSION says {version!r}, not {commit}: is VERSION export-subst in .gitattributes?')
    (root / 'RELEASE').write_bytes((release + '\n').encode())
    return root


def run_tests(root):
    with tempfile.TemporaryDirectory() as scratch:
        env = {**os.environ, 'LSPVOICE_PRIVATE_DIR': str(Path(scratch) / 'p'), 'LSPVOICE_RUNS_DIR': str(Path(scratch) / 'r'),
               'PYTHONDONTWRITEBYTECODE': '1'}
        for folder, tests in (('voice-agent', VOICE_TESTS), ('mock-backend', BACKEND_TESTS)):
            print(f'Testing {folder} on the export...', flush=True)
            result = subprocess.run([sys.executable, '-m', 'unittest', *tests], cwd=root / folder, env=env,
                                    capture_output=True, text=True)
            summary = [line for line in result.stderr.splitlines() if line.startswith(('Ran ', 'OK', 'FAILED'))]
            print('  ' + ', '.join(summary), flush=True)
            if result.returncode:
                print(result.stderr[-4000:], file=sys.stderr)
                raise SystemExit(f'{folder} tests failed: no release made.')


def arrange(root, release):
    """Put the production files at the top and leave out what production doesn't use."""
    deploy = root / 'deploy'
    for source, target in TOP_LEVEL.items():
        shutil.copyfile(deploy / source, root / target)
    compose = (root / 'compose.yaml').read_text(encoding='utf-8')
    if compose.count(UNRELEASED_TAG) != 1:
        raise SystemExit('compose.production.yaml has no "image: lspvoice:unreleased" line to tag.')
    (root / 'compose.yaml').write_bytes(compose.replace(UNRELEASED_TAG, f'image: lspvoice:{release}').encode())
    for name in LEFT_OUT:
        path = root / name
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()


def write_zip(root, out):
    out.mkdir(parents=True, exist_ok=True)
    target = out / f'{root.name}.zip'
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as z:
        for path in sorted(p for p in root.rglob('*') if p.is_file()):
            name = path.relative_to(root.parent).as_posix()
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o100755 if path.name in EXECUTABLE and path.parent == root else 0o100644) << 16
            z.writestr(info, path.read_bytes())
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--out', type=Path, default=REPO / 'build' / 'releases')
    parser.add_argument('--skip-tests', action='store_true')
    args = parser.parse_args()
    commit = git('rev-parse', 'HEAD').decode().strip()[:7]
    release = release_of_head()
    if not release:
        number = next_release(git('tag', '--list', 'v*').decode().split())
        raise SystemExit(f'Commit {commit} has no release number yet. The next one is {number}. Tag it, then run this again:\n'
                         f'  git tag -a v{number} -m "LSPvoice {number}"\n  git push origin v{number}')
    if git('status', '--porcelain', '--untracked-files=no').strip():
        print(f'Note: the checkout has uncommitted changes; release {release} is commit {commit} only.')
    with tempfile.TemporaryDirectory() as tmp:
        root = export(commit, release, Path(tmp))
        if not args.skip_tests:
            run_tests(root)
        arrange(root, release)
        target = write_zip(root, args.out.resolve())
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    print(f'Release {release} (commit {commit}): {target} ({target.stat().st_size // 1024} KB)\nSHA-256 {digest}')


if __name__ == '__main__':
    main()
