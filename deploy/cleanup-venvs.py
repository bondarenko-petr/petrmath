#!/usr/bin/python3
"""Keep the active environment and two recorded successful predecessors.

Default is a preview. Runtime data and other applications are outside the scope.
"""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sys
import secrets

APP = Path('/srv/petrmath/app')
VENVS = Path('/srv/petrmath/venvs')
LOCK = Path('/srv/petrmath/deploy.lock')
PROC = Path('/proc')
SHA = re.compile(r'[0-9a-f]{40}\Z')
KEEP = 3


def valid_sha(value):
    if not SHA.fullmatch(value):
        raise ValueError('Expected an exact 40-character commit SHA')
    return value


def active_environment():
    if not (APP / '.venv').is_symlink():
        raise ValueError('The active .venv must be a symlink; refusing cleanup')
    active = (APP / '.venv').resolve(strict=True)
    if active.parent != VENVS or not SHA.fullmatch(active.name):
        raise ValueError('Active environment is outside the managed environment directory')
    if not (active / 'pyvenv.cfg').is_file():
        raise ValueError('Active environment has no pyvenv.cfg')
    return active


@contextlib.contextmanager
def deployment_lock(inherited=None):
    if inherited is not None:
        opened = os.fstat(inherited)
        expected = LOCK.stat()
        if (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError('Inherited descriptor does not refer to the deployment lock')
        fcntl.flock(inherited, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Do not unlock an inherited descriptor: the parent deployment still owns it.
        yield
    else:
        if LOCK.is_symlink() or not LOCK.is_file():
            raise ValueError('Deployment lock must already exist and must not be a symlink')
        with LOCK.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield


def environment_refs(text):
    prefix = re.escape(str(VENVS))
    return set(re.findall(prefix + r'/([0-9a-f]{40})(?=/|\s|\x00|$)', text))


def process_environments():
    if not PROC.is_dir():
        raise ValueError('/proc is unavailable; cannot check running processes')
    protected = set()
    observed = False
    for entry in PROC.iterdir():
        if not entry.name.isdigit():
            continue
        observed = True
        try:
            command = (entry / 'cmdline').read_bytes().decode(errors='replace').replace('\x00', ' ')
        except FileNotFoundError:
            continue
        except PermissionError as error:
            raise ValueError('Cannot inspect process ' + entry.name + '; cleanup refused') from error
        protected.update(environment_refs(command))
        # Resolve executables such as gunicorn, as well as native modules mapped by Python.
        executable = command.split(' ', 1)[0]
        if not re.search(r'python|uvicorn|gunicorn|celery|pip', command, re.I):
            continue
        try:
            protected.update(environment_refs((entry / 'maps').read_text(errors='replace')))
            protected.update(environment_refs((entry / 'environ').read_bytes().decode(errors='replace')))
        except FileNotFoundError:
            continue
        except PermissionError as error:
            # A different application's explicit interpreter cannot use our venv as its prefix.
            # Ambiguous interpreters fail closed instead of guessing that an environment is unused.
            if not (executable.startswith('/') and '/venv/' in executable and not executable.startswith(str(VENVS) + '/')):
                raise ValueError('Cannot inspect Python process ' + entry.name + '; cleanup refused') from error
    if not observed:
        raise ValueError('No processes visible in /proc; cleanup refused')
    return protected


def write_history(history):
    root_fd = os.open(VENVS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = '.successful-' + secrets.token_hex(12)
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=root_fd)
        with os.fdopen(fd, 'w') as stream:
            if os.geteuid() == 0:
                owner = os.fstat(root_fd)
                os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)
            json.dump({'successful': history[:64]}, stream)
            stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, '.successful.json', src_dir_fd=root_fd, dst_dir_fd=root_fd)
    finally:
        try: os.unlink(temporary, dir_fd=root_fd)
        except FileNotFoundError: pass
        os.close(root_fd)


def no_nested_mounts(folder):
    device = folder.stat().st_dev
    for root, dirs, _ in os.walk(folder, followlinks=False):
        for name in dirs:
            path = Path(root) / name
            if path.is_symlink():
                continue
            if path.stat().st_dev != device or path.is_mount():
                raise ValueError('Nested mount detected; cleanup refused: ' + str(path))


def run(args):
    if VENVS.is_symlink() or VENVS.resolve() != VENVS:
        raise ValueError('Managed directory must be a real canonical directory')
    if args.scheduled and (os.geteuid() != 0 or args.seed or args.record):
        raise ValueError('Scheduled cleanup requires root and an existing deployment history')
    with deployment_lock(args.lock_fd):
        active = active_environment()
        if args.expect_active and active.name != args.expect_active:
            raise ValueError('Active version changed; run a fresh preview')
        path = VENVS / '.successful.json'
        if path.is_symlink():
            raise ValueError('History must not be a symlink')
        history = json.loads(path.read_text())['successful'] if path.exists() else []
        for item in history:
            valid_sha(item)
        if args.record:
            if args.record != active.name:
                raise ValueError('Only the active checked deployment may be recorded')
            history = [args.record] + ([args.previous] if args.previous else []) + history
        history = list(dict.fromkeys([active.name] + args.seed + history))
        managed = {}
        for entry in VENVS.iterdir():
            if not SHA.fullmatch(entry.name):
                continue
            if entry.is_symlink() or not entry.is_dir() or entry.is_mount():
                raise ValueError('Unsafe managed entry: ' + str(entry))
            if not (entry / 'pyvenv.cfg').is_file():
                raise ValueError('Unknown directory without pyvenv.cfg: ' + str(entry))
            managed[entry.name] = entry
        available = [item for item in history if item in managed]
        # Record successful deployments even if process checks later block pruning.
        if args.apply:
            if not args.record and not args.expect_active and not args.scheduled:
                raise ValueError('Manual apply requires --expect-active')
            write_history(history)
        if len(available) < KEEP:
            print('No cleanup: fewer than three recorded available versions. Seed two known predecessors.')
            return []
        keep = set(available[:KEEP])
        protected = process_environments()
        keep.update(protected)
        candidates = sorted(set(managed) - keep)
        print('ACTIVE:', active.name)
        print('KEEP:', ', '.join(sorted(keep)))
        print('CANDIDATES:', len(candidates))
        for name in candidates:
            no_nested_mounts(managed[name])
            print(('DELETE' if args.apply else 'WOULD DELETE') + ': ' + str(managed[name]))
        reclaim = 0
        for name in candidates:
            for root, dirs, files in os.walk(managed[name], followlinks=False):
                reclaim += Path(root).lstat().st_blocks * 512
                for file in files:
                    reclaim += (Path(root) / file).lstat().st_blocks * 512
        print('Candidate disk space: %.2f GiB' % (reclaim / 1024**3))
        if not args.apply:
            print('PREVIEW ONLY: no files changed')
            return candidates
        if not shutil.rmtree.avoids_symlink_attacks:
            raise ValueError('This Python does not provide safe directory removal')
        # Preflight all candidates before deleting any. Keep the deploy lock throughout.
        root_fd = os.open(VENVS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in candidates:
                if active_environment() != active:
                    raise ValueError('Active version changed; stopping')
                if name in process_environments():
                    print('SKIP: now used by a running process: ' + name)
                    continue
                entry = managed[name]
                if entry.is_symlink() or entry.resolve() != VENVS / name:
                    raise ValueError('Environment path changed; stopping')
                anchored = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                current = entry.lstat()
                if (anchored.st_dev, anchored.st_ino) != (current.st_dev, current.st_ino):
                    raise ValueError('Managed directory changed; stopping')
                shutil.rmtree(name, dir_fd=root_fd)
        finally:
            os.close(root_fd)
        print('Cleanup finished; application data and other venv directories were not touched')
        return candidates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--scheduled', action='store_true')
    parser.add_argument('--seed', nargs='*', type=valid_sha, default=[])
    parser.add_argument('--expect-active', type=valid_sha)
    parser.add_argument('--record', type=valid_sha)
    parser.add_argument('--previous', type=valid_sha)
    parser.add_argument('--lock-fd', type=int)
    args = parser.parse_args()
    try:
        run(args)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('CLEANUP REFUSED: ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
