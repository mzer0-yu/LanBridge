"""Independent component preparation stays outside the Web worker Job."""
import os
from pathlib import Path
import re
import shutil
import threading,subprocess
from lbc.security import Error
from lbc.local_runtime import _plain_path, _read_json
from lbc.lifecycle import record

class Maintenance:
    def __init__(self,folder):
        self.folder=folder;self.stop=threading.Event();self.ready=threading.Event()
        self.thread=threading.Thread(target=self.run,name='lbc-components',daemon=True)
    def start(self):self.thread.start();return self
    def close(self):
        self.stop.set();self.thread.join(timeout=90)
        if self.thread.is_alive():raise Error(503,'独立模块维护尚未结束，暂不交接升级')
    def run(self):
        from lbc import ssh_component,tunnel_component,lb_file_daemon
        confirmed = set()
        collected = False
        modules = [('ssh', ssh_component), ('tunnel', tunnel_component)]
        while not self.stop.is_set():
            for name,module in modules:
                if self.stop.is_set():break
                try:
                    if name not in confirmed or not module.supervised(self.folder):
                        previous = module.snapshot(self.folder)
                        result = module.ensure(self.folder)
                        if result['running'] and name not in confirmed:
                            from lbc.updater import installation
                            _, app = installation()
                            expected, _ = module.plan(app)
                            if result['component'] == expected and module.supervised(self.folder):
                                confirmed.add(name)
                        if previous['running'] and result['running'] and result['component'] != previous['component']:
                            cleanup_after_handover(self.folder, name, module, previous['component'], result['component'])
                except (Error,OSError,ValueError,KeyError,subprocess.SubprocessError):
                    record(self.folder,'component-maintenance-failed',reason=name)
            try:
                if not self.stop.is_set():lb_file_daemon.ensure(self.folder)
            except (Error,OSError,ValueError,KeyError,subprocess.SubprocessError):
                record(self.folder,'component-maintenance-failed',reason='file')
            self.ready.set()
            if not collected and not self.stop.is_set():
                collected = prune_after_core_update(self.folder, modules)
            self.stop.wait(2)


def prune_capsules(capsule, schema, policy, *, protected=()):
    """Collect inactive capsules after a verified handover."""
    from lb_layout import retained_rollbacks

    base = _plain_path(capsule.parent)
    keep = {capsule.name, *protected}
    candidates = {}
    for path in base.iterdir():
        if path.name in keep or not re.fullmatch(r"[a-f0-9]{64}", path.name):
            continue
        try:
            marker = _plain_path(path / 'component.json')
            if _read_json(marker) == {'schema': schema, 'digest': path.name}:
                candidates[path.name] = marker.stat().st_mtime
        except (Error, OSError, ValueError):
            continue
    for name in candidates.keys() - retained_rollbacks(candidates, policy):
        try:
            discard_program_copy(base, base / name)
        except (Error, OSError, ValueError):
            pass


def cleanup_after_handover(folder, name, module, previous, active):
    from lbc.updater import installation
    from lb_layout import rollback_retention

    if not isinstance(active, str) or not re.fullmatch(r"[a-f0-9]{64}", active):
        return
    try:
        with module.InstanceLock(folder / (name + '-maintenance.lock'), wait=0):
            confirmed = module.snapshot(folder)
            if confirmed['running'] and confirmed['component'] == active and module.supervised(folder):
                root, _ = installation()
                policy = rollback_retention(root)
                if not isinstance(previous, str) or not re.fullmatch(r"[a-f0-9]{64}", previous):
                    return
                base = root / 'components' / name
                marker = _plain_path(base / previous / 'component.json')
                schema = f'lbc-{name}-capsule/v1'
                if _read_json(marker) == {'schema': schema, 'digest': previous}:
                    os.utime(marker)
                    prune_capsules(base / active, schema, policy)
    except (Error, OSError, ValueError):
        record(folder, 'component-cleanup-deferred', reason=name)


def prune_after_core_update(folder, modules):
    from lbc.updater import installation
    from lb_layout import rollback_retention

    try:
        root, app = installation()
        if (root / 'service-update.json').exists():
            return False
        status = _read_json(folder / 'update-status.json')
        if status.get('phase') != 'completed':
            return False
        job = status.get('job_id')
        if not isinstance(job, str) or not re.fullmatch(r"[a-f0-9]{32}", job):
            return True
        transaction = _read_json(root / 'updates' / job / 'transaction.json')
        previous = transaction.get('old_pointer')
        if (transaction.get('phase') != 'committed' or transaction.get('new_pointer') != app.name
                or not isinstance(previous, str) or not re.fullmatch(r"[a-f0-9]{64}", previous)):
            return True
        policy = rollback_retention(root)
    except (Error, OSError, ValueError):
        return True
    for name, module in modules:
        try:
            with module.InstanceLock(folder / (name + '-maintenance.lock'), wait=0):
                live = module.snapshot(folder)
                if module.supervised(folder) and not live['running']:
                    return False
                active, _ = module.plan(app)
                base = root / 'components' / name
                if not (base / active).is_dir():
                    continue
                keep = (live['component'],) if live['running'] else ()
                prune_capsules(base / active, f'lbc-{name}-capsule/v1', policy, protected=keep)
        except (Error, OSError, ValueError):
            record(folder, 'component-cleanup-deferred', reason=name)
            return False
    try:
        prune_core_history(root, app)
    except (Error, OSError, ValueError):
        record(folder, 'component-cleanup-deferred', reason='core-history')
        return False
    return True


def prune_core_history(root, app):
    """Keep live and pending releases plus the configured rollback history."""
    from lb_layout import retained_rollbacks, rollback_retention
    from lbc.local_runtime import InstanceLock

    with InstanceLock(root / 'update.lock', wait=0):
        if (root / 'service-update.json').exists():
            raise Error(409, '客户端有更新正在切换')
        if _read_json(root / 'current.json').get('release') != app.name:
            raise Error(409, '客户端版本已变化')
        policy = rollback_retention(root)
        obsolete = set()
        protected = {app.name}
        candidates = {}
        finished = []
        for job in (root / 'updates').iterdir():
            if not re.fullmatch(r"[a-f0-9]{32}", job.name):
                continue
            transaction = _plain_path(job / 'transaction.json')
            if not transaction.is_file():
                continue
            data = _read_json(transaction)
            pointers = [digest for digest in (data.get('old_pointer'), data.get('new_pointer'))
                        if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest)]
            if data.get('phase') not in ('committed', 'rolled_back'):
                protected.update(pointers)
                continue
            finished.append(job)
            obsolete.update(pointers)
            previous = data.get('old_pointer')
            if (data.get('phase') == 'committed' and previous in pointers and previous != app.name
                    and _plain_path(root / 'releases' / previous).is_dir()):
                candidates[previous] = max(candidates.get(previous, 0), transaction.stat().st_mtime)
        for job in finished:
            for name in ('package.zip', 'staged', 'verified'):
                discard_program_copy(root, job / name)
        keep = protected | retained_rollbacks(candidates, policy)
        for digest in obsolete - keep:
            discard_program_copy(root, root / 'releases' / digest)


def discard_program_copy(root, path):
    path = _plain_path(path)
    if not path.exists():
        return
    root = root.resolve(strict=True)
    target = path.resolve(strict=True)
    if target == root or not target.is_relative_to(root):
        raise ValueError('Unexpected LBC program path')
    if path.is_dir():
        for folder, dirs, files in path.walk():
            for child in (*dirs, *files):
                _plain_path(folder / child)
        shutil.rmtree(path)
    else:
        path.unlink()
