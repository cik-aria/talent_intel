"""Local implementation progress only; no talent data, network or deployment writes."""
import argparse
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import os

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / 'docs' / 'implementation'
STATUSES = {'pending', 'in_progress', 'blocked', 'done'}


def stage_status(stage):
    states = {task['status'] for task in stage['tasks']}
    if states == {'done'}:
        return 'done'
    if 'blocked' in states:
        return 'blocked'
    if states & {'in_progress', 'done'}:
        return 'in_progress'
    return 'pending'


def validate(data):
    seen = set()
    task_ids = set()
    for stage in data['stages']:
        if stage['id'] in seen or not stage['tasks']:
            raise ValueError('duplicate stage or empty tasks')
        if not set(stage['depends_on']) <= seen:
            raise ValueError('dependency must precede stage')
        for dependency in stage.get('implementation_depends_on', []):
            if dependency not in seen:
                raise ValueError('implementation dependency must precede stage')
        for phase, record in stage.get('delivery', {}).items():
            if phase not in {'implementation', 'production'} or record.get('status') not in STATUSES:
                raise ValueError('invalid delivery phase/status')
            if record['status'] == 'done' and not any(x.strip() for x in record.get('evidence', [])):
                raise ValueError('delivery completion needs evidence')
            if record['status'] == 'blocked' and not record.get('note', '').strip():
                raise ValueError('blocked delivery needs reason')
            if record['status'] in {'in_progress', 'done'}:
                if phase == 'implementation':
                    if 'implementation_depends_on' not in stage:
                        raise ValueError('parallel implementation is not configured')
                    previous = {s['id']: s for s in data['stages']}
                    if any(stage_status(previous[d]) != 'done' for d in stage['implementation_depends_on']):
                        raise ValueError('implementation dependency unfinished')
                elif stage_status(stage) != 'done':
                    raise ValueError('production requires completed integration')
        seen.add(stage['id'])
        for task in stage['tasks']:
            if task['id'] in task_ids or task['status'] not in STATUSES:
                raise ValueError('invalid task identity/status')
            task_ids.add(task['id'])
            if task['status'] == 'done' and not any(x.strip() for x in task['evidence']):
                raise ValueError('completed task needs evidence')
            if task['status'] == 'blocked' and not task['note'].strip():
                raise ValueError('blocked task needs reason')
        if any(t['status'] in {'done', 'in_progress'} for t in stage['tasks']):
            previous = {s['id']: s for s in data['stages']}
            if any(stage_status(previous[d]) != 'done' for d in stage['depends_on']):
                raise ValueError('active stage has unfinished dependency')


def _update(data, task_id, status, owner, note, evidence):
    validate(data)
    if status not in STATUSES:
        raise ValueError('invalid status')
    if not owner.strip():
        raise ValueError('owner is required')
    match = [(s, t) for s in data['stages'] for t in s['tasks'] if t['id'] == task_id]
    if not match:
        raise ValueError('unknown task: ' + task_id)
    stage, task = match[0]
    stages = {s['id']: s for s in data['stages']}
    if status in {'in_progress', 'done'}:
        if any(stage_status(stages[d]) != 'done' for d in stage['depends_on']):
            raise ValueError('unfinished dependency')
    if status == 'done' and not any(x.strip() for x in evidence):
        raise ValueError('completion requires new evidence')
    if status == 'blocked' and not note.strip():
        raise ValueError('blocked status requires a reason')
    if task['status'] == 'done' and status != 'done':
        if any(stage['id'] in s['depends_on'] and any(t['status'] in {'done', 'in_progress'} for t in s['tasks']) for s in data['stages']):
            raise ValueError('reopen active dependent stages first')
    now = datetime.now(timezone.utc).isoformat()
    data['events'].append({'at': now, 'task': task_id, 'from': task['status'],
                           'to': status, 'owner': owner, 'note': note, 'evidence': evidence})
    task.update(status=status, owner=owner, note=note, updated_at=now)
    task['evidence'] = list(dict.fromkeys(task['evidence'] + evidence))
    data['updated_at'] = now



def update(data, task_id, status, owner, note, evidence):
    candidate = copy.deepcopy(data)
    _update(candidate, task_id, status, owner, note, evidence)
    validate(candidate)
    data.clear()
    data.update(candidate)


def update_delivery(data, stage_id, phase, status, owner, note, evidence):
    validate(data)
    if phase not in {'implementation', 'production'} or status not in STATUSES:
        raise ValueError('invalid delivery phase/status')
    if not owner.strip():
        raise ValueError('owner is required')
    candidate = copy.deepcopy(data)
    stage = next((s for s in candidate['stages'] if s['id'] == stage_id), None)
    if stage is None:
        raise ValueError('unknown stage')
    if phase == 'implementation' and 'implementation_depends_on' not in stage:
        raise ValueError('parallel implementation is not configured')
    if status == 'done' and not any(x.strip() for x in evidence):
        raise ValueError('completion requires new evidence')
    previous = stage.get('delivery', {}).get(phase, {})
    now = datetime.now(timezone.utc).isoformat()
    stage.setdefault('delivery', {})[phase] = dict(status=status, owner=owner, note=note,
        evidence=list(dict.fromkeys(previous.get('evidence', []) + evidence)), updated_at=now)
    candidate['events'].append(dict(at=now, task=stage_id + ':' + phase,
        **{'from': previous.get('status', 'pending'), 'to': status}, owner=owner, note=note, evidence=evidence))
    candidate['updated_at'] = now
    validate(candidate)
    data.clear()
    data.update(candidate)


def safe_json(data):
    return json.dumps(data, ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')


def atomic_write(path, text):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                     delete=False, suffix='.tmp') as handle:
        temp = Path(handle.name)
        handle.write(text)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def render(data, directory=DIRECTORY):
    validate(data)
    template = (directory / 'dashboard.template.html').read_text(encoding='utf-8')
    atomic_write(directory / 'dashboard.html', template.replace('__PROGRESS_DATA__', safe_json(data)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('render')
    sub.add_parser('validate')
    sub.add_parser('status')
    edit = sub.add_parser('update')
    edit.add_argument('task')
    edit.add_argument('--status', choices=sorted(STATUSES), required=True)
    edit.add_argument('--owner', required=True)
    edit.add_argument('--note', default='')
    edit.add_argument('--evidence', action='append', default=[])
    delivery = sub.add_parser('delivery')
    delivery.add_argument('stage')
    delivery.add_argument('--phase', choices=['implementation', 'production'], required=True)
    delivery.add_argument('--status', choices=sorted(STATUSES), required=True)
    delivery.add_argument('--owner', required=True)
    delivery.add_argument('--note', default='')
    delivery.add_argument('--evidence', action='append', default=[])
    args = parser.parse_args()
    lock = DIRECTORY / '.tracker.lock'
    # Exclusive lock prevents two agents overwriting each other's progress.
    try:
        with lock.open('x', encoding='utf-8') as handle:
            handle.write(str(os.getpid()))
    except FileExistsError:
        parser.exit(2, 'Tracker locked. Verify no writer is running before removing a stale .tracker.lock.\n')
    try:
        path = DIRECTORY / 'progress.json'
        data = json.loads(path.read_text(encoding='utf-8'))
        validate(data)
        if args.command == 'update':
            update(data, args.task, args.status, args.owner, args.note, args.evidence)
            atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        if args.command == 'delivery':
            update_delivery(data, args.stage, args.phase, args.status, args.owner, args.note, args.evidence)
            atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        if args.command in {'render', 'update', 'delivery'}:
            render(data)
            print(DIRECTORY / 'dashboard.html')
        elif args.command == 'status':
            for stage in data['stages']:
                count = sum(t['status'] == 'done' for t in stage['tasks'])
                print(f"{stage['id']} {stage_status(stage):12} {count}/{len(stage['tasks'])} {stage['title']}")
        else:
            print('Progress structure and dependencies valid.')
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(2, str(exc) + '\n')
    finally:
        lock.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
