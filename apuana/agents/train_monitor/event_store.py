"""Bounded, snapshot-consistent event queries. SQLite rollback journal (no WAL)."""
import datetime as dt
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import os

KINDS = {'job_detected', 'job_state_changed', 'job_completed', 'job_failed', 'log_error', 'checkpoint_created', 'stale_job'}


def utc(value=None):
    value = dt.datetime.fromisoformat(value.replace('Z', '+00:00')) if value else dt.datetime.now(dt.timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).isoformat(timespec='microseconds')


class EventStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = database_path(self.directory)
        if self.path.parent != self.directory:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.path.parent.is_symlink() or self.path.parent.stat().st_uid != os.getuid() or self.path.parent.stat().st_mode & 0o077:
                raise ValueError('Unsafe database directory permissions')
            if not self.path.exists() and (self.directory / 'events.backup.sqlite3').exists():
                shutil.copyfile(self.directory / 'events.backup.sqlite3', self.path)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=DELETE')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
            sort_at TEXT NOT NULL, job_id TEXT NOT NULL, job_name TEXT NOT NULL,
            experiment TEXT NOT NULL, kind TEXT NOT NULL, severity TEXT NOT NULL,
            state TEXT NOT NULL, payload TEXT NOT NULL);
          CREATE INDEX IF NOT EXISTS events_order ON events(sort_at DESC,id DESC);
          CREATE INDEX IF NOT EXISTS events_job ON events(job_id,sort_at DESC,id DESC);
          CREATE INDEX IF NOT EXISTS events_kind ON events(kind,sort_at DESC,id DESC);
          CREATE INDEX IF NOT EXISTS events_experiment ON events(experiment,sort_at DESC,id DESC);
          CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        ''')

    def close(self):
        self.db.close()

    def insert(self, events):
        for original in events:
            event = dict(original)
            if not event.get('id'):
                continue
            if event.get('kind') == 'job_started':
                event['original_kind'] = event['kind']
                event['original_message'] = event.get('message', '')
                event['kind'] = 'job_detected'
                event['message'] = 'Job identificado pelo agente; não indica início da execução.'
            event['observed_at'] = utc(event.get('observed_at') or event.get('ts'))
            event['sort_at'] = utc(event.get('occurred_at') or event['observed_at'])
            event['state_at_event'] = event.get('state', '')
            experiment = event.get('project_key') or f"{event.get('work_dir', '')}::{event.get('job_name', '')}"
            self.db.execute('INSERT OR IGNORE INTO events(id,sort_at,job_id,job_name,experiment,kind,severity,state,payload) VALUES (?,?,?,?,?,?,?,?,?)',
                (event['id'], event['sort_at'], str(event.get('job_id', '')), event.get('job_name', ''), experiment,
                 event.get('kind', ''), event.get('severity', 'info'), event.get('state', ''), json.dumps(event, ensure_ascii=False)))

    def migrate(self):
        if self.db.execute("SELECT 1 FROM metadata WHERE key='legacy_migrated'").fetchone():
            return
        legacy = self.directory / 'events.jsonl'
        if legacy.exists():
            backup = self.directory / 'events.pre-v2.jsonl'
            if not backup.exists():
                shutil.copy2(legacy, backup)
        with self.db:
            if legacy.exists():
                for line in legacy.read_text().splitlines():
                    try:
                        event = json.loads(line)
                        if isinstance(event, dict):
                            self.insert([event])
                    except (ValueError, TypeError):
                        continue
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('legacy_migrated',?)", (utc(),))

    def save(self, events, state):
        with self.db:
            self.insert(events)
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES ('collector_state',?)", (json.dumps(state),))
        if self.path.parent != self.directory:
            # Collector-only backup: copy a closed SQLite backup, not an active DB.
            local_backup = self.path.with_suffix('.backup')
            backup = sqlite3.connect(local_backup)
            try:
                self.db.backup(backup)
            finally:
                backup.close()
            temporary = self.directory / 'events.backup.sqlite3.tmp'
            shutil.copyfile(local_backup, temporary)
            temporary.replace(self.directory / 'events.backup.sqlite3')

    def state(self):
        row = self.db.execute("SELECT value FROM metadata WHERE key='collector_state'").fetchone()
        return json.loads(row[0]) if row else None

    def where(self, filters):
        clauses, values = [], []
        for key, column in [('job_id', 'job_id'), ('experiment', 'experiment'), ('kind', 'kind')]:
            if filters.get(key):
                clauses.append(column + '=?')
                values.append(filters[key])
        if filters.get('attention'):
            clauses.append("severity IN ('warning','error')")
        for key, op in [('from', '>='), ('to', '<')]:
            if filters.get(key):
                clauses.append('sort_at' + op + '?')
                values.append(utc(filters[key]))
        if filters.get('q'):
            q = filters['q'].replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            clauses.append("(job_name LIKE ? ESCAPE '\\' OR job_id LIKE ? ESCAPE '\\')")
            values.extend(['%' + q + '%'] * 2)
        return clauses, values

    def query(self, request):
        operation = request.get('operation', 'events')
        filters = request.get('filters', {})
        clauses, values = self.where(filters)
        max_seq = self.db.execute('SELECT COALESCE(MAX(seq),0) FROM events').fetchone()[0]
        if operation == 'status':
            state = self.state() or {}
            success = state.get('last_success_at') or state.get('updated_at') if state.get('ok') else state.get('last_success_at')
            stale = not success or (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(utc(success))).total_seconds() > int(state.get('poll_seconds', 300)) * 2 + 60
            return {'ok': True, 'installed': True, 'schema_version': 2, 'status': 'stale' if stale else 'ready', 'last_success_at': success,
                    'last_attempt_at': state.get('last_attempt_at'), 'error': state.get('error', ''), 'size_warning': self.path.stat().st_size >= 512 * 1024 * 1024}
        if operation == 'detail':
            row = self.db.execute('SELECT payload FROM events WHERE id=?', (request['id'],)).fetchone()
            return {'ok': bool(row), 'event': json.loads(row[0]) if row else None}
        if operation == 'changes':
            clauses.append('seq>?')
            values.append(int(request.get('watermark', 0)))
            count = self.db.execute('SELECT COUNT(*) FROM events WHERE ' + ' AND '.join(clauses), values).fetchone()[0]
            return {'ok': True, 'count': count, 'watermark': max_seq}
        if operation == 'experiments':
            clauses.append('experiment>?')
            values.append(request.get('after_experiment', ''))
            rows = self.db.execute('SELECT experiment, MAX(job_name) AS label FROM events WHERE ' + ' AND '.join(clauses) + ' GROUP BY experiment ORDER BY experiment LIMIT 26', values).fetchall()
            return {'ok': True, 'items': [dict(row) for row in rows[:25]], 'has_more': len(rows) > 25}
        snapshot = request.get('max_seq', max_seq)
        clauses.append('seq<=?')
        values.append(snapshot)
        if request.get('after'):
            clauses.append('(sort_at,id)<(?,?)')
            values.extend(request['after'])
        limit = request.get('limit', 25)
        if limit not in (5, 25):
            raise ValueError('limit must be 5 or 25')
        rows = self.db.execute('SELECT id,sort_at,job_id,job_name,kind,severity,state,experiment FROM events WHERE ' + ' AND '.join(clauses) + ' ORDER BY sort_at DESC,id DESC LIMIT ?', values + [limit + 1]).fetchall()
        events = [dict(row) for row in rows[:limit]]
        return {'ok': True, 'installed': True, 'events': events, 'watermark': snapshot,
                'after': [events[-1]['sort_at'], events[-1]['id']] if len(rows) > limit else None}


def database_path(directory):
    config = directory / 'config.json'
    settings = json.loads(config.read_text()) if config.exists() else {}
    return Path(settings.get('database_dir') or directory) / 'events.sqlite3'


def main():
    directory = Path.home() / '.apuana-train-agent'
    if not database_path(directory).exists():
        print(json.dumps({'ok': False, 'status': 'incompatible', 'error': 'O agente precisa da migração v2.'}))
        return
    store = EventStore(directory)
    try:
        print(json.dumps(store.query(json.load(sys.stdin)), ensure_ascii=False))
    finally:
        store.close()


if __name__ == '__main__':
    main()
