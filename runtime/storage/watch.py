"""proactive-watch: every minute, see the squeeze coming and act on what is plainly safe, before anyone asks.

On 10-31 four 4 GB type checks ran at once and the Mac froze. Nothing warned, the per-minute memory guard gave up
on slow process lookups, the agent came late and broke, and by the time the user said 「暂停排队」 the checks had
finished (RAW-35～37). So, each minute and with cheap reads only:
- the squeeze is judged from the trend (pressure that stays up, swap that climbs), not only from 「严重」;
- companions whose owner is gone or still are stopped (know-who AC-03), and heavy jobs that crowd each other are
  queued (paused, then let go one at a time) — nothing is deleted and every pause is let go again;
- one notice per squeeze says what was done and whose it is that holds the memory (know-who AC-01, AC-02);
- whatever still needs judgement goes to the agent (emergency.py).
"""
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time

from storage import GIB, StorageManager, atomic_json
import agent_plan
import emergency as E
import owners as O
import portable_config
import tiers_config

STATE = 'watch.json'
KEEP_SECONDS = 3600
WARN_MINUTES = 3              # 「警告」 this many minutes in a row is a squeeze (AC-01)
SWAP_SHARE, SWAP_CLIMB_GIB, SWAP_WINDOW = 0.6, 2.0, 600
# 「快紧了」 comes before any of that (11-05: by the kernel's 「警告」 the Mac was already too slow to use): apps,
# the kernel and the compressor holding this share of the memory, swap up this much in 10 minutes, or one minute of 「警告」.
USED_SHARE, SWAP_EARLY_GIB = 0.8, 1.0
NORMAL_TO_RELEASE = 2         # minutes of normal pressure before every queued job goes again (AC-03)
CALM_TO_END = 10              # minutes of no squeeze before a squeeze counts as over (pressure flickers: 4 notices in 6 minutes on 10-31)
NOTICE_GAP = 30 * 60          # at most one notice in this long
PAUSE_LIMIT = 20 * 60         # nobody waits longer than this
HEAVY_BYTES = GIB // 2        # what is still in memory; a job the Mac already swapped out shows less
SWAPPED_GIB = 2.0             # this much in swap and ps no longer tells what each one holds (know-who AC-07)
HELPER_IDLE_HOURS = O.AGENT_QUIET_HOURS   # a server this long without CPU of its own is abandoned
SERVER_IDLE_HOURS = 12        # a dev server nobody connected to, with no CPU of its own, this long after its starter left
WANTED_AGAIN = 3600           # a task found in use is looked through again after this
BIG_SESSION_BYTES = 300 * 2 ** 20
SESSION_HOURS = 3
# Build, type-check, bundle and test tools: heavy for a while, then done. Never an App, a database or a debugger.
# 12-23: `vite`, `next dev` and `tsx` serve for days; the one with the most CPU behind it became 「the furthest along」 and
# would have held every real test back. Go compiles in a program of its own, 6 GB for one package.
HEAVY = re.compile(r'node_modules/\.bin/(?:tsc|vue-tsc|vitest|jest|webpack|esbuild|eslint)\b|node_modules/\.bin/(?:next|vite) build\b'
                   r'|^node \((?:vitest|jest)\b|/pkg/tool/[^/\s]+/(?:compile|link)\s'
                   r'|(?:^|/)(?:swift-frontend|swiftc|swift-build|xcodebuild|clang|clang\+\+|cargo|rustc|kotlinc|javac)(?:\s|$)'
                   r'|GradleWorkerMain|KotlinCompileDaemon|(?:^|/)go (?:build|test|vet)\b'
                   # 11-10: a Flutter compile (dartaotruntime, 4 GB) was never queued; the analysis server is not a build.
                   r'|frontend_server(?:_aot)?\.dart\.snapshot|flutter_tools\.snapshot (?:build|test|run|assemble)\b')
BUILD_SERVICE = re.compile(r'(?:^|/)(?:SWBBuildService|XCBBuildService)(?:\s|$)')   # what runs Xcode's compilers
SHELLS = ('sh', 'bash', 'zsh', 'fish', 'dash')
# Listening and nobody connected is how these wait: every phone on the Mac shares one adb, a tunnel is only used now and then.
SHARED = re.compile(r'^(?:\S*/)?(?:adb|ssh|autossh|telepresence|tailscaled)(?:\s|$)')


def state_root(home):
    return Path(home) / '.local/state/dev-resource-guard'


def load(home):
    try:
        return json.loads((state_root(home) / STATE).read_text())
    except (OSError, ValueError):
        return {}


def save(home, state):
    state_root(home).mkdir(parents=True, exist_ok=True)
    atomic_json(state_root(home) / STATE, state)


def squeeze(samples, now):
    """Why memory counts as tight now, or None (AC-01). `samples` hold one reading a minute, oldest first."""
    if not samples:
        return None
    last = samples[-1]
    if last['pressure'] >= 4:
        return '内存压力「严重」'
    recent = [s for s in samples if now - s['at'] <= WARN_MINUTES * 60 + 30]
    if len(recent) >= WARN_MINUTES and all(s['pressure'] >= 2 for s in recent[-WARN_MINUTES:]):
        return '内存压力「警告」已经 {} 分钟'.format(WARN_MINUTES)
    total = last.get('swap_total') or 0
    if total and last['swap_used'] >= SWAP_SHARE * total:
        before = [s for s in samples if now - s['at'] >= SWAP_WINDOW - 60]
        if before and last['swap_used'] - before[-1]['swap_used'] >= SWAP_CLIMB_GIB:
            return 'swap 用了 {:.0f} GB，10 分钟里涨了 {:.0f} GB'.format(last['swap_used'], last['swap_used'] - before[-1]['swap_used'])
    return None


def soon(samples, now):
    """Why memory is getting tight, before the Mac slows down, or None. Everything squeeze() counts counts here too."""
    if not samples:
        return None
    last = samples[-1]
    if last['pressure'] >= 2:
        return '内存压力「{}」'.format('严重' if last['pressure'] >= 4 else '警告')
    if (last.get('used_share') or 0) >= USED_SHARE:
        return '内存已经用了 {:.0f}%'.format(last['used_share'] * 100)
    before = [s for s in samples if now - s['at'] >= SWAP_WINDOW - 60]
    if before and last['swap_used'] - before[-1]['swap_used'] >= SWAP_EARLY_GIB:
        return 'swap 10 分钟里涨了 {:.1f} GB'.format(last['swap_used'] - before[-1]['swap_used'])
    return squeeze(samples, now)


def used_share(run=subprocess.run):
    """What apps, the kernel and the compressor hold, as a share of the memory (Activity Monitor's 「已使用内存」)."""
    try:
        out = run(['/usr/bin/vm_stat'], capture_output=True, text=True, timeout=10).stdout
        total = int(run(['/usr/sbin/sysctl', '-n', 'hw.memsize'], capture_output=True, text=True, timeout=10).stdout)
        page = int(re.search(r'page size of (\d+) bytes', out).group(1))
        pages = {k: int(v) for k, v in re.findall(r'^"?([^":\n]+)"?:\s+(\d+)\.', out, re.M)}
        held = (pages['Anonymous pages'] - pages.get('Pages purgeable', 0) + pages['Pages wired down']
                + pages['Pages occupied by compressor'])
        return round(held * page / total, 3)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, AttributeError, ZeroDivisionError):
        return None


def reading(home, run=subprocess.run):
    pressure = E.memory_pressure(run)
    swap = E.swap_usage(run) or {}
    try:
        free = shutil.disk_usage(str(home)).free / GIB
    except OSError:
        free = None
    return dict(pressure=pressure, swap_used=swap.get('used_gib', 0.0), swap_total=swap.get('total_gib', 0.0), free_gib=free,
                used_share=used_share(run))


def alive_same(table, entry):
    row = table.get(entry['pid'])
    return row if row and row['lstart'] == entry['lstart'] else None


def signal_one(kill, pid, sig):
    try:
        kill(pid, sig)
        return True
    except OSError:
        return False


def job_of(table, pid):
    """The outermost build or test command a process works for, itself when there is none: the compilers of one
    xcodebuild are one job, two type checks started from one shell are two (AC-03)."""
    root, current, seen = pid, table.get(pid), set()
    while current is not None and current['pid'] not in seen:
        seen.add(current['pid'])
        program = Path(current['command'].split(' ', 1)[0]).name.lstrip('-')
        if program not in SHELLS and (HEAVY.search(current['command']) or BUILD_SERVICE.search(current['command'])):
            root = current['pid']
        current = table.get(current['ppid'])
    return root


def still_building(table, leader):
    """Whether the job in front still runs: Xcode's build service stays after its last compiler is done."""
    return bool(leader and alive_same(table, leader)
                and any(HEAVY.search(table[p]['command']) for p in E.descendants(table, leader['pid']) if p in table))


def release(state, table, kill, now, everything=False):
    """Let queued jobs go again (AC-03): when told to, after the time limit, or when their parent is gone; and one
    more, with all of its processes, whenever nothing queued is running."""
    kept, let_go = [], []
    for entry in state.get('paused', []):
        row = alive_same(table, entry)
        if row is None:
            continue   # finished, or someone else ended it
        if everything or now - entry['since'] >= PAUSE_LIMIT or row['ppid'] != entry['ppid'] or entry['ppid'] not in table:
            signal_one(kill, entry['pid'], signal.SIGCONT)
            let_go.append(entry)
            # Let go for good: waiting its turn once is enough, it is never queued again.
            state.setdefault('freed', []).append(dict(pid=entry['pid'], lstart=entry['lstart']))
        else:
            kept.append(entry)
    if kept and not still_building(table, state.get('leader')):
        job = kept[0].get('job', kept[0]['pid'])   # the one queued first goes next
        for entry in [e for e in kept if e.get('job', e['pid']) == job]:
            signal_one(kill, entry['pid'], signal.SIGCONT)
            let_go.append(entry)
            kept.remove(entry)
        front = table.get(job) or let_go[-1]
        state['leader'] = dict(pid=front['pid'], lstart=front['lstart'])
    state['paused'] = kept
    if not kept and not still_building(table, state.get('leader')):
        state.pop('leader', None)   # the job that was let go last stays the one running, so it is not paused again
    state['freed'] = [f for f in state.get('freed', []) if alive_same(table, f)]
    return let_go


footprints = O.footprints


def held(row, sizes):
    return max(row['rss'], (sizes or {}).get(row['pid'], 0))


def heavy_jobs(table, own=(), sizes=None):
    rows = [dict(r, rss=held(r, sizes)) for r in table.values() if held(r, sizes) >= HEAVY_BYTES and HEAVY.search(r['command'])
            and r['pid'] not in own and not any(word in r['command'] for word in E.NEVER) and '.app/Contents/MacOS/' not in r['command']]
    return sorted(rows, key=lambda r: -r['cpu'])


def queue(state, table, kill, now, own=(), sizes=None, serving=()):
    """Keep the job furthest along running, pause the rest (AC-03). Returns what was paused. `serving`: what waits
    for connections is a server, not a job that ends."""
    paused_pids = {p['pid'] for p in state.get('paused', [])}
    freed = {(f['pid'], f['lstart']) for f in state.get('freed', [])}
    running = [r for r in heavy_jobs(table, own, sizes) if r['pid'] not in paused_pids and r['pid'] not in serving]
    jobs = {r['pid']: job_of(table, r['pid']) for r in running}
    if len(set(jobs.values())) < 2:
        return []
    # The ones already let go come first: they keep running; only the others can wait.
    running = sorted(running, key=lambda r: ((r['pid'], r['lstart']) not in freed, -r['cpu']))
    front = jobs[running[0]['pid']]
    if state.get('leader') and alive_same(table, state['leader']) and state['leader']['pid'] in jobs.values():
        front = state['leader']['pid']
    rest = [r for r in running if jobs[r['pid']] != front and (r['pid'], r['lstart']) not in freed]
    state['leader'] = dict(pid=front, lstart=table[front]['lstart'])
    done = []
    for row in rest:
        if signal_one(kill, row['pid'], signal.SIGSTOP):
            entry = dict(pid=row['pid'], lstart=row['lstart'], ppid=row['ppid'], job=jobs[row['pid']], since=now,
                         gib=round(row['rss'] / GIB, 1),
                         name=short_name(row['command']))
            state.setdefault('paused', []).append(entry)
            done.append(entry)
    return done


def observe(state, found, now):
    """Every minute, tight or not: since when each companion server has used no CPU (a little more resets the clock)."""
    fresh = {}
    for entry in found:
        key, before = str(entry['pid']), state.get('seen', {}).get(str(entry['pid']))
        if before and before['lstart'] == entry['lstart'] and entry['cpu_seconds'] - before['cpu'] <= E.ORPHAN_CPU_SECONDS:
            fresh[key] = before
        else:
            fresh[key] = dict(lstart=entry['lstart'], cpu=entry['cpu_seconds'], since=now)
    state['seen'] = fresh


def served(state, table, clients, now):
    """Every minute: since when each server has had nobody connected and used no CPU of its own (with what it
    started). Returns {pid: (clients now, quiet since)}."""
    fresh = {}
    for pid, count in clients.items():
        row = table.get(pid)
        if row is None:
            continue
        cpu = sum(table[c]['cpu'] for c in E.descendants(table, pid) if c in table)
        before = state.get('served', {}).get(str(pid))
        still = before and before['lstart'] == row['lstart'] and not count and cpu - before['cpu'] <= E.ORPHAN_CPU_SECONDS
        fresh[str(pid)] = dict(lstart=row['lstart'], cpu=cpu, clients=count, since=before['since'] if still else now)
    # 11-11: a server missing from one minute's lsof (busy Mac, slow answer) started its quiet clock over and never
    # reached the user's 2 hours; one still running as itself keeps its clock until it is read again.
    for key, before in state.get('served', {}).items():
        row = table.get(int(key))
        if key not in fresh and row is not None and row['lstart'] == before['lstart']:
            fresh[key] = before
    state['served'] = fresh
    return links(state, table)


def links(seen, table):
    return {int(p): (v['clients'], v['since']) for p, v in seen.get('served', {}).items()
            if int(p) in table and table[int(p)]['lstart'] == v['lstart']}


def task_wanted(state, cfg, task, table, managed, now):
    """Why its task is still used, or None. Looking through 200,000 files takes ten seconds of a busy disk, and one task
    ran eight idle servers (12-23: 6 minutes for one round): a task in use is asked about once an hour, whatever it
    runs, and no more than one task is looked through a minute."""
    seen = state['tasks'] = {k: v for k, v in state.get('tasks', {}).items() if now - v['at'] < WANTED_AGAIN}
    known = seen.get(task)
    if known and (known['why'] or known['at'] == now):   # 「nobody」 is only good for the minute it was found
        return known['why']
    if any(v['at'] == now for v in seen.values()):
        return '下一分钟再查它的任务'
    why = E.task_in_use(cfg, task, now, table, managed=managed)
    seen[task] = dict(at=now, why=why)
    return why


def wanted(state, home, cfg, plan, table, cwd, managed, now, whole_task):
    """Why a server nobody has connected to for hours still has to stay, or None (AC-08): it waits for someone to try
    the work out, or the user said to leave its folder alone. `whole_task`: with the rule's own waiting time, also
    when its task was worked in within a day; a shorter time the user set themselves is what they want."""
    if not cwd:
        return '查不到它在哪个文件夹'
    entry = agent_plan.kept(plan, cwd)
    if entry:
        return '你说过先别动 {}'.format(entry['path'])
    if not cfg:
        return '设置读不出来'
    task = E._task_of(cwd, [r['path'] for r in cfg['task_roots']])
    try:
        pins, errors = StorageManager(portable_config.configure(home))._pins(now)
    except (OSError, ValueError):
        return '保护标记读不出来'
    if errors:
        return '保护标记读不出来'
    inside = lambda path, root: (str(path).rstrip('/') + '/').startswith(str(root).rstrip('/') + '/')
    pin = next((p for p in pins if inside(cwd, p) or task and inside(p, task)), None)
    if pin:
        return '它的任务有保护标记：{}'.format((pins[pin].get('reason') or pin)[:60])
    return task_wanted(state, cfg, task, table, managed, now) if whole_task and task else None


def idle_servers(state, table, kill, sleep, now, managed, own=(), hours=SERVER_IDLE_HOURS, keep=None):
    """Dev servers whose starter is gone and that nobody has connected to, using no CPU of their own, for
    SERVER_IDLE_HOURS: stopped with the job that started them, while memory is getting tight (11-09: two vite
    servers had waited 3 and 9 days with nobody connected). Never a database or a service launchd runs, never one
    whose job still serves someone. `keep(pid)` says why one has to stay."""
    stopped, ended = [], set()
    served_ = state.get('served', {})
    idle = lambda p: str(p) in served_ and now - served_[str(p)]['since'] >= hours * 3600
    held = state['held'] = []
    for key, entry in served_.items():
        pid, row = int(key), table.get(int(key))
        if (row is None or pid in own or pid in ended or row['lstart'] != entry['lstart'] or not idle(pid)
                or O.owner(table, pid, managed)['kind'] != 'gone'):
            continue
        root = pid
        while table[root]['ppid'] > 1 and table[root]['ppid'] in table:
            root = table[root]['ppid']
        tree = E.descendants(table, root)
        if any(any(word in table[p]['command'] for word in E.NEVER) or SHARED.search(table[p]['command']) for p in tree if p in table) \
                or any(str(p) in served_ and not idle(p) for p in tree):
            continue
        why = keep(pid) if keep else None
        if why:
            held.append('{}：{}'.format(O.tool(row['command']), why))
            continue
        if E.stop_tree(table, root, table[root]['lstart'], kill=kill, sleep=sleep) is None:
            ended.update(tree)
            stopped.append(dict(pid=pid, name=O.tool(row['command']), mb=round(row['rss'] / 2 ** 20), server=True, hours=hours,
                                why='{}：没人管、{}没人连'.format(O.tool(row['command']), O.span(now - entry['since']))))
    return stopped


def companions(table, own=(), managed=()):
    return [pid for pid, row in table.items() if O.companion(row['command']) and pid not in own and pid not in managed
            and not any(word in row['command'] for word in E.NEVER)]


def leftovers(state, table, kill, sleep, now, managed, where, tight, own=()):
    """Stop the companions whose owner is gone or has been still for six hours (know-who AC-03): while memory is
    tight, or when the companion itself burns half a core."""
    stopped, ended = [], set()
    for pid in sorted(companions(table, own, managed), key=lambda p: -table[p]['age']):   # parents before children
        row = table[pid]
        if pid in ended or not tight and row.get('pcpu', 0) < O.COMPANION_SHARE * 100:
            continue
        quiet = state.get('seen', {}).get(str(pid))
        yes, why = O.verdict(row, O.owner(table, pid, managed), where, state.get('agents', {}),
                             quiet and quiet['since'], now)
        if yes and E.stop_tree(table, pid, row['lstart'], kill=kill, sleep=sleep) is None:
            ended.update(E.descendants(table, pid))
            stopped.append(dict(pid=pid, name=O.tool(row['command']), mb=round(row['rss'] / 2 ** 20), why=why))
    return stopped


def short_name(command):
    """What people would call it: the App's name, or the tool's (tsc, swift-frontend…)."""
    return O.tool(command)


def who(state, table, now, managed, run=subprocess.run, sizes=None, own=(), served_now=None):
    """know-who AC-01: the biggest processes and the ones that have burned a core for half an hour, each with its
    tool, project and owner. Kept in the state for the memory page, the notice and the agent's material."""
    hot = O.busy(state, table, now)
    big = O.biggest(table, [p for p in table if p not in own and 'kernel_task' not in table[p]['command']], managed, sizes)
    top = [p for members in big for p in members]
    agents = O.track(state, table, now)
    pids = {p for members in big for p in members[:O.LOOK_PER_GROUP]} | set(hot) | set(companions(table, own, managed))
    pids |= {int(p) for p in agents} | O.users(table, top + list(hot))   # who is connected to a simulator tells its project (know-who AC-06)
    where = O.seen_where(state, table, [p for p in pids if p in table], run)
    rows = O.describe(table, top + [p for p in hot if p not in top], where, agents, managed, now, sizes=sizes, hot=hot,
                      links=served_now)
    groups = O.group(rows, now)
    state['who'] = dict(at=now, groups=groups, lines=[O.line(g, now) for g in groups])
    return groups, where


def top_users(groups, limit=3):
    """The notice's 「最占内存的」: by App or tool, with project and owner (know-who AC-02)."""
    found = []
    for g in groups[:limit]:
        if g['bytes'] < GIB / 4:
            continue
        kind = g['owner']['kind']
        extra = [O.where_words(g)] + ([g['fact'].split(' · ')[0]] if kind in ('agent', 'editor', 'terminal') and not g['app']
                                      else ['没人管了'] if kind == 'gone' else [])
        extra = [e for e in extra if e]
        found.append(dict(name=g['title'] + ('（{}）'.format('，'.join(extra)) if extra else ''), gib=round(g['bytes'] / GIB, 1)))
    return found


def hot_users(groups, now, limit=2):
    """know-who AC-04: what has burned most of a core for half an hour or more."""
    return [g['title'] + '（' + g['fact'] + '）' + O.busy_words(g, now) for g in groups if g.get('busy_since')][:limit]


def big_sessions(home, now):
    """Claude and Codex conversations being written to that grew very large (AC-04)."""
    home = Path(home)
    found = []
    for agent, pattern in (('Claude', home.glob('.claude/projects/*/*.jsonl')), ('Codex', home.glob('.codex/sessions/*/*/*/*.jsonl'))):
        for path in pattern:
            try:
                info = path.stat()
            except OSError:
                continue
            if info.st_size >= BIG_SESSION_BYTES and now - info.st_mtime <= SESSION_HOURS * 3600:
                found.append(dict(agent=agent, mb=round(info.st_size / 2 ** 20)))
    return sorted(found, key=lambda s: -s['mb'])[:2]


def words(stopped, paused, users, sessions, hot=()):
    parts = []
    for kind, these in (('没人管的陪跑后台', [s for s in stopped if not s.get('server')]),
                        ('{:g} 小时以上没人连的开发服务'.format(min([s.get('hours', SERVER_IDLE_HOURS) for s in stopped if s.get('server')] or [SERVER_IDLE_HOURS])),
                         [s for s in stopped if s.get('server')])):
        if these:
            parts.append('关掉了 {} 个{}（{}）'.format(len(these), kind, '、'.join(sorted({s['name'] for s in these}))))
    if paused:
        parts.append('{} 个重活同时在跑，已让 {} 个排队（{}），一个跑完再放下一个'.format(
            len(paused) + 1, len(paused), '、'.join(sorted({p['name'] for p in paused}))))
    if users:
        parts.append('现在最占内存的是 ' + '、'.join('{} {:.1f} GB'.format(u['name'], u['gib']) for u in users))
    for line in hot:
        parts.append(line)
    for session in sessions:
        parts.append('{} 有个会话已经 {} MB，开个新会话会顺很多'.format(session['agent'], session['mb']))
    return '；'.join(parts) + '。' if parts else ''


def tick(home, now=None, emergency_tick=None, **hooks):
    """One minute of watching (AC-01～05), one at a time: two at once would each write the list of paused jobs, and one
    left off it would never go again."""
    now = time.time() if now is None else now
    home = Path(home)
    state_root(home).mkdir(parents=True, exist_ok=True)
    with (state_root(home) / 'watch.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        result = minute(home, now, **hooks)
    if emergency_tick is not None and result['on']:
        result['emergency'] = emergency_tick(home, now)
    return result


def minute(home, now, run=subprocess.run, table=None, kill=os.kill, sleep=time.sleep, managed=None, notice=agent_plan.notice):
    """Never raises for a slow Mac: what cannot be read is skipped this minute."""
    try:
        cfg = tiers_config.load(home)
    except tiers_config.ConfigError:
        cfg = {}   # 11-11: a broken storage setting stopped this watch for 17 hours; memory does not depend on it
    state = load(home)
    if table is None:
        try:
            table = E.process_table()
        except (OSError, subprocess.SubprocessError):
            table = None
    if not cfg.get('proactive_watch', True):
        if table is not None and state.get('paused'):
            release(state, table, kill, now, everything=True)
        state['paused'] = []
        save(home, state)
        return dict(on=False)
    sample = dict(at=now, **reading(home, run))
    state['samples'] = [s for s in state.get('samples', []) if now - s['at'] <= KEEP_SECONDS] + [sample]
    # Everything below starts at 「快紧了」 (`why`); `tight` is the squeeze proper.
    tight = squeeze(state['samples'], now)
    why = soon(state['samples'], now)
    result = dict(on=True, tight=tight, early=why, stopped=[], paused=[], released=[])
    plan, served_now = agent_plan.load(home), {}
    queueing = plan['rules']['heavy-queue']['action'] == 'tight'
    if table is not None:
        calm = [s for s in state['samples'] if now - s['at'] <= NORMAL_TO_RELEASE * 60 + 30]
        everything = not queueing or (why is None and len(calm) >= NORMAL_TO_RELEASE
                                      and all(s['pressure'] <= 1 for s in calm[-NORMAL_TO_RELEASE:]))
        result['released'] = release(state, table, kill, now, everything=everything)
    groups = []
    # While tight, or with much in swap, most of what each one holds is swapped or compressed, which ps does not see
    # (11-03: the Claude App showed 0.5 GB of its 4 GB; 11-04: pressure back to normal with 16 GB in swap, 25 Claude
    # Code sessions showed 0.2 GB): who holds what is measured the way top counts it then.
    swapped = (sample.get('swap_used') or 0) >= SWAPPED_GIB
    sizes = footprints(run) if (why or swapped) and table is not None else None
    if table is not None:
        managed = E.launchd_jobs(run) if managed is None else managed
        if managed is not None:
            clients = O.serving(run)
            served_now = served(state, table, clients, now) if clients is not None else links(state, table)
            try:
                groups, where = who(state, table, now, managed, run, sizes=sizes, own=[os.getpid()], served_now=served_now)
            except (OSError, subprocess.SubprocessError):
                groups, where = [], {}
            observe(state, [dict(pid=p, lstart=table[p]['lstart'], cpu_seconds=sum(table[c]['cpu'] for c in E.descendants(table, p) if c in table))
                            for p in companions(table, [os.getpid()], managed) if O.companion(table[p]['command']) in O.SERVERS], now)
            result['stopped'] = leftovers(state, table, kill, sleep, now, managed, where, bool(why), own=[os.getpid()])
            rule = plan['rules']['idle-servers']   # 11-10: the user can make it always, and sooner
            if clients is not None and (rule['action'] == 'auto' or rule['action'] == 'tight' and why):
                def keep(pid):
                    try:
                        cwd = O.seen_where(state, table, [pid] + [int(p) for p in state.get('looks', {}) if int(p) in table], run)[pid][0]
                    except (OSError, subprocess.SubprocessError, KeyError):
                        cwd = None
                    return wanted(state, home, cfg, plan, table, cwd, managed, now, whole_task=rule['action'] == 'tight')
                result['stopped'] += idle_servers(state, table, kill, sleep, now, managed, own=[os.getpid()],
                                                  hours=rule['params']['quiet_hours'], keep=keep)
    if why and table is not None:
        if queueing:
            result['paused'] = queue(state, table, kill, now, own=[os.getpid()], sizes=sizes, serving=served_now)
        quiet = now - state.get('noticed_at', 0) >= NOTICE_GAP
        if not state.get('episode'):
            state['episode'] = dict(since=now, why=why)
            if quiet:
                body = words(result['stopped'], result['paused'], top_users(groups), big_sessions(home, now), hot_users(groups, now))
                notice(home, ('内存在变紧：' if tight else '内存快紧了：') + why,
                       body or '正在盯着，暂时没有能安全处理的。', tab='memory')
                state['noticed_at'] = now
        elif (result['stopped'] or result['paused']) and quiet:
            notice(home, '内存还紧，又处理了一些', words(result['stopped'], result['paused'], [], []), tab='memory')
            state['noticed_at'] = now
        state['episode']['last_tight'] = now
    elif why is None and state.get('episode') and now - state['episode'].get('last_tight', state['episode']['since']) >= CALM_TO_END * 60:
        state.pop('episode', None)
    if why is None and result['stopped'] and now - state.get('noticed_at', 0) >= NOTICE_GAP:
        notice(home, '关掉了占着 CPU 的陪跑后台', words(result['stopped'], [], [], []), tab='memory')   # know-who AC-03
        state['noticed_at'] = now
    if result['stopped'] or result['paused']:
        names = [s['name'] for s in result['stopped']] + [p['name'] for p in result['paused']]
        acted = dict(at=now, stopped=len(result['stopped']), paused=len(result['paused']), names=names[:6])
        state['acted'] = (state.get('acted', []) + [acted])[-20:]
    save(home, state)
    return result


AUTO_GAP = 600   # learned-yes: what the user's yes covers is looked for at most this often from the minute's watch


def auto_after(home, cfg, settings, now, auto_run=None, free=None, cap=None):
    """learned-yes: memory getting tight shuts the open simulators the user's yes covers, a short disk deletes the
    shut-down ones; each kind at most once in AUTO_GAP, and never while someone is cleaning in the panel."""
    import ask_tier, auto_tier
    auto_run = auto_run or ask_tier.auto_run
    plan = agent_plan.load(home)
    free = shutil.disk_usage(str(settings.volume)).free if free is None else free
    short = settings.warning_free_gib * GIB - free
    due = [('simulator-shutdown', None) if soon(load(home).get('samples', []), now) else None,
           ('simulator-delete', short) if short > 0 else None]
    marks_path = state_root(home) / 'auto-run.json'
    try:
        marks = json.loads(marks_path.read_text())
    except (OSError, ValueError):
        marks = {}
    if plan['rules']['simulator-cap']['action'] == 'auto':
        due.append(('simulator-cap', None))   # a cap, tight or not
    todo = [d for d in due if d and plan['rules'][d[0]]['action'] == 'auto' and now - marks.get(d[0], 0) >= AUTO_GAP]
    if not todo:
        return []
    lock = state_root(home) / 'dashboard' / 'operation.lock'
    lock.parent.mkdir(parents=True, exist_ok=True)
    done = []
    with lock.open('a') as busy:
        try:
            fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        for kind, short_bytes in todo:
            marks[kind] = now
            atomic_json(marks_path, marks)
            try:
                if kind == 'simulator-cap':
                    done += (cap or ask_tier.cap_simulators)(home, cfg, settings, auto_tier.default_simctl, now=now)
                else:
                    done += auto_run(home, cfg, settings, auto_tier.default_simctl, kind, now=now, short_bytes=short_bytes)
            except Exception:   # one unreadable minute never stops the watch
                continue
    return done


def config_trouble(home, error, now):
    """The settings cannot be read: said once a day, so the background never stops quietly (11-11)."""
    path = state_root(home) / 'config-trouble.json'
    try:
        told = json.loads(path.read_text())
    except (OSError, ValueError):
        told = {}
    day = time.strftime('%Y-%m-%d', time.localtime(now))
    if told.get('day') != day or told.get('error') != str(error):
        agent_plan.notice(home, '资源看板的设置有误，后台整理停了', '{}。让你的 agent 看一下，或在「帮你管着」里改回来。'.format(error)[:300])
        atomic_json(path, dict(day=day, error=str(error), at=now))


def emergency_after(home, now):
    """AC-05: whatever is still tight after the minute's own work goes to the agent, by the emergency rules."""
    import portable_config
    settings = portable_config.configure(home)
    try:
        cfg = tiers_config.load(home, owned=[settings.cache_roots[0], settings.state_root, state_root(home)])
    except tiers_config.ConfigError as error:
        config_trouble(home, error, now)
        return None
    auto_after(home, cfg, settings, now)
    lock = state_root(home) / 'emergency.lock'
    with lock.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return E.tick(home, cfg, settings, now)


def _dev_memory_latest(home, now):
    """Read dev-memory 2.1.0 latest.json as fallback when proactive-watch has no fresh samples."""
    path = Path(home) / '.local/state/dev-memory/latest.json'
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    at = data.get('at') or (data.get('sample') or {}).get('at')
    if not isinstance(at, (int, float)) or now - at > 600:
        return None
    return data


def status(home, now=None):
    now = time.time() if now is None else now
    state = load(home)
    samples = state.get('samples') or []
    last = samples[-1] if samples else {}
    who_lines = (state.get('who') or {}).get('lines', [])[:8]
    source = 'watch'
    if not last or now - last.get('at', 0) > 600:
        dm = _dev_memory_latest(home, now)
        if dm and isinstance(dm.get('sample'), dict):
            s = dm['sample']
            source = 'dev-memory'
            swap_gib = round(s['swap_used_bytes'] / GIB, 2) if isinstance(s.get('swap_used_bytes'), (int, float)) else None
            used_val = None
            if isinstance(s.get('memory_bytes'), (int, float)) and s['memory_bytes'] > 0:
                held = (s.get('compressed_bytes') or 0) + (s.get('wired_bytes') or 0)
                if held > 0:
                    used_val = round(min(1.0, held / s['memory_bytes']), 3)
            last = dict(at=s.get('at', dm.get('at', now)), pressure=s.get('pressure'), swap_used=swap_gib, used_share=used_val)
            if not who_lines:
                who_lines = ['{}（{}，{}）'.format(p.get('name', '?'), p.get('mem', '?'), p.get('policy', '保留'))
                             for p in (dm.get('top_memory') or [])[:8]]
    return dict(on=tiers_config.load(home).get('proactive_watch', True), tight=squeeze(samples, now),
                early=soon(samples, now), used_share=last.get('used_share'),
                pressure={1: '正常', 2: '警告', 4: '严重'}.get(last.get('pressure'), '未知'), swap_gib=last.get('swap_used'),
                source=source,
                queued=[dict(name=p['name'], gib=p['gib'], minutes=round((now - p['since']) / 60)) for p in state.get('paused', [])],
                acted=state.get('acted', [])[-5:], who=who_lines,
                kept_servers=state.get('held', []))
