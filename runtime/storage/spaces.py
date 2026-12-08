"""Other places that fill a developer's disk (space-watch): installers, Trash, Xcode leftovers, Docker."""
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import time

import tasks as T

MIB, GIB, DAY = 1 << 20, 1 << 30, 86400
INSTALLER_EXT = ('.dmg', '.pkg', '.mpkg', '.xip', '.iso')
INSTALLER_MIN_BYTES = 200 * MIB
INSTALLER_IDLE_DAYS = 7
TRASH_MIN_BYTES = GIB
DEVICE_SUPPORT_IDLE_DAYS = 30
ARCHIVE_AGE_DAYS = 90
XCODE_CAS_IDLE_DAYS = 7
XCODE_CAS_MIN_BYTES = 200 * MIB
GO_BUILD_MIN_BYTES = 5 * GIB
DEVICE_SUPPORT = ('iOS DeviceSupport', 'watchOS DeviceSupport', 'tvOS DeviceSupport', 'visionOS DeviceSupport')


def mounted_images(run=subprocess.run):
    """Disk images that are attached right now; their files must stay."""
    try:
        out = run(['/usr/bin/hdiutil', 'info', '-plist'], capture_output=True, timeout=30)
        return {image.get('image-path') for image in plistlib.loads(out.stdout).get('images', [])} if out.returncode == 0 else set()
    except (OSError, subprocess.SubprocessError, ValueError):
        return set()


DOWNLOADS_GRANT = '.local/state/dev-resource-guard/downloads-readable'


def downloads_readable(home):
    """Set once Downloads was read from the open panel; until then background runs never touch it,
    because reading it makes macOS ask the user and the run would wait for the answer."""
    return (Path(home) / DOWNLOADS_GRANT).exists()


def installers(home, now=None, mounted=None, foreground=False):
    """Big installer files at the top of Downloads (all ages; `idle` says whether one may be proposed)."""
    now = time.time() if now is None else now
    found = []
    if not foreground and not downloads_readable(home):
        return found
    grant = Path(home) / DOWNLOADS_GRANT
    try:
        entries = list(os.scandir(Path(home) / 'Downloads'))
    except OSError:
        grant.unlink(missing_ok=True)
        return found
    if foreground and not grant.exists():
        grant.parent.mkdir(parents=True, exist_ok=True)
        grant.touch()
    mounted = mounted_images() if mounted is None else mounted
    for entry in entries:
        if not entry.name.lower().endswith(INSTALLER_EXT) or entry.name.startswith('.'):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        size = st.st_size if entry.is_file(follow_symlinks=False) else (T.size(entry.path) or 0)
        if size < INSTALLER_MIN_BYTES:
            continue
        idle_days = (now - st.st_mtime) / DAY
        found.append(dict(path=entry.path, bytes=size, idle_days=idle_days, mounted=entry.path in mounted,
                          idle=idle_days >= INSTALLER_IDLE_DAYS and entry.path not in mounted, mtime=st.st_mtime))
    return found


def trash_size(home):
    """None when macOS does not let this process read the Trash."""
    trash = Path(home) / '.Trash'
    try:
        os.listdir(trash)
    except FileNotFoundError:
        return 0
    except OSError:
        return None
    return T.size(trash)


def device_support(home, now=None):
    now = time.time() if now is None else now
    found = []
    for folder in DEVICE_SUPPORT:
        base = Path(home) / 'Library/Developer/Xcode' / folder
        try:
            versions = [p for p in base.iterdir() if p.is_dir() and not p.is_symlink()]
        except OSError:
            continue
        for version in versions:
            try:
                latest = max([version.stat().st_mtime] + [c.stat().st_mtime for c in version.iterdir()])
            except OSError:
                continue
            found.append(dict(path=str(version), platform=folder.split()[0], version=version.name,
                              bytes=T.size(version) or 0, idle_days=(now - latest) / DAY, mtime=latest))
    return found


def archives(home, now=None):
    now = time.time() if now is None else now
    found = []
    for archive in (Path(home) / 'Library/Developer/Xcode/Archives').glob('*/*.xcarchive'):
        try:
            mtime = archive.stat().st_mtime
        except OSError:
            continue
        found.append(dict(path=str(archive), name=archive.stem, bytes=T.size(archive) or 0, age_days=(now - mtime) / DAY, mtime=mtime))
    return found


def containers(home, run=subprocess.run):
    """Docker and OrbStack disk images: sizes only, they clean them themselves."""
    found = []
    home = Path(home)
    orb_dirs = [p for p in (home / 'Library/Group Containers/HUAQ24HBR6.dev.orbstack', home / '.orbstack')
                if p.is_dir() and not p.is_symlink()]
    if orb_dirs:
        sizes = [T.size(p) for p in orb_dirs]
        known = [s for s in sizes if s is not None]
        found.append(dict(name='OrbStack', bytes=sum(known) if known else None,
                          note='请在 OrbStack 里清理不用的镜像和容器'))
    if Path('/Applications/Docker.app').exists():
        size = None
        docker = shutil.which('docker') or ('/usr/local/bin/docker' if os.path.exists('/usr/local/bin/docker') else None)
        if docker:
            try:
                out = run([docker, 'system', 'df', '--format', '{{json .}}'], capture_output=True, text=True, timeout=10)
                if out.returncode == 0:
                    size = sum(_parse_size(json.loads(line).get('Size', '0B')) for line in out.stdout.splitlines() if line.strip())
            except (OSError, subprocess.SubprocessError, ValueError):
                size = None
        found.append(dict(name='Docker', bytes=size,
                          note='请在 Docker 里清理不用的镜像和容器' + ('' if size is not None else '（Docker 没在运行，读不到大小）')))
    return found


def xcode_cas_stale(home, now=None, min_bytes=None):
    """Older Xcode CAS compiler cache partitions untouched while a newer sibling is active."""
    home = Path(home)
    now = time.time() if now is None else now
    min_bytes = XCODE_CAS_MIN_BYTES if min_bytes is None else min_bytes
    cas_roots = [home / 'Library/Developer/Xcode/DerivedData/CompilationCache.noindex']
    xcconfig = home / '.config/dev-resource-guard/xcode-global.xcconfig'
    try:
        for line in xcconfig.read_text().splitlines():
            key, _, val = line.partition('=')
            if key.strip() == 'COMPILATION_CACHE_CAS_PATH' and val.strip():
                cas_roots.append(Path(os.path.expanduser(val.strip())))
    except OSError:
        pass
    seen_roots, found = set(), []
    for cas_root in cas_roots:
        builtin = cas_root / 'builtin'
        if not builtin.is_dir() or builtin.is_symlink():
            continue
        real_builtin = os.path.realpath(builtin)
        if real_builtin in seen_roots:
            continue
        seen_roots.add(real_builtin)
        try:
            children = [p for p in builtin.iterdir()
                        if p.is_dir() and not p.is_symlink() and not p.name.startswith('.')]
        except OSError:
            continue
        if len(children) < 2:
            continue
        entries = []
        for child in children:
            try:
                latest = max([child.stat().st_mtime] + [c.stat().st_mtime for c in child.iterdir()])
                entries.append((child, latest))
            except OSError:
                continue
        if len(entries) < 2:
            continue
        entries.sort(key=lambda item: -item[1])
        active_name = entries[0][0].name
        for partition, latest in entries[1:]:
            idle_days = (now - latest) / DAY
            if idle_days < XCODE_CAS_IDLE_DAYS:
                continue
            bytes_ = T.size(partition) or 0
            if bytes_ < min_bytes:
                continue
            found.append(dict(path=str(partition), name=partition.name, active=active_name,
                              bytes=bytes_, idle_days=idle_days, mtime=latest))
    return found


def go_build_cache(home, min_bytes=None):
    """Oversized local Go build cache (rebuildable with `go build`/`go test`)."""
    home = Path(home)
    min_bytes = GO_BUILD_MIN_BYTES if min_bytes is None else min_bytes
    path = home / 'Library/Caches/go-build'
    env_file = home / 'Library/Application Support/go/env'
    try:
        for line in env_file.read_text().splitlines():
            key, _, value = line.partition('=')
            if key.strip() == 'GOCACHE' and value.strip():
                path = Path(os.path.expanduser(value.strip()))
    except OSError:
        pass
    if not path.is_dir() or path.is_symlink():
        return None
    real = os.path.realpath(path)
    if real.startswith('/Volumes/'):
        return None
    bytes_ = T.size(path) or 0
    if bytes_ < min_bytes:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    return dict(path=str(path), bytes=bytes_, mtime=mtime)


def _parse_size(text):
    units = {'B': 1, 'KB': 1e3, 'MB': 1e6, 'GB': 1e9, 'TB': 1e12, 'kB': 1e3}
    text = text.strip()
    for unit in sorted(units, key=len, reverse=True):
        if text.endswith(unit):
            try:
                return int(float(text[:-len(unit)]) * units[unit])
            except ValueError:
                return 0
    return 0
