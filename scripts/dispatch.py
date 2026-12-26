#!/usr/bin/env python3
"""Build a private, read-only dispatch report from one case and its current plan."""
import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from audit_evidence import split_ids
    from research_common import SourceError, bounded_file_bytes, configure_utf8_stdio, read_register
else:
    from .audit_evidence import split_ids
    from .research_common import SourceError, bounded_file_bytes, configure_utf8_stdio, read_register


def required(row, *fields):
    for key in fields:
        if not isinstance(row.get(key), str) or not row[key].strip():
            raise ValueError(f"{row.get('id', 'plan')}: missing {key}")


def number(value, minimum=0):
    if type(value) not in (int, float) or not math.isfinite(value) or value < minimum:
        raise ValueError(f"expected a finite number >= {minimum}")
    return value


def norm(value):
    return " ".join(value.casefold().split())


def register(case, name, key):
    _, rows = read_register(case / (name + ".csv"), key)
    return {row[key]: row for row in rows}


def history(case):
    people = register(case, 'person-register', 'person_id')
    claims = register(case, 'claims-register', 'claim_id')
    artifacts = register(case, 'artifact-register', 'artifact_id')
    searches = register(case, 'search-log', 'search_id')
    by_person = {key: dict(person=row, claims=[], artifacts=[], searches=[])
                 for key, row in people.items()}
    for rows, ids, kind in [(claims, 'subject_person_ids', 'claims'),
                            (artifacts, 'person_ids', 'artifacts'),
                            (searches, 'target_person_ids', 'searches')]:
        for row in rows.values():
            for pid in set(split_ids(row[ids])):
                if pid in by_person:
                    by_person[pid][kind].append(row)
    return by_person, claims, artifacts, searches


def validate(task, people, seen):
    required(task, 'id', 'person', 'question', 'place', 'period', 'source', 'locator', 'target')
    if task['person'] not in people:
        raise ValueError(f"unknown person {task['person']}")
    if not task.get('surname'):
        required(task, 'unknown_surname_reason')
    else:
        required(task, 'surname')
    key = tuple(norm(task[k]) for k in ('person', 'question', 'place', 'period', 'source', 'locator', 'target'))
    if key in seen or task['id'] in seen:
        raise ValueError(f"duplicate assignment {task['id']}")
    seen.update([key, task['id']])
    number(task.get('priority', 0))
    number(task.get('seconds', 0))
    for k in ('retry_reason', 'next_step', 'blocker'):
        if k in task:
            required(task, k)


def scope(task):
    return "[{id} | {place} | {period} | {target}]".format(**task)


def inspected(task, searches, claims, artifacts):
    required(task, 'search_id', 'inspected', 'outcome')
    row = searches[task['search_id']]
    pid = task['person']
    if norm(row['research_goal']) != norm(task['question']):
        raise ValueError(f"{task['id']}: research_goal must match the question")
    if not row['query'].startswith(scope(task) + ' '):
        raise ValueError(f"{task['id']}: missing or mismatched scope in query")
    if (pid not in split_ids(row['target_person_ids']) or
            norm(row['source_or_domain']) != norm(task['source']) or
            norm(row['filters']) != norm(task['locator']) or row['blocker'].strip()):
        raise ValueError(f"{task['id']}: check search subject, source, filters and blocker")
    if norm(row['result_status']) not in ('read', 'range-checked'):
        raise ValueError(f"{task['id']}: result_status must be read or range-checked")
    accepted = task.get('new_claims', [])
    if not isinstance(accepted, list):
        raise ValueError('new_claims must be a list')
    if accepted and norm(row['result_status']) != 'read':
        raise ValueError('only read records can support new claims')
    for cid in accepted:
        required(task, 'reviewed_by')
        claim = claims[cid]
        required(claim, 'claim_text')
        links = set(split_ids(claim['artifact_ids'])) & set(split_ids(row['artifact_ids']))
        usable = [artifacts[key] for key in links.intersection(artifacts)]
        if (pid not in split_ids(claim['subject_person_ids']) or
                claim['status'] not in {'single-source', 'corroborated', 'strongly-corroborated'} or
                claim['contradicting_artifact_ids'].strip() or not any(
                    pid in split_ids(a['person_ids']) and norm(a['directness']) in {'direct', 'indirect'}
                    and norm(a['status']) != 'lead-only' and norm(a['originality']) != 'index'
                    and norm(a['legibility']) != 'unreadable'
                    and (a['archival_reference'].strip() or a['source_url_or_path'].strip())
                    for a in usable)):
            raise ValueError(f"{cid}: check subject, claim status, conflicts and linked evidence")
    return set(accepted), task.get('next_step') or row['next_step'].strip()


def prerequisites(tasks):
    pending = {}
    for task in tasks:
        after = task.get('after', [])
        if not isinstance(after, list):
            raise ValueError('after must be a list of dependency IDs')
        pending[task['id']] = set(after)
    done = set()
    while pending:
        available = {key for key, deps in pending.items() if deps <= done}
        if not available:
            raise ValueError('missing or cyclic dependency')
        done.update(available)
        for key in available:
            del pending[key]


def stop_check(tasks, searches, used, status, incomplete, handoff_ids):
    """Check coverage of the supplied case log, including unassigned historical rows."""
    mapped, resolved = set(), set()
    for task in tasks:
        prior = task.get('prior_search_ids', [])
        reasons = task.get('resolved_steps', {})
        if not isinstance(prior, list) or not isinstance(reasons, dict):
            raise ValueError('expected prior_search_ids list and resolved_steps object')
        if not set(prior) <= searches.keys() or not reasons.keys() <= set(prior):
            raise ValueError('unknown prior search or resolution without a prior search')
        mapped.update(prior)
        for sid, reason in reasons.items():
            if task.get('state') != 'inspected' or not isinstance(reason, str) or not reason.strip():
                raise ValueError('resolved_steps requires an inspected return and a reason')
            resolved.add(sid)
        blocked = task.get('blocked_steps', {})
        if not isinstance(blocked, dict) or not blocked.keys() <= set(prior):
            raise ValueError('blocked_steps must refer to prior searches')
        for sid, reason in blocked.items():
            if (task['id'] not in handoff_ids or not isinstance(reason, str) or not reason.strip()):
                raise ValueError('blocked_steps requires a blocked route and a reason per step')
            resolved.add(sid)
    missing = sorted(searches.keys() - used - mapped)
    pending = sorted(sid for sid in mapped - used - resolved if searches[sid]['next_step'].strip())
    decision = 'continue' if missing or pending or incomplete or status == 'open' else status
    return dict(decision=decision, unmapped_search_ids=missing, unresolved_next_steps=pending)


def expansion_index(plan, searches):
    """Match exact logged scopes across people and shared record IDs across mirrors."""
    ranges, logged = defaultdict(list), defaultdict(list)
    known = plan.get('known_ranges', [])
    if not isinstance(known, list) or not all(isinstance(k, str) and k.strip() for k in known):
        raise ValueError('known_ranges must contain nonempty string keys')
    for key in known:
        ranges[norm(key)].append('prior:' + key)
    for sid, row in searches.items():
        logged[norm(row['source_or_domain']), norm(row['filters'])].append(sid)
    overlap, live = {}, {}
    for task in plan['tasks']:
        state = task.get('state', 'ready')
        if state == 'ready':
            required(task, 'gap', 'range_key')
        elif state == 'running':
            required(task, 'range_key')
            key = norm(task['range_key'])
            if key in live:
                raise ValueError('duplicate running range')
            live[key] = task['id']
        elif state == 'inspected' and task.get('range_key'):
            ranges[norm(task['range_key'])].append('task:' + task['id'])
    for task in plan['tasks']:
        if task.get('state', 'ready') == 'ready':
            pair = norm(task['source']), norm(task['locator'])
            hits = logged[pair] + ranges[norm(task['range_key'])]
            if hits:
                overlap[task['id']] = hits
    return overlap, live


def report(case, plan, *, check_stop=False):
    people, claims, artifacts, searches = history(case)
    tasks = plan['tasks']
    slots = plan['slots']
    if type(slots) is not int or slots < 1 or not isinstance(tasks, list) or not tasks:
        raise ValueError('positive integer slots and nonempty tasks required')
    interval = number(plan.get('checkpoint_seconds', 240), 1)
    seen, verified, busy, paused = set(), set(), set(), set()
    ready, review, followups = [], [], {}
    handoffs, checkpoints = defaultdict(list), {}
    running = 0
    links = {}
    negatives = set()
    used_searches = set()
    times = []
    for task in tasks:
        validate(task, people, seen)
    prerequisites(tasks)
    expand = plan.get('expand_sources', False)
    if type(expand) is not bool:
        raise ValueError('expand_sources must be true or false')
    overlap, live = expansion_index(plan, searches) if expand else ({}, {})
    by_id = {t['id']: t for t in tasks}
    finished = {t['id'] for t in tasks if t.get('state') == 'inspected'}
    waiting = {}
    for task in tasks:
        tid, source = task['id'], norm(task['source'])
        state, access = task.get('state', 'ready'), task.get('access', 'unknown')
        if state not in ('running', 'ready', 'blocked', 'inspected'):
            raise ValueError(f'{tid}: invalid state')
        if access not in ('unknown', 'open', 'login', 'payment', 'captcha', 'restricted', 'rate_limit'):
            raise ValueError(f'{tid}: invalid access')
        unmet = set(task.get('after', [])) - finished
        if unmet:
            if state in ('running', 'inspected'):
                raise ValueError(f'{tid}: unmet dependency')
            waiting[tid] = sorted(unmet)
            if state == 'ready' and access in ('unknown', 'open') and not task.get('blocker'):
                continue
        if state == 'inspected':
            if access not in ('open', 'unknown') or task.get('blocker'):
                raise ValueError(f'{tid}: resolve access before reporting inspection')
            if task.get('search_id') in used_searches:
                raise ValueError(f"{tid}: do not reuse a search row across assignments")
            found, more = inspected(task, searches, claims, artifacts)
            used_searches.add(task['search_id'])
            verified.update(found)
            if norm(searches[task['search_id']]['result_status']) == 'range-checked':
                negatives.add(task['search_id'])
            if 'useful_at_seconds' in task:
                times.append(number(task['useful_at_seconds']))
            if 'followup_task' in task:
                ref = task['followup_task']
                if not more or ref not in by_id or ref == tid:
                    raise ValueError(f'{tid}: invalid followup_task')
                links[tid] = ref
            elif more:
                followups[tid] = more
        elif state == 'blocked' or access not in ('unknown', 'open') or task.get('blocker'):
            if state == 'running':
                raise ValueError(f'{tid}: stop the blocked worker before releasing its slot')
            if access in ('unknown', 'open'):
                required(task, 'blocker', 'next_step')
            if access == 'rate_limit':
                paused.add(source)
            handoffs[source].append(task)
        elif state == 'running':
            running += 1
            busy.add(source)
            progress = task.get('progress', 'unknown')
            elapsed = number(task['seconds'])
            last = number(task.get('last_check_seconds', 0))
            if last > elapsed:
                raise ValueError(f'{tid}: checkpoint exceeds elapsed time')
            if progress == 'stalled':
                checkpoints[tid] = 'pivot'
            elif elapsed - last >= interval:
                checkpoints[tid] = 'continue' if progress == 'pages' else 'inspect_or_pivot'
        else:
            prior = people[task['person']]['searches']
            if not task.get('retry_reason') and (tid in overlap or any(
                    norm(r['source_or_domain']) == source and norm(r['filters']) == norm(task['locator'])
                    for r in prior)):
                review.append(tid)
            else:
                ready.append(task)

    for start in links:
        path = set()
        while start in links:
            if start in path:
                raise ValueError('cyclic followup_task')
            path.add(start)
            start = links[start]
    for task in tasks:
        if task.get('state') == 'running' and norm(task['source']) in paused:
            checkpoints[task['id']] = 'pause'
    dispatch = []
    for task in sorted(ready, key=lambda t: -t.get('priority', 0)):
        source = norm(task['source'])
        if expand:
            key = norm(task['range_key'])
            if key in live:
                overlap.setdefault(task['id'], []).append('task:' + live[key])
                review.append(task['id'])
                continue
        if len(dispatch) + running >= slots or source in busy or source in paused:
            continue
        if expand:
            live[key] = task['id']
        busy.add(source)
        dispatch.append(dict(task, query_prefix=scope(task), history=people[task['person']],
                             first_action='inspect' if task.get('access') == 'open' else 'probe_image'))

    baseline = plan.get('baseline_claims')
    if baseline is not None and (not isinstance(baseline, list) or not set(baseline) <= claims.keys()):
        raise ValueError('invalid baseline_claims')
    new = sorted(verified.difference(baseline)) if baseline is not None else None
    wall = number(plan.get('wall_seconds', 0))
    wait = number(plan.get('human_wait_seconds', 0))
    if wait > wall or any(t > wall for t in times):
        raise ValueError('human_wait_seconds and useful_at_seconds cannot exceed wall_seconds')
    timed = all('seconds' in t for t in tasks if t.get('state') in ('running', 'inspected', 'blocked'))
    metrics = dict(bounded_negatives=len(negatives), human_wait_seconds=plan.get('human_wait_seconds'),
                   first_useful_seconds=min(times, default=None), outstanding_followups=len(followups),
                   new_claims=new, claims_per_hour=len(new)*3600/wall if wall and new is not None else None,
                   worker_minutes=sum(t.get('seconds', 0) for t in tasks)/60 if timed else None,
                   repeat_reviews=len(review), blocked_routes=sum(map(len, handoffs.values())))
    active = running or review or followups or any(norm(t['source']) not in paused for t in ready)
    status = 'open' if active else 'blocked' if handoffs else 'review_scope'
    incomplete = [t['id'] for group in handoffs.values() for t in group
                  if not t.get('blocker') or not t.get('next_step')]
    result = dict(status=status, overlap=overlap, waiting=waiting, dispatch=dispatch, review=review, handoffs=handoffs,
                incomplete_handoffs=incomplete,
                followups=followups, checkpoints=checkpoints, metrics=metrics,
                pause_sources=sorted(paused), running=running)
    if check_stop:
        handoff_ids = {t['id'] for group in handoffs.values() for t in group}
        result['stop_check'] = stop_check(tasks, searches, used_searches, status, incomplete, handoff_ids)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case', type=Path)
    parser.add_argument('plan', type=Path)
    parser.add_argument('--check-stop', action='store_true',
                        help='exit 3 for unfinished work, 4 for blockers, 0 for manual scope review')
    args = parser.parse_args()
    try:
        plan = json.loads(bounded_file_bytes(args.plan, 4*1024*1024).decode('utf-8-sig'))
        result = report(args.case, plan, check_stop=args.check_stop)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.check_stop:
            return {'continue': 3, 'blocked': 4, 'review_scope': 0}[result['stop_check']['decision']]
    except (ValueError, KeyError, TypeError, AttributeError, OSError, SourceError, OverflowError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    configure_utf8_stdio()
    raise SystemExit(main())
