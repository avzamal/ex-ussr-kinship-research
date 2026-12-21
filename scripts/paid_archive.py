#!/usr/bin/env python3
"""Private, offline paid archive queue. No credentials, network or agent launches."""
import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from datetime import datetime, timezone
from contextlib import closing


def arguments(argv):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='op', required=True)
    init = sub.add_parser('init')
    init.add_argument('start')
    init.add_argument('minutes', type=int)
    init.add_argument('--readers', nargs='+', required=True)
    init.add_argument('--reserve', nargs='*', default=[])
    init.add_argument('--buffer', type=int, default=2)
    init.add_argument('--lease', type=int, default=300)
    init.add_argument('--retain', action='store_true')
    for cmd in ('capture', 'attempt', 'fail', 'seen', 'retry'):
        q = sub.add_parser(cmd)
        q.add_argument('key')
        if cmd == 'capture':
            q.add_argument('image', type=Path)
        if cmd == 'fail':
            q.add_argument('reason')
    for cmd in ('next', 'release', 'resume', 'renew', 'finish'):
        q = sub.add_parser(cmd)
        q.add_argument('reader')
        if cmd == 'finish':
            q.add_argument('key')
            q.add_argument('verdict', choices=['full', 'partial', 'illegible'])
            q.add_argument('evidence')
    sub.add_parser('scan')
    sub.add_parser('watch')
    sub.add_parser('report')
    return p.parse_args(argv)


def validate(a):
    start = datetime.fromisoformat(a.start.replace('Z', '+00:00'))
    names = a.readers + a.reserve
    if not start.tzinfo or a.minutes <= 0 or not 1 <= a.buffer <= 10 or a.lease < 1:
        raise ValueError('Need zoned start, positive minutes and lease, buffer 1..10')
    if len(set(names)) != len(names) or len(names) > 15 or not all(n.strip() for n in names):
        raise ValueError('Use at most 15 distinct authorized worker IDs')
    if not a.retain and len(names) != 1:
        raise ValueError('Without authorized copies use the viewer operator alone')
    return start, names


def initialize(db, a):
    start, names = validate(a)
    db.execute('CREATE TABLE inputs(name TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER)')
    db.execute('CREATE TABLE settings(config TEXT)')
    db.execute('INSERT INTO settings VALUES (?)', (json.dumps(dict(vars(a), start=start.timestamp())),))
    db.execute('CREATE TABLE readers(id TEXT PRIMARY KEY, reserve INT, enabled INT, waiting REAL)')
    db.executemany('INSERT INTO readers VALUES(?,?,1,NULL)', [(n, n in a.reserve) for n in names])
    db.execute('''CREATE TABLE pages(key TEXT PRIMARY KEY, saved REAL, file TEXT,
                owner TEXT, queued REAL, delivered REAL, deadline REAL, verdict TEXT, finished REAL)''')
    db.execute('CREATE TABLE events(t REAL, kind TEXT, key TEXT, reader TEXT, detail TEXT)')
    return {'created': True, 'retention': a.retain}


def log(db, t, kind, key=None, reader=None, detail=None):
    db.execute('INSERT INTO events VALUES(?,?,?,?,?)', (t, kind, key, reader, detail))


def assign(db, cfg, now, prefer=None):
    # Recover abandoned buffers. Readers may also pull unstarted prefetched work.
    for row in db.execute('SELECT key,owner FROM pages WHERE deadline<=?', (now,)).fetchall():
        log(db, now, 'expired', row['key'], row['owner'])
        previous = db.execute('SELECT waiting FROM readers WHERE id=?', (row['owner'],)).fetchone()[0]
        if previous is not None:
            log(db, now, 'wait_unknown', reader=row['owner'], detail=str(previous))
        db.execute('UPDATE readers SET enabled=0,waiting=NULL WHERE id=?', (row['owner'],))
    db.execute('''UPDATE pages SET owner=NULL, queued=NULL, delivered=NULL, deadline=NULL
                  WHERE owner IN (SELECT id FROM readers WHERE enabled=0)''')
    readers = db.execute('''SELECT id,reserve,waiting,count(key) AS n FROM readers
                  LEFT JOIN pages ON owner=id WHERE enabled GROUP BY id ORDER BY id''').fetchall()
    counts = {r['id']: r['n'] for r in readers}
    pending = db.execute('''SELECT key FROM pages WHERE owner IS NULL AND verdict IS NULL
                            ORDER BY saved,rowid LIMIT ?''', (cfg['buffer'] * len(readers),)).fetchall()
    for page in pending:
        available = [r for r in readers if counts[r['id']] < cfg['buffer']]
        if not available:
            break
        r = min(available, key=lambda x: (x['reserve'], counts[x['id']],
                x['id'] != prefer, x['waiting'] is None, x['waiting'] or 0))
        who = r['id']
        if r['reserve'] and not counts[who]:
            log(db, now, 'redirect', page['key'], who)
        counts[who] += 1
        db.execute('UPDATE pages SET owner=?,queued=?,deadline=? WHERE key=?',
                   (who, now, now + cfg['lease'], page['key']))
        log(db, now, 'queue', page['key'], who)
    return counts


def acquire(db, root, cfg, a, now, saved=None):
    saved = now if saved is None else saved
    if saved < cfg['start'] or saved >= cfg['start'] + 60 * cfg['minutes']:
        raise ValueError('Outside paid window')
    if a.op in ('attempt', 'fail'):
        log(db, now, a.op, a.key, detail=getattr(a, 'reason', None))
        return {'logged': a.op}
    name = None
    if a.op == 'capture':
        if not cfg['retain']:
            raise ValueError('Retention disabled, use seen')
        data = a.image.read_bytes()
        if a.image.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'):
            raise ValueError('Expected a local image')
        if not data:
            raise ValueError('Empty image')
        name = hashlib.sha256(data).hexdigest() + a.image.suffix.lower()
        target = root / 'images' / name
        target.parent.mkdir(mode=0o700, exist_ok=True)
        if not target.exists():
            tmp = target.with_suffix('.tmp')
            with tmp.open('wb') as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(target)
    elif cfg['retain']:
        raise ValueError('Use capture with a verified image in retained sessions')
    fresh = db.execute('INSERT OR IGNORE INTO pages(key,saved,file) VALUES(?,?,?)',
                       (a.key, saved, name)).rowcount
    log(db, saved, 'capture', a.key, detail=name)
    if saved != now:
        log(db, now, 'ingested', a.key, detail=str(saved))
        db.execute('UPDATE pages SET saved=min(saved,?) WHERE key=?', (saved, a.key))
    if not fresh:
        db.execute('UPDATE pages SET file=? WHERE key=? AND delivered IS NULL', (name, a.key))
    counts = assign(db, cfg, now)
    return {'new': bool(fresh), 'buffered': counts}


def reader(db, root, cfg, a, now):
    who = a.reader
    user = db.execute('SELECT * FROM readers WHERE id=?', (who,)).fetchone()
    if not user:
        raise ValueError('Unknown reader')
    end = cfg['start'] + cfg['minutes'] * 60
    if now < cfg['start'] or (not cfg['retain'] and now >= end and a.op != 'release'):
        raise ValueError('Viewer unavailable')
    if a.op in ('release', 'resume'):
        if a.op == 'release':
            if user['waiting'] is not None:
                log(db, now, 'wait_end', reader=who, detail=str(user['waiting']))
            db.execute('UPDATE readers SET enabled=0,waiting=NULL WHERE id=?', (who,))
        else:
            assign(db, cfg, now)
            db.execute('UPDATE readers SET enabled=1 WHERE id=?', (who,))
        log(db, now, a.op, reader=who)
        assign(db, cfg, now)
        return {'reader': who, 'action': a.op}
    if not user['enabled']:
        raise ValueError('Reader inactive, resume explicitly')
    item = db.execute('SELECT * FROM pages WHERE owner=? AND delivered IS NOT NULL', (who,)).fetchone()
    if item and item['deadline'] <= now:
        raise ValueError('Expired assignment, report then resume and reclaim')
    if a.op == 'finish':
        if not item or item['key'] != a.key or not a.evidence.strip():
            raise ValueError('Need active ownership and evidence')
        db.execute('''UPDATE pages SET verdict=?,finished=?,owner=NULL,deadline=NULL,
                      delivered=NULL,queued=NULL WHERE key=?''', (a.verdict, now, a.key))
        log(db, now, a.verdict, a.key, who, a.evidence)
        assign(db, cfg, now)
        return {'key': a.key, 'verdict': a.verdict}
    if a.op == 'renew' and not item:
        raise ValueError('No active item')
    if not item:
        assign(db, cfg, now, who)
        if not db.execute('SELECT enabled FROM readers WHERE id=?', (who,)).fetchone()[0]:
            return {'expired': True}
        item = db.execute('''SELECT * FROM pages WHERE owner=? ORDER BY saved,rowid LIMIT 1''',
                          (who,)).fetchone()
        if not item:
            item = db.execute('''SELECT * FROM pages WHERE owner IS NOT NULL AND delivered IS NULL

                        ORDER BY saved,rowid LIMIT 1''').fetchone()
        if not item:
            if user['waiting'] is None and now < end:
                db.execute('UPDATE readers SET waiting=? WHERE id=?', (now, who))
                log(db, now, 'ready', reader=who)
            return {'empty': True}
        if user['waiting'] is not None:
            log(db, now, 'wait_end', item['key'], who, str(user['waiting']))
            db.execute('UPDATE readers SET waiting=NULL WHERE id=?', (who,))
        db.execute('UPDATE pages SET owner=?,delivered=? WHERE key=?', (who, now, item['key']))
        if user['reserve']:
            log(db, now, 'redirect', item['key'], who)
        log(db, now, 'receipt', item['key'], who, str(now - item['queued']))
    db.execute('UPDATE pages SET deadline=? WHERE owner=?', (now + cfg['lease'], who))
    path = root / 'images' / item['file'] if item['file'] else None
    if path and not path.is_file():
        raise ValueError('Missing retained file')
    return {'key': item['key'], 'file': str(path) if path else None, 'reader': who}


def report(db, root, cfg, now):
    start = cfg['start']
    end = start + 60 * cfg['minutes']
    stop = min(now, end)
    readers = list(db.execute('SELECT * FROM readers'))
    queues = {r['id']: [] for r in readers}
    wait = {k: None for k in queues}
    lag = Counter()
    interrupted = []
    pages = list(db.execute('SELECT * FROM pages ORDER BY saved,rowid'))
    bins = []
    for i in range(math.ceil(max(0, stop - start) / 300)):
        at = start + i * 300
        bins.append(dict(start_utc=datetime.fromtimestamp(at, timezone.utc).isoformat(),
                         seconds=min(stop - at, 300), acquired=0, read=0, attempts=0, failures=0, captures=0))

    def count(t, name):
        if start <= t < end:
            index = int((t-start)//300)
            if index == len(bins):
                bins.append(dict(start_utc=datetime.fromtimestamp(t, timezone.utc).isoformat(),
                                 seconds=0, acquired=0, read=0, attempts=0, failures=0, captures=0))
            bins[index][name] += 1

    paid = total = captures = 0
    unread, missing, backlog, reserve, partial = [], [], [], set(), []
    for p in pages:
        key = p['key']
        count(p['saved'], 'acquired')
        if p['verdict'] == 'full':
            total += 1
            if p['finished'] < end:
                paid += 1
                count(p['finished'], 'read')
        else:
            unread.append(key)
            if p['verdict']:
                partial.append(key)
            elif p['owner']:
                queues[p['owner']].append(key)
            else:
                backlog.append(key)
            if p['file'] and not (root / 'images' / p['file']).is_file():
                missing.append(key)
    for e in db.execute('SELECT * FROM events'):
        k, t, who = e['kind'], e['t'], e['reader']
        if k == 'capture':
            captures += 1
            count(t, 'captures')
        elif k == 'attempt':
            count(t, 'attempts')
        elif k == 'fail':
            count(t, 'failures')
        elif k == 'redirect':
            reserve.add(who)
        elif k == 'wait_unknown':
            interrupted.append(who)
        elif k == 'wait_end':
            wait[who] = (wait[who] or 0) + max(0, min(t, end) - float(e['detail']))
        elif k == 'receipt' and t < end:
            lag[who] += float(e['detail'])
            if wait[who] is None:
                wait[who] = 0
    depth = 0
    for b in bins:
        depth += b['acquired'] - b['read']
        b['unread'] = depth
        for field in ('acquired', 'read'):
            b[field + '_per_min'] = round(b[field] * 60 / b['seconds'], 3) if b['seconds'] else None
    completed = [b for b in bins if b['seconds'] == 300]
    alerts = []
    if len(completed) >= 2 and completed[-1]['acquired'] < .7 * completed[-2]['acquired']:
        alerts.append('Intake down over 30%. Check failures, connectivity and pending targets.')
    if missing:
        alerts.append('Unread copies missing. Restore before cleanup.')
    if backlog:
        alerts.append('All buffers occupied. Check available reserve and slow readers.')
    return dict(interrupted_waits=interrupted, disabled=[r['id'] for r in readers if not r['enabled']],
                alerts=alerts, acquired=len(pages), captures=captures, paid_read=paid, total_read=total,
                per_paid_hour=60 * paid / cfg['minutes'] if now >= end else None,
                expiry_pct=100 * paid / len(pages) if pages and now >= end else None,
                current_pct=100 * total / len(pages) if pages else None,
                recorded_wait_seconds=wait, delivery_lag_seconds=dict(lag),
                open_waits=[r['id'] for r in readers if r['waiting'] is not None],
                recorded_agent_minutes=sum(v or 0 for v in wait.values())/60 if any(
                    v is not None for v in wait.values()) else None,
                wait_scope='Only observed requests to receipt/release. Open waits excluded.',
                bins=bins, queues=queues, reserve_used=sorted(reserve), backlog=backlog,
                unread=unread, partial=partial, missing_unread=missing, retention=cfg['retain'])


def scan(db, root, cfg, now):
    # Only complete, atomically published files in the dedicated session inbox.
    if not cfg['retain'] or now < cfg['start']:
        return
    known = {r['name']: r for r in db.execute('SELECT * FROM inputs')}
    for f in sorted((root / 'incoming').iterdir()):
        m = re.fullmatch(r'([A-Za-z0-9_]+-[0-9]+)(?:-[A-Za-z0-9_]+)?[.](?:jpe?g|png|webp)', f.name, re.I)
        if not m or f.is_symlink() or not f.is_file():
            continue
        st = f.stat()
        if f.name in known:
            if (st.st_mtime_ns, st.st_size) != (known[f.name]['mtime_ns'], known[f.name]['size']):
                raise ValueError('Reused capture filename, publish under a new suffix: ' + f.name)
            continue
        if not st.st_size or not cfg['start'] <= st.st_mtime < cfg['start'] + 60 * cfg['minutes'] or st.st_mtime > now:
            continue
        a = argparse.Namespace(op='capture', key=m[1], image=f)
        acquire(db, root, cfg, a, now, saved=st.st_mtime)
        db.execute('INSERT INTO inputs VALUES(?,?,?)', (f.name, st.st_mtime_ns, st.st_size))


def execute(root, argv, clock=time.time):
    a = arguments(argv)
    root = Path(root).resolve()
    dbfile = root / 'archive.sqlite'
    if a.op == 'watch':
        while True:
            result = execute(root, ['scan'], clock)
            if result['expired']:
                # One final pass even when processing crossed the cutoff.
                return execute(root, ['scan'], clock)
            time.sleep(min(2, max(.05, result['seconds_left'])))
    if a.op == 'init':
        validate(a)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if dbfile.exists():
            raise ValueError('Use a new private session folder')
    elif not dbfile.is_file():
        raise ValueError('Initialize session first')
    with closing(sqlite3.connect(str(dbfile), timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        if a.op == 'init':
            db.execute('PRAGMA journal_mode=WAL')
        db.execute('BEGIN IMMEDIATE')
        if a.op == 'init':
            result = initialize(db, a)
            if a.retain:
                (root / 'incoming').mkdir(mode=0o700, exist_ok=True)
            return result
        cfg = json.loads(db.execute('SELECT config FROM settings').fetchone()[0])
        now = clock()
        if a.op in ('report', 'scan'):
            if a.op == 'scan':
                scan(db, root, cfg, now)
            assign(db, cfg, now)
            # Commit captured files and queue changes before publishing a snapshot.
            db.commit()
            db.execute('BEGIN IMMEDIATE')
            now = clock()
            result = report(db, root, cfg, now)
            left = cfg['start'] + 60 * cfg['minutes'] - now
            result.update(expired=left <= 0, seconds_left=max(0, left), as_of_utc=datetime.fromtimestamp(now, timezone.utc).isoformat())
            tmp = root / 'latest.json.tmp'
            tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            tmp.replace(root / 'latest.json')
            return result
        if a.op == 'retry':
            if not db.execute("UPDATE pages SET verdict=NULL,finished=NULL WHERE key=? AND verdict IN ('partial','illegible')",
                              (a.key,)).rowcount:
                raise ValueError('Retry only a partial or illegible page')
            db.execute("""UPDATE pages SET file=(SELECT detail FROM events WHERE key=? AND
                        kind='capture' ORDER BY t DESC,rowid DESC LIMIT 1) WHERE key=?""", (a.key, a.key))
            log(db, now, 'retry', a.key)
            return assign(db, cfg, now)
        if a.op in ('attempt', 'capture', 'seen', 'fail'):
            return acquire(db, root, cfg, a, now)
        return reader(db, root, cfg, a, now)


if __name__ == '__main__':
    import sys
    os.umask(0o077)
    if len(sys.argv) < 3:
        sys.exit('Usage: paid_archive.py PRIVATE_DIR {init,capture,attempt,fail,seen,next,finish,renew,release,resume,retry,scan,watch,report} ...')
    try:
        print(json.dumps(execute(sys.argv[1], sys.argv[2:]), ensure_ascii=False))
    except (ValueError, sqlite3.Error, OSError) as exc:
        sys.exit(str(exc))
