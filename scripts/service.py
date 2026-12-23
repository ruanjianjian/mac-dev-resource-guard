#!/usr/bin/env python3
"""Versioned, self-contained maintenance. Existing tools and leases stay intact."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'runtime/storage'))
from storage import GIB, Activity, StorageManager, atomic_json
from portable_config import configure
import agent_plan
import ask_tier
import auto_tier
import common
import emergency
import tiers_config
import watch
import toolcaches
import checkup
import mole
import plan as space_plan
import updater
from storage import Activity

LABELS = {'memory': 'local.dev-resource-guard.memory', 'storage': 'local.dev-resource-guard.storage',
          'watch': 'local.dev-resource-guard.watch'}   # only beside someone's own memory job that does not watch
# launchd wakes the storage job often; each part keeps its own pace inside tick_storage.
STORAGE_WAKE_SECONDS = 300
CACHE_INTERVAL = 12 * 3600
BUILD_MOVES_WHEN_LOW = 10   # build folders moved to the drive per round while below the warning line
# launchd jobs may not touch removable volumes; run through the app so macOS asks the user once for 资源看板.
APP_EXECUTABLE = 'Applications/资源看板.app/Contents/MacOS/ResourceDashboard'


def schedulers(home, kind):
    """Find both current and pre-existing jobs; never infer absence from our label."""
    result = []
    for directory in (home / 'Library/LaunchAgents', Path('/Library/LaunchAgents')):
        for path in directory.glob('*.plist'):
            try:
                body = plistlib.loads(path.read_bytes())
                args = body.get('ProgramArguments', [])
                text = ' '.join(args) + ' ' + body.get('Program', '')
                label = body.get('Label', '')
                matches = (kind != 'watch' and 'dev-' + kind in text or
                           kind == 'memory' and 'dev-idle-cleanup' in label or
                           label == LABELS[kind])
                if not matches:
                    continue
                loaded = subprocess.run(['launchctl', 'print', f'gui/{os.getuid()}/{label}'],
                                        capture_output=True).returncode == 0 if sys.platform == 'darwin' else False
                result.append({'label': label, 'path': str(path), 'loaded': loaded,
                               'interval': body.get('StartInterval'), 'ours': label == LABELS[kind],
                               'supported': kind == 'memory' and args[-1:] == ['tick'] and
                               any(Path(a).name in ('dev_memory.py', 'dev-memory', 'dev-memory.py') for a in args)})
            except (OSError, ValueError, TypeError):
                continue
    return result


def watches(job):
    """Whether a memory job also runs proactive-watch. 12-23: a job set up before the watch existed was kept as it was,
    the installation said 「active」, and nothing had watched the memory of that Mac since."""
    try:
        args = plistlib.loads(Path(job['path']).read_bytes()).get('ProgramArguments', [])
        for path in (Path(a) for a in args if Path(a).name in ('dev_memory.py', 'dev-memory', 'dev-memory.py', 'resource-guard-memory')):
            text = path.read_text(errors='replace')
            inner = re.findall(r'/[^\s\'"]+\.py', text) if text.startswith('#!/bin/sh') else []
            if any('proactive_watch(' in t for t in [text] + [Path(p).read_text(errors='replace') for p in inner]):
                return True
    except (OSError, ValueError, TypeError):
        pass
    return False


def keep_watching(home, runtime):
    """proactive-watch AC-09: the memory of this Mac is watched each minute whoever runs the memory job; a job of our
    own does it beside one that does not, and goes when it is no longer needed."""
    others = [j for j in schedulers(home, 'memory') if not j['ours']]
    if others and not any(watches(j) for j in others):
        return enable_job(home, 'watch', runtime)
    path = home / 'Library/LaunchAgents' / (LABELS['watch'] + '.plist')
    if path.is_file():
        try:
            stop_idle_job(f'gui/{os.getuid()}', LABELS['watch'])
        except ValueError:
            return {'kind': 'watch', 'removed': False}   # in the middle of its minute; both at once wait for each other
        path.unlink()
        return {'kind': 'watch', 'removed': True}
    return None


def state_root(home):
    return home / '.local/state/dev-resource-guard'


class Busy(ValueError):
    """Another run holds the lock; callers that wake on a timer skip quietly."""


@contextlib.contextmanager
def operation_lock(home, name):
    path = state_root(home) / (name + '.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy('维护或安装正在进行，请稍后重试')
        yield


@contextlib.contextmanager
def waiting_lock(home, name, wait=None, announce=print):
    """Like operation_lock, but waits for a background round to finish instead of failing at once,
    and says what it waits for. RESOURCE_GUARD_INSTALL_WAIT (seconds, default 15 minutes) bounds it."""
    wait = float(os.environ.get('RESOURCE_GUARD_INSTALL_WAIT', 900)) if wait is None else wait
    path = state_root(home) / (name + '.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        deadline, told = time.time() + wait, False
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise Busy('后台整理一直没结束，这次没有安装，原来的版本照常在用；稍后再运行一次安装命令即可')
                if not told:
                    doing = read_json(state_root(home) / auto_tier.WORKING).get('title') if (state_root(home) / auto_tier.WORKING).is_file() else None
                    announce('后台正在整理{}，等它做完再装（一般一两分钟）…'.format('：' + doing if doing else ''))
                    told = True
                time.sleep(2)
        yield


def adopt_config(home):
    """Reuse an unambiguous, validated existing slot root, pins and locks."""
    path = home / '.config/dev-resource-guard/config.json'
    if path.exists():
        configure(home)  # Reject invalid config, never silently replace it.
        return
    roots = set()
    for manifest in (home / '.local/state/dev-storage/slots').glob('*.json'):
        body = json.loads(manifest.read_text())
        cache = Path(body['cache_path'])
        key = body['key']
        if (cache.name != 'DerivedData' or cache.parent.name != key or
                len(key) != 64 or any(c not in '0123456789abcdef' for c in key) or
                cache.parents[1].name != 'xcode' or cache.parents[2].name != 'shared' or
                cache.resolve() != cache or not cache.is_relative_to(home)):
            raise ValueError('旧缓存槽路径无法验证，保留配置并停止接入')
        roots.add(str(cache.parents[3]))
    if len(roots) > 1:
        raise ValueError('存在多个缓存根，请明确配置 cache_root；未创建第二套缓存')
    cfg = {'cache_root': next(iter(roots))} if roots else {}
    old = home / '.local/bin/dev-storage'
    if roots and old.is_file():
        result = subprocess.run([str(old), 'status'], capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise ValueError('旧存储策略读取失败；未改写配置')
        status = json.loads(result.stdout)
        for key in ('target_free_gib', 'warning_free_gib', 'critical_free_gib', 'intermediate_budget_gib'):
            if key in status:
                cfg[key] = status[key]
    if not cfg:
        # A first install starts with the suggested target (about 20% of the disk), the same number the agent offers.
        capacity = shutil.disk_usage(home).total
        cfg = dict(space_plan.thresholds(space_plan.suggested_target(capacity)), intermediate_budget_gib=round(capacity / 2**30 * .1, 1))
    atomic_json(path, cfg)
    configure(home)


def install_runtime(home):
    """Immutable copy: running builds retain their original executable."""
    digest = hashlib.sha256()
    files = [p for p in sorted(ROOT.rglob('*')) if p.is_file() and
             not {'.git', '__pycache__'}.intersection(p.relative_to(ROOT).parts)]
    for path in files:
        digest.update(str(path.relative_to(ROOT)).encode()); digest.update(path.read_bytes())
    version = digest.hexdigest()[:20]
    target = home / '.local/share/dev-resource-guard/versions' / version
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(version + '.staging-' + str(os.getpid()))
        try:
            staging.mkdir()
            for path in files:
                dest = staging / path.relative_to(ROOT)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
            os.rename(staging, target)
        finally:
            if staging.exists(): shutil.rmtree(staging)
    for name, script in [('storage', 'runtime/storage/cli.py'), ('memory', 'runtime/memory/scripts/dev_memory.py'), ('service', 'scripts/service.py')]:
        wrapper = home / '.local/bin' / ('resource-guard-' + name)
        header = '#!/bin/sh\n# Managed by mac-dev-resource-guard\n'
        if wrapper.is_symlink() or wrapper.exists() and not wrapper.read_text().startswith(header):
            raise ValueError('同名命令属于其他工具，保留：' + str(wrapper))
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        temp = wrapper.with_suffix('.new')
        temp.write_text(header + 'exec ' + shlex.quote(sys.executable) + ' ' + shlex.quote(str(target/script)) + ' "$@"\n')
        temp.chmod(0o755); os.replace(temp, wrapper)
        alias = home / '.local/bin' / ('dev-' + name)
        if name != 'service' and not alias.exists() and not alias.is_symlink():
            alias.symlink_to(wrapper)
    return target


def stop_idle_job(domain, label):
    # Disable future dispatch first; disable does not terminate a running job.
    subprocess.run(['launchctl','disable',domain+'/'+label],check=True,capture_output=True)
    probe = subprocess.run(['launchctl','print',domain+'/'+label],capture_output=True,text=True)
    if probe.returncode or re.search(r'^\s*pid = \d+',probe.stdout,re.M):
        subprocess.run(['launchctl','enable',domain+'/'+label],check=True,capture_output=True)
        raise ValueError('旧维护本轮仍在运行，保留并恢复调度；结束后重新完成安装即可迁移')
    result = subprocess.run(['launchctl','bootout',domain+'/'+label],capture_output=True)
    if result.returncode:
        subprocess.run(['launchctl','enable',domain+'/'+label],check=True,capture_output=True)
        raise ValueError('旧调度退出未确认，原配置保留')


def enable_job(home, kind, runtime):
    existing = schedulers(home, kind)
    foreign = [j for j in existing if not j['ours']]
    if foreign:
        if not all(j['supported'] for j in foreign):
            raise ValueError('旧调度的自动清理范围无法确认，未报告安装完成：' + foreign[0]['label'])
        if not all(j['loaded'] for j in foreign):
            raise ValueError('发现未加载的旧调度，请核实后启用；未重复安装：' + foreign[0]['label'])
        return {'kind': kind, 'reused': foreign}
    label = LABELS[kind]
    path = home / 'Library/LaunchAgents' / (label + '.plist')
    domain = f'gui/{os.getuid()}'
    # launchd keeps a stable path; an atomic wrapper update affects only the next
    # invocation. In-flight work retains its immutable runtime and all locks.
    wrapper_tick = [str(home/'.local/bin/resource-guard-service'), 'tick-storage']
    app_tick = [str(home/APP_EXECUTABLE), '--run-tick']
    if kind == 'storage':
        command = app_tick if (home/APP_EXECUTABLE).is_file() else wrapper_tick
    elif kind == 'watch':
        command = [str(home/'.local/bin/resource-guard-service'), 'tick-watch']
    else:
        command = [str(home/'.local/bin/resource-guard-memory'), 'tick']
    body = dict(Label=label, ProgramArguments=command, StartInterval=STORAGE_WAKE_SECONDS if kind == 'storage' else 60,
                RunAtLoad=True, EnvironmentVariables={'HOME': str(home), 'PATH': os.environ.get('PATH', '/usr/bin:/bin:/usr/sbin:/sbin')},
                StandardOutPath='/dev/null', StandardErrorPath=str(state_root(home)/(kind+'-scheduler.err')))
    if kind == 'watch':
        body['Nice'] = 10   # it looks while the Mac is busiest: builds go first
    # Do not boot out a running job during an upgrade. It finishes with the old code.
    migrated = False
    if existing and existing[0]['loaded']:
        previous = plistlib.loads(path.read_bytes())
        if kind == 'storage' and previous.get('ProgramArguments') != command and previous.get('ProgramArguments') in (wrapper_tick, app_tick):
            # Our own job moving between the wrapper and the app launcher: reload only while idle.
            stop_idle_job(domain, label)
            migrated = True
        elif previous.get('ProgramArguments') != command:
            old_command = home/'.local/bin'/('dev-'+kind)
            old_args = [str(old_command), 'tick'] if kind=='memory' else [str(old_command),'maintain','--apply']
            relative = 'runtime/memory/scripts/dev_memory.py' if kind=='memory' else 'runtime/storage/cli.py'
            canonical = home/'.codex/skills/mac-dev-resource-guard'/relative
            lines = old_command.read_text().splitlines() if old_command.is_file() and not old_command.is_symlink() else []
            words = shlex.split(lines[1]) if len(lines)==2 and lines[0]=='#!/bin/sh' else []
            if (previous.get('ProgramArguments') != old_args or len(words)!=4 or words[0]!='exec' or
                    not Path(words[1]).name.startswith('python3') or words[2:]!=[str(canonical),'$@']):
                raise ValueError('同名调度不是可识别的公开旧版本，保留原维护')
            stop_idle_job(domain, label)
            migrated = True
        elif previous.get('StartInterval') != body['StartInterval']:
            # Same command, older pace (1.3 ran every 12 hours): reload only while idle.
            stop_idle_job(domain, label)
            migrated = True
        elif command == app_tick:
            # launchd holds a job to the signature its app had when it was registered: with the new build in place macOS
            # killed it at launch, round after round (12-22 one round lost, 12-23 until it was registered again).
            for wait in (2, 2, 2, 0):
                try:
                    stop_idle_job(domain, label)
                    migrated = True
                    body['EnvironmentVariables'] = previous.get('EnvironmentVariables', body['EnvironmentVariables'])
                    break
                except ValueError:   # a round that just woke up: it finds the lock taken and leaves
                    time.sleep(wait)
        if not migrated:
            return {'kind': kind, 'reused': existing}
    def write_plist(value):
        # A failed write must not truncate the last working schedule.
        temp = path.with_name(path.name + '.new-' + str(os.getpid()))
        try:
            temp.write_bytes(plistlib.dumps(value)); temp.chmod(0o600)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    try:
        if migrated:
            subprocess.run(['launchctl','enable',domain+'/'+label],check=True,capture_output=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_plist(body)
        result = subprocess.run(['launchctl', 'bootstrap', domain, str(path)], capture_output=True, text=True)
        if result.returncode:
            raise ValueError('定时维护加载失败：' + result.stderr.strip())
        if not any(j['loaded'] for j in schedulers(home, kind)):
            raise ValueError('无法确认定时维护已加载')
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if migrated:
            try:
                subprocess.run(['launchctl','enable',domain+'/'+label],check=True,capture_output=True)
                if path.read_bytes() != plistlib.dumps(previous):
                    write_plist(previous)
                subprocess.run(['launchctl','bootstrap',domain,str(path)],capture_output=True)
                if not any(j['loaded'] for j in schedulers(home, kind)):
                    raise ValueError('旧调度尚未恢复加载')
            except (OSError, ValueError, subprocess.SubprocessError) as restore_error:
                raise ValueError(f'{error}；恢复失败：{restore_error}') from error
        raise
    return {'kind': kind, 'loaded': True}


def activate(home):
    if sys.platform != 'darwin' or home.resolve() != Path.home().resolve():
        raise ValueError('自动维护仅能为当前 macOS 用户开启')
    with operation_lock(home, 'installation'):
        upgrading = (state_root(home)/'installation.json').is_file()
        adopt_config(home)
        tiers_config.migrate_scope(home)
        runtime = install_runtime(home)
        receipt = dict(schema=1, runtime=str(runtime), started=time.time(), status='configuring', jobs=[])
        atomic_json(state_root(home)/'installation.json', receipt)
        try:
            # An upgrade preserves pauses, including the pre-1.6 storage marker.
            if not upgrading:
                subprocess.run([sys.executable, str(runtime/'runtime/memory/scripts/dev_memory.py'), 'resume'],
                               check=True, capture_output=True)
            for kind in ('memory', 'storage'):
                receipt['jobs'].append(enable_job(home, kind, runtime))
            watching = keep_watching(home, runtime)
            if watching:
                receipt['jobs'].append(watching)
            receipt['status'] = 'active'
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            receipt.update(status='partial', error=str(error))
            raise
        finally:
            atomic_json(state_root(home)/'installation.json', receipt)
        return receipt


FAMILIES = {'managed': '固定构建缓存', 'existing-xcode': '已有 Xcode 缓存', 'build-slots': '构建槽',
            'xcode-projects': 'Xcode 默认编译目录'}


def tick_storage(home, now=None):
    """Each wake: 1.3 cache cleanup when 12 hours are due, then the tiers at their own pace, then (with the lock
    released, so the installer can take it) a once-a-day look for a new release."""
    now = time.time() if now is None else now
    # emergency-agent: first, and outside the storage lock, so a slow wake (as on a Mac that is swapping) never
    # holds up the one check that matters most then.
    emergency_result = None if (state_root(home)/'storage-paused').exists() else emergency_tick(home, now)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(operation_lock(home, 'periodic-storage'))
        except Busy:
            return {'status': 'busy', 'results': [], 'emergency': emergency_result}   # the previous wake is still working
        if (state_root(home)/'storage-paused').exists():
            receipt = {'status': 'paused', 'results': []}
        else:
            previous = read_json(state_root(home)/'automatic-storage.json')
            if previous and previous.get('status') not in ('running', 'disabled') and now - previous.get('at', 0) < CACHE_INTERVAL - 60:
                receipt = {'status': 'not-due', 'results': [], 'cache_status': previous.get('status')}
            else:
                receipt = clean_caches(home)
            if not (state_root(home)/'storage-paused').exists():
                tick_caches(home, now)
                tick_tiers(home, now)
                receipt['handed_moves'] = emergency_moves(home, now)
    receipt['emergency'] = emergency_result
    receipt['update'] = auto_update(home, now)
    return receipt


def emergency_tick(home, now):
    """emergency-agent: start the user's agent by itself when this Mac is about to choke. Never fails the wake.
    Its own lock: two wakes at once never start two agents."""
    try:
        settings = configure(home)
        cfg = tiers_config.load(home, owned=[settings.cache_roots[0], settings.state_root, state_root(home)])
        with operation_lock(home, 'emergency'):
            return emergency.tick(home, cfg, settings, now)
    except Busy:
        return None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        atomic_json(state_root(home)/'emergency-error.json', dict(at=now, error=str(error) or type(error).__name__))
        return None


def emergency_moves(home, now):
    """Moves an agent's run handed over because it could not reach the drive (agent-investigates AC-09). This wake
    is the App's, which macOS lets onto the drive. Never fails the wake."""
    try:
        settings = configure(home)
        cfg = tiers_config.load(home, owned=[settings.cache_roots[0], settings.state_root, state_root(home)])
        lock = state_root(home)/'dashboard'/'operation.lock'
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open('a') as busy:
            fcntl.flock(busy, fcntl.LOCK_EX)   # an agent's run may be applying its own decisions
            return emergency.handed_moves(home, cfg, settings, now)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        atomic_json(state_root(home)/'emergency-error.json', dict(at=now, error=str(error) or type(error).__name__))
        return None


def emergency_command(home, a):
    """`emergency show|stop|move|ask|lesson|done` are the agent's, inside a run; `run` is the background's;
    `now`, `status`, `on`, `off` are for people (and their agent in a chat)."""
    what = a.value
    target = a.more[0] if a.more else None
    if what in ('show', 'stop', 'move', 'ask', 'lesson', 'done', 'rule', 'propose', 'env'):
        folder = emergency.run_folder()
        if what == 'show':
            return emergency.show(folder, home)
        extra = {}
        if what == 'propose':
            extra = dict(rule=a.rule, rule_action=a.rule_action or a.decision or '', params=_parse_params(a))
        return emergency.decide(folder, what, target, why=a.why, note=a.decision if what in ('rule', 'env') else a.note,
                                summary=a.summary, cause=a.cause, need=a.need, when=a.when, then=a.then, replaces=a.replaces,
                                **extra)
    if what == 'status':
        state = emergency.load_state(home)
        cfg = tiers_config.load(home)
        return dict(on=cfg.get('emergency_agent', True), ready=emergency.readiness(home, cfg), running=emergency.running(state, time.time()),
                    agent_app=cfg.get('agent_app'), emergency_runner=cfg.get('emergency_runner'),
                    emergency_model=cfg.get('emergency_model'), consecutive_failures=state.get('consecutive_failures', 0),
                    last=state.get('last'), missed=state.get('missed'),
                    starts_today=len([t for t in state.get('starts', []) if time.time() - t < 86400]))
    if what == 'agent':
        settings = configure(home)
        owned = [settings.cache_roots[0], settings.state_root, state_root(home)]
        changes = {}
        if target is not None:
            changes['emergency_runner'] = None if target == 'auto' else target
        if getattr(a, 'model', None) is not None:
            changes['emergency_model'] = None if a.model in ('', 'default', 'auto-clear') else a.model
        cfg = tiers_config.update(home, changes, owned) if changes else tiers_config.load(home, owned=owned)
        return dict(agent_app=cfg.get('agent_app'), emergency_runner=cfg.get('emergency_runner'),
                    emergency_model=cfg.get('emergency_model'), ready=emergency.readiness(home, cfg))
    if what == 'proposals':
        return dict(items=emergency.open_proposals(home))
    if what in ('accept', 'reject'):
        if not target:
            raise ValueError('用法：emergency {} <提案ID>'.format(what))
        return emergency.decide_proposal(home, target, accept=(what == 'accept'))
    if what == 'open':
        return emergency.open_session(home)
    if what == 'login':
        return emergency.login(home)
    if what in ('on', 'off'):
        return {'emergency_agent': tiers_config.set_flag(home, 'emergency_agent', what == 'on')['emergency_agent']}
    settings = configure(home)
    cfg = tiers_config.load(home, owned=[settings.cache_roots[0], settings.state_root, state_root(home)])
    if what == 'now':
        return emergency.tick(home, cfg, settings, asked=True) or {'status': 'busy', 'message': '上一次告急处理还没结束'}
    if what == 'review':   # the user's question for the main agent (11-10)
        if not str(a.words or '').strip():
            raise ValueError('用法：emergency review --words "用户的问题"')
        return (emergency.tick(home, cfg, settings, asked=True, words=a.words.strip())
                or {'status': 'busy', 'message': '上一次处理还没结束，过一会儿再问'})
    if what == 'run':
        if target not in ('gemini', 'claude', 'codex') or not a.path:
            raise ValueError('用法：emergency run gemini|claude|codex --reason disk|memory|asked|daily|review --path <这次的目录>')
        return emergency.run(home, cfg, settings, a.reason or 'asked', a.path, target)
    raise ValueError('emergency 后面接 show / stop / move / ask / lesson / done / now / status / agent / proposals / accept / reject / open / login / on / off')


def watch_command(home, what):
    """proactive-watch AC-07: `watch status|on|off`. Off lets every queued job go at once."""
    if what in ('on', 'off'):
        tiers_config.set_flag(home, 'proactive_watch', what == 'on')
        if what == 'off':
            watch.tick(home)
    elif what not in (None, 'status'):
        raise ValueError('watch 后面接 status / on / off')
    return watch.status(home)


def auto_update(home, now=None, force=False, **hooks):
    """A broken settings file or a network hiccup never fails the storage tick."""
    try:
        enabled = tiers_config.load(home)['auto_update']
    except ValueError:
        enabled = tiers_config.DEFAULTS['auto_update']
    try:
        return updater.tick(home, enabled, now=now, force=force, **hooks).get('status')
    except (OSError, ValueError) as error:
        return 'error: {}'.format(error)


def read_json(path):
    try:
        return json.loads(path.read_text()) if path.is_file() else None
    except (OSError, ValueError):
        return None


def tick_tiers(home, now):
    """Auto and ask tiers (design C1-C6). Their failures land in their own receipts."""
    root = state_root(home)
    last = read_json(root/'tiers-last.json') or {}
    if now - last.get('at', 0) < last.get('interval_minutes', 30) * 60 - 30:
        return None
    empty = dict(schema=1, at=now, config_error=None, actions=[], kept=[], external_missing=[])
    try:
        settings = configure(home)
        cfg = tiers_config.load(home, owned=[settings.cache_roots[0], settings.state_root, root])
    except ValueError as error:
        atomic_json(root/'tiers-last.json', dict(at=now, interval_minutes=30))
        auto_tier.write_receipt(home, dict(empty, status='config_error', config_error=str(error)))
        import watch
        watch.config_trouble(home, error, now)   # 11-11: 17 hours of 「设置有误」 nobody heard about
        return 'config_error'
    atomic_json(root/'tiers-last.json', dict(at=now, interval_minutes=cfg['check_interval_minutes']))
    dashboard = root/'dashboard'/'operation.lock'
    dashboard.parent.mkdir(parents=True, exist_ok=True)
    with dashboard.open('a') as busy:
        try:
            fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            auto_tier.write_receipt(home, dict(empty, status='busy'))   # someone is cleaning by hand
            return 'busy'
        try:
            auto_tier.run(home, cfg, settings, now=now)
        except Exception as error:
            auto_tier.write_receipt(home, dict(empty, status='error', error=str(error) or type(error).__name__))
        if cfg['ask_enabled']:
            try:
                pending = ask_tier.refresh(home, cfg, settings, auto_tier.default_simctl, now=now)
                free = shutil.disk_usage(str(settings.volume)).free
                # learned-yes: a kind the user keeps saying yes to is done without asking, here when the disk is short.
                agent_plan.learn_yes(home, now)
                for kind in ('simulator-delete', 'task-delete'):
                    if ask_tier.auto_run(home, cfg, settings, auto_tier.default_simctl, kind, now=now,
                                         short_bytes=settings.warning_free_gib * GIB - free):
                        pending = ask_tier.refresh(home, cfg, settings, auto_tier.default_simctl, now=now)
                        free = shutil.disk_usage(str(settings.volume)).free
                # 11-18: what the user made a standing rule (shipped tasks, unused shared-cache versions) goes every
                # round, short of space or not.
                for kind in ('task-shipped', 'shared-caches'):
                    if ask_tier.run_policy(home, cfg, settings, auto_tier.default_simctl, kind, now=now):
                        pending = ask_tier.refresh(home, cfg, settings, auto_tier.default_simctl, now=now)
                        free = shutil.disk_usage(str(settings.volume)).free
                ask_tier.maybe_notify(home, pending, free, settings.critical_free_gib * GIB, now)
                (root/'ask-error.json').unlink(missing_ok=True)
            except Exception as error:
                atomic_json(root/'ask-error.json', dict(at=now, error=str(error) or type(error).__name__))
        try:
            refresh_plan(home, cfg, settings, now)
            (root/'plan-error.json').unlink(missing_ok=True)
        except Exception as error:
            atomic_json(root/'plan-error.json', dict(at=now, error=str(error) or type(error).__name__))
    return 'ran'


AGENT_REQUEST = 'agent-request.json'


def current_plan(home, cfg, settings, report=None, now=None):
    report = report or checkup.load_report(home)
    if report is None:
        return None
    pending = ask_tier.load(home, ask_tier.PENDING, ask_tier.empty_pending())
    external = cfg['external_root']
    ready = external is not None and auto_tier.volume_ready(external)
    free = shutil.disk_usage(str(settings.volume)).free
    return space_plan.build(home, cfg, settings, report, pending, free, ready, now=now)


def refresh_plan(home, cfg, settings, now):
    """Keep the checkup fresh, save the plan, and wake the agent only for the unexpected (agent-handoff AC-05)."""
    agent_plan.ensure_started(home, now)   # first-plan: the first review is due a week after this
    report = checkup.load_report(home)
    if report is None or now - report.get('at', 0) > 6 * 3600:
        report = checkup.scan(home, cfg, now=now)
    plan = current_plan(home, cfg, settings, report, now)
    space_plan.save(home, plan)
    notice = space_plan.agent_needed(home, plan, space_plan.growth(home, report, now), now, settings.critical_free_gib * GIB)
    if notice and notice['title'] == '磁盘快满了' and emergency.can_start(home, cfg):
        notice = None   # emergency-agent: the agent comes by itself, and says what it did
    if notice:
        atomic_json(state_root(home)/AGENT_REQUEST, dict(at=now, prompt=space_plan.AGENT_PROMPT, **notice))
        ask_tier.launch_app()
    return plan


def set_target(home, gib):
    """The user's one number (space-target-plan AC-01): warning = target, stop at 110%, critical at half."""
    value = float(gib)
    capacity = shutil.disk_usage(str(home)).total / GIB
    if not 5 <= value <= capacity * 0.9:
        raise ValueError('空间目标要在 5 GB 到 {:.0f} GB 之间'.format(capacity * 0.9))
    path = home / '.config/dev-resource-guard/config.json'
    body = json.loads(path.read_text()) if path.exists() else {}
    previous = dict(body)
    body.update(space_plan.thresholds(value))
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, body)
    try:
        configure(home)
    except ValueError:
        atomic_json(path, previous)
        raise
    return body


SKILL = 'mac-dev-resource-guard'
SKILL_MARKER = '.managed-by-resource-guard'
SKILL_SKIP = {'.git', '.github', 'tests', '__pycache__', '.DS_Store'}


def install_skill(home, source=ROOT):
    """agent-handoff AC-01: put the companion skill where Codex and Claude Code look, and keep it current.

    An older git clone with no local changes is backed up and replaced; one with changes is kept.
    """
    canonical = home / '.codex/skills' / SKILL
    notes = []
    if canonical.resolve() == Path(source).resolve():
        return notes
    if canonical.is_symlink() or canonical.exists() and not canonical.is_dir():
        return ['已有同名 skill 不是目录，保留未替换：' + str(canonical)]
    if canonical.is_dir() and not (canonical / SKILL_MARKER).exists():
        if not (canonical / '.git').exists():
            return ['已有同名 skill 不是本工具装的，保留未替换：' + str(canonical)]
        status = subprocess.run(['git', '-C', str(canonical), 'status', '--porcelain'], capture_output=True, text=True)
        if status.returncode or status.stdout.strip():
            return ['旧 skill 有本地改动，保留未替换：' + str(canonical)]
        backup = state_root(home) / 'skill-backups' / str(time.time_ns())
        backup.parent.mkdir(parents=True, exist_ok=True)
        os.rename(canonical, backup)
        notes.append('旧 skill 已备份到 ' + str(backup))
    canonical.parent.mkdir(parents=True, exist_ok=True)
    staged = canonical.with_name('.' + SKILL + '.new')
    if staged.exists():
        shutil.rmtree(staged)
    shutil.copytree(source, staged, symlinks=True, ignore=lambda folder, names: [n for n in names if n in SKILL_SKIP])
    (staged / SKILL_MARKER).write_text('installed {}\n'.format(time.strftime('%Y-%m-%d %H:%M')))
    old = canonical.with_name('.' + SKILL + '.old')
    if canonical.exists():
        os.rename(canonical, old)
    os.rename(staged, canonical)
    if old.exists():
        shutil.rmtree(old)
    claude = home / '.claude/skills' / SKILL
    if not claude.exists() and not claude.is_symlink():
        claude.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(canonical, claude)
    elif not (claude.is_symlink() and claude.resolve() == canonical.resolve()):
        notes.append('Claude Code 那边已有同名 skill，保留：' + str(claude))
    return notes


def prune_output(home, path):
    """The one delete the agent may ask for directly (agent-handoff AC-03): a rebuildable build folder, not in use."""
    import tasks as T
    from storage import Activity
    target = Path(path).expanduser()
    if target.is_symlink() or not target.is_dir():
        raise ValueError('只能删真实的构建产物目录：' + str(target))
    target = target.resolve()
    if target.name not in T.PRUNE_NAMES and not space_plan.is_build_output(target):
        raise ValueError('不在可重建产物名单里（{}，名字里带 DerivedData，或带 CACHEDIR.TAG 标记）：{}'.format('、'.join(T.PRUNE_NAMES), target))
    settings = configure(home)
    cfg = tiers_config.load(home, owned=[settings.cache_roots[0], settings.state_root, state_root(home)])
    roots = [Path(r['path']).resolve() for r in cfg['task_roots']] + [Path(r['external']) for r in cfg['task_roots'] if r['external']]
    if not any((p / '.git').exists() for p in target.parents) and not any(r in target.parents for r in roots):
        raise ValueError('既不在 git 工作区里，也不在任务目录里，保留：' + str(target))
    reasons = Activity.collect(settings.lease_root).reasons(target)
    if reasons:
        raise ValueError('正在使用，保留：' + '；'.join(reasons))
    size = T.size(target)
    T.remove_tree(target)
    auto_tier.append_log(home, dict(schema=1, at=time.time(), status='agent', actions=[
        dict(kind='prune', path=str(target), bytes=size or 0, result='done', reason='用户在对话里确认，由 agent 发起')]))
    return {'removed': str(target), 'bytes': size}


def current_target(home):
    """`target` with no number: what is set now, and what we would suggest for this disk."""
    settings = configure(home)
    return dict(target_gib=settings.warning_free_gib, stop_at_gib=settings.target_free_gib,
                critical_gib=settings.critical_free_gib,
                suggested_gib=space_plan.suggested_target(shutil.disk_usage(str(home)).total))


SWITCHES = {'caches': 'caches_enabled', 'clean': 'auto_enabled', 'update': 'auto_update', 'ask': 'ask_enabled'}
ON, OFF = ('on', 'yes', 'true', '1', '开'), ('off', 'no', 'false', '0', '关')


def setting_now(home, name, cfg=None):
    """One setting of 「帮你管着」 as people read it: the target in GB, or 开 / 关."""
    if name == 'target':
        return '{:g} GB'.format(configure(home).warning_free_gib)
    cfg = cfg or tiers_config.load(home)
    on = cfg['external_root'] is not None if name == 'external' else cfg[SWITCHES[name]]
    return '开' if on else '关'


# Switches that move others with them: turning 自动清理 on or off also turns 等你确认 on or off (checkup).
AFFECTS = {'clean': ('clean', 'ask')}


def change_setting(home, name, value, by='agent', why='', evidence=()):
    """settings-locks: the agent (or the user through it) changes one setting; a locked one only by the user."""
    if name not in agent_plan.SETTINGS:
        raise ValueError('没有这个设置：{}；可选：{}'.format(name, '、'.join(agent_plan.SETTINGS)))
    touched = AFFECTS.get(name, (name,))
    if by == 'agent':
        for each in touched:   # every setting this one moves must be free to change, not only the one named
            agent_plan.check_setting(home, each, why)
    before = {each: setting_now(home, each) for each in touched}
    if name == 'target':
        set_target(home, value)
    else:
        word = str(value).strip().lower()
        if word not in ON + OFF:
            raise ValueError('{} 只能设成 on 或 off'.format(name))
        settings = configure(home)
        owned = [settings.cache_roots[0], settings.state_root, state_root(home)]
        if name == 'ask':
            tiers_config.set_flag(home, 'ask_enabled', word in ON)
        elif word in ON:
            checkup.apply(home, [name], owned)
        else:
            checkup.turn_off(home, name, owned)
    for each in touched:
        agent_plan.note_setting(home, each, by, why, evidence, before=before[each], after=setting_now(home, each))
    return dict(setting=name, before=before[name], after=setting_now(home, name), by=by)


def _parse_params(a, include_stream=False):
    params = {'stream_hours': a.stream_hours} if include_stream and a.stream_hours else {}
    for pair in a.param or []:   # --param quiet_hours=2 (11-10: the rules' numbers, not only stream_hours)
        name, _, value = pair.partition('=')
        try:
            params[name.strip()] = float(value)
        except ValueError:
            raise ValueError('--param 要写成 名字=数字，比如 quiet_hours=2')
    return params or None


def plan_command(home, a):
    """`memory`, `rules`, `rule`, `keep`, `setting`: the plan and memory as agent capabilities (agent-plan epic)."""
    evidence = [e.strip() for e in a.evidence.split(',') if e.strip()]
    target = a.more[0] if a.more else None
    if a.by == 'user' and not a.words.strip():
        # --by user is the agent saying the user asked; their own words are the record of it.
        raise ValueError('用户亲口要求的改动要带上原话：--by user --words "…"')
    if a.action == 'rules':
        return agent_plan.describe(home)
    if a.action == 'review':
        if a.value in (None, 'show'):
            return agent_plan.review_packet(home)
        if a.value == 'done':
            if a.changed is None:
                raise ValueError('写明这次复查改没改计划：--changed yes 或 --changed no')
            return agent_plan.finish_review(home, a.changed == 'yes', a.summary or a.note)
        if a.value == 'scheduled':
            return agent_plan.note_schedule(home, target or '')
        if a.value == 'reopen':
            return agent_plan.reopen(home, a.why or a.words, by=a.by) or dict(status='not-settled')
        raise ValueError('review 只有 show、done、scheduled、reopen')
    if a.action == 'memory':
        if a.value in (None, 'list'):
            return dict(memories=agent_plan.memories(home, about=a.about, last=a.last or 30))
        if a.value != 'add':
            raise ValueError('memory 只有 list 和 add')
        return agent_plan.remember(home, a.kind or 'decision', a.about, note=a.note, words=a.words, path=a.path,
                                   decision=a.decision, source='chat' if a.words else 'agent')
    if a.action == 'rule':
        if target in ('lock', 'unlock'):
            return agent_plan.set_lock(home, a.value or '', target == 'lock', words=a.words, by=a.by)
        params = _parse_params(a, include_stream=True)
        entry = agent_plan.set_rule(home, a.value or '', target, by=a.by, why=a.why, evidence=evidence, params=params, words=a.words)
        if a.by == 'user':   # the user said it in so many words: one of their decisions
            agent_plan.remember(home, 'decision', a.value, decision='set', words=a.words, source='chat',
                                note='用户要求把「{}」设成{}'.format(agent_plan.RULES[a.value]['title'], agent_plan.ACTION_WORDS[target]))
        return entry
    if a.action == 'keep':
        if a.value == 'add' and target:
            entry = agent_plan.add_keep(home, target, a.why or a.words, by=a.by, evidence=evidence)
            if a.by == 'user':
                agent_plan.remember(home, 'decision', 'keep', decision='keep', path=entry['path'], words=a.words,
                                    source='chat', note='用户说先别动：' + entry['path'])
            return entry
        if a.value == 'remove' and target:
            return agent_plan.remove_keep(home, target, by=a.by, why=a.why or a.words)
        raise ValueError('用法：keep add <路径> --why 原因，或 keep remove <路径>')
    if target in ('lock', 'unlock'):
        return agent_plan.set_lock(home, a.value or '', target == 'lock', words=a.words, by=a.by)
    if target is None:
        raise ValueError('用法：setting <名字> <新值> --why 原因，或 setting <名字> lock / unlock')
    result = change_setting(home, a.value or '', target, by=a.by, why=a.why, evidence=evidence)
    if a.by == 'user' and result['before'] != result['after']:
        agent_plan.remember(home, 'decision', a.value, decision='switched', words=a.words, source='chat',
                            note='用户要求把「{}」从{}改成{}'.format(agent_plan.SETTINGS[a.value], result['before'], result['after']))
    return result


def guard_mole(home, remove=False):
    settings = configure(home)
    cfg = tiers_config.load(home, owned=[settings.cache_roots[0], settings.state_root, state_root(home)])
    return mole.guard(home, cfg, toolcaches.inspect(home, cfg['external_root'], sizes=False, touch_external=False), remove)


def tick_caches(home, now, launchctl=toolcaches.default_launchctl):
    """Shared build caches (toolchain-cache-takeover): keep the Xcode setting alive, move local caches to the drive."""
    try:
        settings = configure(home)
        cfg = tiers_config.load(home, owned=[settings.cache_roots[0], settings.state_root, state_root(home)])
    except ValueError:
        return None   # tick_tiers records the settings error
    try:
        if cfg['xcode_compile_cache']:
            toolcaches.ensure_env(home, launchctl)
        toolcaches.clear_leftovers(home)
        if not cfg['caches_enabled'] or cfg['external_root'] is None:
            return None
        activity = Activity.collect(settings.lease_root)
        actions = []
        plan = agent_plan.load(home)
        if agent_plan.action(plan, 'tool-caches') == 'move' and \
                any(row['status'] == 'local' for row in toolcaches.inspect(home, cfg['external_root'], sizes=False)):
            actions += toolcaches.take_over(home, cfg['external_root'], activity)
        # Below the warning line the space is needed now: several quiet build folders per round instead of one.
        low = shutil.disk_usage(str(settings.volume)).free < settings.warning_free_gib * GIB
        if agent_plan.action(plan, 'task-builds') == 'move':
            actions += toolcaches.take_over_builds(home, cfg['external_root'], cfg, activity, limit=BUILD_MOVES_WHEN_LOW if low else 1)
    except Exception as error:
        actions = [dict(kind='cache-move', path=str(cfg['external_root']), bytes=0, result='failed', reason=str(error) or type(error).__name__)]
    if actions:
        auto_tier.append_log(home, dict(schema=1, at=now, status='caches', actions=actions))
    return actions or None


def slot_cap(home, rule, settings):
    """build-slots: the cap the agent set, or a tenth of the disk (agent_plan.SLOT_SHARE)."""
    gib = rule['params'].get('max_gib') or 0
    return int(gib * GIB) if gib > 0 else int(shutil.disk_usage(str(settings.volume)).total * agent_plan.SLOT_SHARE)


def clean_caches(home):
    """1.3 cleanup of the managed slots and the existing Xcode caches; then (11-16) whole build slots no worktree
    needs any more, and the least used ones above the slot cap."""
    try:
        cfg = tiers_config.load(home)
    except ValueError as error:
        receipt = dict(at=time.time(), status='error', error=str(error), results=[])
        atomic_json(state_root(home)/'automatic-storage.json', receipt)
        return receipt
    rules = agent_plan.load(home)
    families = [('managed', lambda: StorageManager(configure(home))), ('existing-xcode', lambda: common.manager(home))]
    families = families if agent_plan.action(rules, 'xcode-intermediates') == 'clean' else []
    slots_on = agent_plan.action(rules, 'build-slots') == 'clean'
    if not cfg['auto_enabled'] or not (families or slots_on):
        receipt = dict(at=time.time(), status='disabled', results=[])
        atomic_json(state_root(home)/'automatic-storage.json', receipt)
        return receipt
    results = []

    def protected_activity(manager, collect=common.activity):
        activity = collect(manager.settings.lease_root)
        try:
            enabled = tiers_config.load(home)['auto_enabled']
        except ValueError:
            enabled = False
        if not enabled or (state_root(home)/'storage-paused').exists():
            activity.errors.append('automatic maintenance paused or configuration invalid')
        if agent_plan.load(home)['version'] != rules['version']:
            # The plan changed while cleaning (a new 「先别动」, say): stop here, the next round plans again.
            activity.errors.append('plan changed during cleanup')
        return activity

    for name, build in families:
        if (state_root(home)/'storage-paused').exists(): break
        started = time.time()
        # Each family stands alone: a failure is recorded for the dashboard, never hides the other.
        try:
            manager = build()
            manager.settings.normal_days = manager.settings.pressure_days = manager.settings.critical_days = 7
            plan = manager.plan(activity=common.activity(manager.settings.lease_root))
            for candidate in plan.get('candidates', []):
                keep = agent_plan.kept(rules, candidate['path'])
                if keep and candidate.get('decision') == 'eligible':
                    candidate.update(decision='kept', reasons=['先别动：' + (keep.get('why') or '计划里写着')])
            result = manager.apply(plan, activity_factory=lambda: protected_activity(manager), manual=True)
            results.append(dict(family=name, started=started, eligible_bytes=plan['eligible_accounting_bytes'], result=result))
        except common.CacheUnavailable as reason:
            results.append(dict(family=name, started=started, skipped=str(reason)))
        except Exception as error:
            results.append(dict(family=name, started=started, error=str(error) or type(error).__name__))
        atomic_json(state_root(home)/'automatic-storage.json', dict(at=time.time(), status='running', results=results))
    if slots_on and not (state_root(home)/'storage-paused').exists():
        started = time.time()
        try:
            manager = StorageManager(configure(home))
            rule = rules['rules']['build-slots']
            result = manager.reclaim_slots(cap_bytes=slot_cap(home, rule, manager.settings), min_age=rule['params']['min_hours'] * 3600,
                                           # 11-17: not common.activity — its 「any compile running」 kept every
                                           # slot on an acceptance Mac that always builds. A slot is built in
                                           # under its own lock; the lock, open files and command lines guard it.
                                           activity_factory=lambda: protected_activity(manager, Activity.collect),
                                           keep=lambda path: agent_plan.kept(rules, path))
            results.append(dict(family='build-slots', started=started, result=result))
            slots_total = result.get('total_bytes') or 0
        except Exception as error:
            results.append(dict(family='build-slots', started=started, error=str(error) or type(error).__name__))
            slots_total = None
        started = time.time()
        try:   # Xcode's own DerivedData (a Runner-… for every Flutter checkout): gone projects (11-17), and (11-18) the
            # least used above what the slots left of the one budget for both.
            manager = StorageManager(configure(home))
            root = common.standard_root(Path(home).resolve(), manager.settings)
            rule = rules['rules']['build-slots']
            budget = None if slots_total is None else max(0, slot_cap(home, rule, manager.settings) - slots_total)
            result = manager.reclaim_derived(root, activity_factory=lambda: protected_activity(manager, Activity.collect),
                                             keep=lambda path: agent_plan.kept(rules, path), cap_bytes=budget,
                                             min_age=rule['params']['min_hours'] * 3600)
            results.append(dict(family='xcode-projects', started=started, result=result))
        except common.CacheUnavailable as reason:
            results.append(dict(family='xcode-projects', started=started, skipped=str(reason)))
        except Exception as error:
            results.append(dict(family='xcode-projects', started=started, error=str(error) or type(error).__name__))
    errors = []
    for r in results:
        if r.get('error'):
            errors.append(FAMILIES[r['family']] + '：' + r['error'])
        elif r.get('result', {}).get('errors'):
            errors.append('{}：{} 项删除失败'.format(FAMILIES[r['family']], len(r['result']['errors'])))
    status = 'paused' if (state_root(home)/'storage-paused').exists() else 'error' if errors else 'busy' if any(r.get('result', {}).get('status')=='busy' for r in results) else 'complete'
    receipt = dict(at=time.time(), status=status, results=results)
    if errors:
        receipt['error'] = '；'.join(errors)
    atomic_json(state_root(home)/'automatic-storage.json', receipt)
    return receipt


def set_enabled(home, kind, enabled):
    info = state_root(home)/'installation.json'
    if not info.is_file(): raise ValueError('请先完成安装')
    runtime = Path(json.loads(info.read_text())['runtime'])
    if kind == 'memory':
        subprocess.run([sys.executable, str(runtime/'runtime/memory/scripts/dev_memory.py'), 'resume' if enabled else 'pause'],
                       check=True, capture_output=True)
    else:
        if any(not j['ours'] for j in schedulers(home, kind)):
            raise ValueError('现有磁盘调度属于原工具；请在原入口暂停，未覆盖或重复启动')
        paused = state_root(home)/'storage-paused'
        if enabled: paused.unlink(missing_ok=True)
        else: paused.touch()
    if enabled: enable_job(home, kind, runtime)


def integrate(home, project):
    project = project.expanduser().resolve(strict=True)
    if not project.is_dir(): raise ValueError('请选择项目目录')
    command = home / '.local/bin/resource-guard-storage'
    if not command.is_file(): raise ValueError('请先完成安装并开启维护')
    path = project / '.dev-resource-guard/xcode-build'
    header = '#!/bin/sh\n# Managed by mac-dev-resource-guard\n'
    content = header + 'exec ' + shlex.quote(str(command)) + ' xcode --worktree ' + shlex.quote(str(project)) + ' "$@"\n'
    if path.is_symlink() or path.parent.is_symlink() or path.exists() and path.read_text() != content:
        raise ValueError('项目已有不同构建入口，保留原文件')
    path.parent.mkdir(exist_ok=True)
    with path.open('w') as f: f.write(content)
    path.chmod(0o755)
    # Keep the local entry out of git status without editing the project's own .gitignore.
    ignore = path.parent / '.gitignore'
    if not ignore.exists() and not ignore.is_symlink():
        ignore.write_text('# Local build entry generated by mac-dev-resource-guard; not part of the project.\n*\n')
    atomic_json(state_root(home)/'project.json', dict(path=str(project), wrapper=str(path), at=time.time()))
    return {'path': str(project), 'wrapper': str(path)}


BUNDLE_ID = 'io.github.ruanjianjian.mac-dev-resource-guard.widget'


LSREGISTER = '/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister'
KEEP_BACKUPS = 3


def backup_path(home):
    """Where the replaced app goes. `.noindex` keeps Spotlight from listing an old copy as 资源看板, with no icon,
    and opening it instead of the installed one."""
    return state_root(home) / 'app-backups' / '{}.noindex'.format(time.time_ns())


def tidy_backups(home, keep=KEEP_BACKUPS, run=subprocess.run):
    """Old copies of the app: out of Spotlight and LaunchServices, and only the newest few kept. Returns what was removed."""
    folder = state_root(home) / 'app-backups'
    copies = sorted((p for p in folder.iterdir() if p.name.split('.')[0].isdigit()) if folder.is_dir() else [],
                    key=lambda p: int(p.name.split('.')[0]), reverse=True)
    removed = []
    for index, copy in enumerate(copies):
        run([LSREGISTER, '-u', str(copy)], capture_output=True)
        if index >= keep:
            shutil.rmtree(copy, ignore_errors=True)
            removed.append(copy)
        elif not copy.name.endswith('.noindex'):
            copy.rename(copy.with_name(copy.name + '.noindex'))
    return removed


def register_app(app, run=subprocess.run):
    """Tell LaunchServices about the new build, so Spotlight and Finder show its icon instead of a cached blank one."""
    os.utime(app)
    run([LSREGISTER, '-f', str(app)], capture_output=True)


def app_pids_by_bundle(run=subprocess.run):
    """The menu app as macOS knows it, whatever path or arguments it was started with (an older install,
    a moved app). The storage tick runs the same binary without becoming an app, so it is never listed."""
    pids = []
    try:
        found = run(['/usr/bin/lsappinfo', 'find', 'bundleid=' + BUNDLE_ID], capture_output=True, text=True,
                    errors='surrogateescape', timeout=10).stdout.split()
        for asn in (token for token in found if token.startswith('ASN:')):
            info = run(['/usr/bin/lsappinfo', 'info', '-only', 'pid', asn], capture_output=True, text=True,
                       errors='surrogateescape', timeout=10).stdout
            match = re.search(r'"?pid"?\s*=\s*(\d+)', info)
            if match:
                pids.append(int(match.group(1)))
    except (OSError, subprocess.SubprocessError):
        pass
    return pids


def menu_app_pids(executable, listing=None):
    """PIDs of the running menu app: exactly this executable, no arguments. The storage tick runs the same
    binary with --run-tick and is left alone. Matched here, not with pkill: one process whose command line
    holds half a character makes pkill's regex fail for the whole list, and the old app kept running."""
    if listing is None:
        listing = subprocess.run(['/bin/ps', '-axww', '-o', 'pid=,command='], capture_output=True, text=True,
                                 errors='surrogateescape', env=dict(os.environ, LC_ALL='en_US.UTF-8')).stdout or ''
    found = []
    for line in listing.splitlines():
        pid, _, command = line.strip().partition(' ')
        if pid.isdigit() and command.strip() == str(executable):
            found.append(int(pid))
    return found


def app_path(pid):
    """The executable a process runs, as ps prints it (UTF-8, so CJK paths read right)."""
    return subprocess.run(['/bin/ps', '-ww', '-o', 'comm=', '-p', str(pid)], capture_output=True, text=True,
                          errors='surrogateescape', env=dict(os.environ, LC_ALL='en_US.UTF-8')).stdout.strip()


def running_menu_apps(executable, home=None):
    """Every running menu app: by its exact path and by its bundle id. Given a home, a copy running from another
    home is left alone: an install into a throwaway home (the test suite) once quit the user's own app."""
    by_bundle = app_pids_by_bundle()
    if home is not None:
        mine = (str(Path(home)) + '/', '/Applications/')
        by_bundle = [pid for pid in by_bundle if app_path(pid).startswith(mine)]
    return sorted(set(menu_app_pids(executable)) | set(by_bundle))


def stop_menu_app(executable, wait=5.0, home=None):
    """Quit the running menu app and wait for it, so `open` starts the new build instead of reusing the old one."""
    def alive(pid):
        try:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return False   # our own child that has just exited
        except ChildProcessError:
            pass
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
    pids = running_menu_apps(executable, home)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        deadline = time.time() + wait
        while time.time() < deadline and any(alive(p) for p in pids):
            time.sleep(0.1)
        pids = [p for p in pids if alive(p)]
        if not pids:
            break
    return pids


CONSENT = 'consent.json'
YES, NO = ('yes', 'y', '1', 'true'), ('no', 'n', '0', 'false')


def consent_question(drive=None):
    """The one question at the first install (RAW-36): what turning everything on changes, in plain words."""
    lines = ['默认打开这几项：',
             '  · 共享构建缓存：各任务共用一份工具缓存，并打开 Xcode 编译缓存（在 ~/.zshenv 加一段带标记的设置，可一键还原）'
             + ('；任务目录里的 Xcode 构建产物也放到外接盘' if drive else '')]
    if drive:
        lines.append('  · 外接盘「{}」：缓存和构建产物放过去；空间不够时，闲置且改动都已推送的任务也整个挪过去'.format(drive))
    lines.append('（安全自动清理默认就开着：只清 7 天没用过的编译中间缓存，任务目录和模拟器不动。）')
    return '\n'.join(lines) + '\n同意吗？[Y/n] '


def ask_consent(home, drive=None, env=None, tty='/dev/tty', interactive=None):
    """Asked once, at the first install: 'yes' / 'no', 'decided' on upgrades, 'unasked' when nobody could answer.
    RESOURCE_GUARD_ENABLE=yes|no answers for an agent that asked the user in its chat."""
    env = os.environ if env is None else env
    path = state_root(home) / CONSENT
    if path.exists():
        return 'decided'
    cfg = tiers_config.load(home)
    if cfg['caches_enabled']:
        atomic_json(path, dict(consent=True, at=time.time(), how='already on'))
        return 'decided'
    value = env.get('RESOURCE_GUARD_ENABLE', '').strip().lower()
    if value in YES or value in NO:
        answer = value in YES
    else:
        # Only a person at a terminal is asked; an agent's captured output never waits on a prompt.
        if not (sys.stdout.isatty() if interactive is None else interactive):
            return 'unasked'
        try:
            with open(tty) as reply, open(tty, 'a') as screen:
                screen.write(consent_question(drive)); screen.flush()
                line = reply.readline()
                if not line:
                    return 'unasked'   # Ctrl-D or closed input is no answer, never a yes
                answer = line.strip().lower() not in NO
        except OSError:
            return 'unasked'
    atomic_json(path, dict(consent=answer, at=time.time()))
    return 'yes' if answer else 'no'


def enable_recommended(home, launchctl=toolcaches.default_launchctl, probe=auto_tier.external_access, kick=True, **scan):
    """After the user agreed: one checkup, then shared caches, cleanup and the drive (if one is plugged in) on."""
    settings = configure(home)
    owned = [settings.cache_roots[0], settings.state_root, state_root(home)]
    checkup.scan(home, tiers_config.load(home, owned=owned), **scan)
    cfg, notes = checkup.apply(home, ['caches', 'clean', 'external'], owned, probe=probe, launchctl=launchctl)
    on = [name for name, done in (('共享构建缓存', cfg['caches_enabled']), ('自动清理', cfg['auto_enabled'] and cfg['ask_enabled']),
                                  ('外接盘「{}」'.format(Path(toolcaches.volume_of(str(cfg['external_root'])) or '').name), cfg['external_root']))
          if done]
    atomic_json(state_root(home) / CONSENT, dict(consent=True, at=time.time(), applied=on))
    if kick:
        subprocess.run(['/bin/launchctl', 'kickstart', 'gui/{}/local.dev-resource-guard.storage'.format(os.getuid())], capture_output=True)
    return (['已打开：' + '、'.join(on)] if on else []) + notes


def update_now(home, fetch=None, run=subprocess.run):
    """`resource-guard-service update`: look now and, if a newer release exists, install it here in the foreground."""
    current = updater.installed(home)
    try:
        release = updater.latest(fetch) if fetch else updater.latest()
    except (OSError, ValueError, KeyError) as error:   # offline, rate-limited, no release yet
        return {'status': 'check-failed', 'version': current, 'message': '查不到新版本（没联网，或 GitHub 暂时连不上），仍是 {}；稍后再试。{}'.format(current, error)}
    if updater.version_tuple(release['version']) <= updater.version_tuple(current):
        return {'status': 'current', 'version': current, 'message': '已是最新：{}'.format(current)}
    print('正在更新到 {}：{}'.format(release['version'], release['summary'] or release['title']), flush=True)
    run(updater.command(release['tag']))
    now = updater.installed(home)
    done = updater.version_tuple(now) >= updater.version_tuple(release['version'])
    return {'status': 'installed' if done else 'failed', 'version': now,
            'message': '已更新到 {}'.format(now) if done else '没有更新成功，仍是 {}；原因见上面的输出'.format(current)}


def main():
    p=argparse.ArgumentParser(); p.add_argument('action', choices=['activate', 'tick-storage', 'tick-watch', 'integrate', 'plan', 'target', 'agent-app', 'mole-guard', 'prune', 'enable', 'update',
                                                                    'memory', 'rules', 'rule', 'keep', 'setting', 'review', 'emergency', 'watch', 'env'])
    p.add_argument('value', nargs='?', help='target: GB to keep free; agent-app: antigravity, claude or codex; mole-guard: remove; rule/setting: its name')
    p.add_argument('more', nargs='*', help='rule: new action, lock or unlock; setting: new value, lock or unlock; keep: the path')
    p.add_argument('--model', default=None, help='emergency agent: explicit model slug (e.g. gemini-2.5-pro, auto)')
    p.add_argument('--json', action='store_true', help='plan: print the plan as JSON (the default)')
    p.add_argument('--why', default='', help='why the agent changes the plan (required for the agent)')
    p.add_argument('--evidence', default='', help='memory ids this change rests on, e.g. m3,m7')
    p.add_argument('--by', choices=['agent', 'user'], default='agent', help='user: the user asked for it in so many words')
    p.add_argument('--words', default='', help="the user's own words, as they said them")
    p.add_argument('--kind', choices=agent_plan.KINDS); p.add_argument('--about'); p.add_argument('--path')
    p.add_argument('--note', default=''); p.add_argument('--decision'); p.add_argument('--last', type=int)
    p.add_argument('--rule', default='', help='emergency propose: rule id applied when accepted')
    p.add_argument('--rule-action', default='', help='emergency propose: rule action applied when accepted')
    p.add_argument('--stream-hours', type=float, help='rule simulator-shutdown: hours after which a screen or log stream no longer counts as use')
    p.add_argument('--param', action='append', help='rule: one of its numbers, name=value (repeatable), e.g. quiet_hours=2')
    p.add_argument('--changed', choices=['yes', 'no'], help='review done: did this review change the plan')
    p.add_argument('--summary', default='', help='review done / emergency done: the conclusion, also told to the user')
    p.add_argument('--cause', default='', help='emergency done: why this Mac was tight')
    p.add_argument('--need', default='', help='emergency done: what the user has to do, if anything')
    p.add_argument('--when', default='', help='emergency lesson: the situation the rule is for')
    p.add_argument('--do', dest='then', default='', help='emergency lesson: what to do then, and why')
    p.add_argument('--replaces', default='', help='emergency lesson: the id of the lesson or old note it rewrites')
    p.add_argument('--reason', choices=['disk', 'memory', 'asked', 'daily', 'review'], help='emergency run: why the agent was started')
    p.add_argument('--project', type=Path); a=p.parse_args(); home=Path.home()
    if a.action in ('memory', 'rules', 'rule', 'keep', 'setting', 'review'):
        result = plan_command(home, a)
    elif a.action == 'env':   # 11-11: the variables set for the user's dev tools (the agent's, or the user's own)
        if not a.value:
            result = dict(env=toolcaches.managed_env(home))
        else:
            value = a.more[0] if a.more else None
            if value is None:
                raise ValueError('用法：env <变量名> <值|off> --why "依据"（用户自己说的：--by user --words "原话"）')
            result = toolcaches.set_env(home, a.value, None if value == 'off' else value, by=a.by, why=a.why, words=a.words)
            if a.by == 'user':
                agent_plan.remember(home, 'decision', 'tool-env', decision='set', words=a.words, source='chat',
                                    note='用户要求把 {} 设成 {}'.format(a.value, value))
    elif a.action == 'emergency':
        result = emergency_command(home, a)
    elif a.action == 'tick-watch':   # memory only: the agent and the simulators stay with the storage job
        watch.tick(home)
        return
    elif a.action == 'watch':
        result = watch_command(home, a.value)
    elif a.action in ('plan', 'agent-app'):
        settings = configure(home)
        owned = [settings.cache_roots[0], settings.state_root, state_root(home)]
        if a.action == 'agent-app':
            result = {k: str(v) for k, v in tiers_config.update(home, dict(agent_app=a.value), owned).items() if k == 'agent_app'}
        else:
            result = current_plan(home, tiers_config.load(home, owned=owned), settings) or {'status': 'no-checkup', 'message': '还没体检过：打开资源看板，或等下一轮后台检查'}
    elif a.action == 'target' and a.value is None:
        result = current_target(home)
    elif a.action == 'target':
        # The same door as `setting target`: locks, a settled plan and the user's words all apply.
        a.action, a.more, a.value = 'setting', [a.value], 'target'
        result = plan_command(home, a)
    elif a.action == 'mole-guard':
        result = {'protected': guard_mole(home, remove=a.value == 'remove')}
    elif a.action == 'prune':
        result = prune_output(home, a.value or '')
    elif a.action == 'enable':   # the user agreed in their agent's chat after an install that could not ask
        result = {'enabled': enable_recommended(home)}
    elif a.action == 'update':
        result = update_now(home)
    else:
        result = activate(home) if a.action=='activate' else tick_storage(home) if a.action=='tick-storage' else integrate(home,a.project)
    print(json.dumps(result,ensure_ascii=False))
    if a.action=='tick-storage' and result['status']=='error':
        print(result['error'],file=sys.stderr);sys.exit(2)

if __name__=='__main__':
    try: main()
    except (OSError,ValueError,subprocess.SubprocessError) as error:
        print(str(error),file=sys.stderr);sys.exit(2)
