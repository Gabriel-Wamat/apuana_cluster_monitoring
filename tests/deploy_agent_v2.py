"""Run on collector host after staging agent.py and event_store.py."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

root = Path.home() / '.apuana-train-agent'
stage = Path.home() / 'train_monitor'
with (root / 'collector.lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    local = Path('/var/tmp') / ('apuana-train-agent-' + str(os.getuid()))
    local.mkdir(mode=0o700, exist_ok=True)
    assert not local.is_symlink() and local.stat().st_uid == os.getuid() and not local.stat().st_mode & 0o077
    probe = sqlite3.connect(local / 'probe.sqlite3')
    assert probe.execute('PRAGMA journal_mode=DELETE').fetchone()[0] == 'delete'
    probe.execute('CREATE TABLE IF NOT EXISTS check_storage(value INTEGER)')
    probe.commit()
    assert probe.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    probe.close()
    config_path = root / 'config.json'
    backup = root / 'config.pre-v2.json'
    if not backup.exists(): shutil.copy2(config_path, backup)
    config = json.loads(config_path.read_text())
    config['database_dir'] = str(local)
    temporary = root / 'config.v2.tmp'
    temporary.write_text(json.dumps(config, indent=2))
    temporary.replace(config_path)
    for name in ('event_store.py', 'agent.py'):
        temporary = root / (name + '.v2.tmp')
        shutil.copy2(stage / name, temporary)
        temporary.replace(root / name)
    (root / 'agent.py').chmod(0o755)
    sys.path.insert(0, str(root))
    from event_store import EventStore
    store = EventStore(root)
    store.migrate()
    state_path = root / 'state.json'
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if state.get('ok'): state['last_success_at'] = state.get('updated_at')
    store.save([], store.state() or state)
    print(json.dumps({'ok':True,'database':str(store.path),'events':store.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]}))
    store.close()
