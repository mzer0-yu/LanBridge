from pathlib import Path
from types import SimpleNamespace as N
import threading,time,json
import pytest
from lbc.core_recovery import Recovery
from lbc.watchdog import control
from lbc.local_runtime import _atomic
from lbc.security import Error,private_dir

def manager(tmp_path):
 folder=private_dir(tmp_path/'state');control(folder,{'connection_desired':True})
 value={'credential_ready':True,'running':False,'state':'stopped'};calls=[]
 m=N(folder=folder,operation=threading.Lock(),child=None,state=lambda:dict(value))
 def connect():
  calls.append(time.monotonic());m.child=N(poll=lambda:None);value.update(running=True,state='connecting');return {'connected':True}
 m.connect=connect;return m,value,calls

def test_core_exit_recovers_without_replacing_healthy_web(tmp_path):
 m,value,calls=manager(tmp_path);r=Recovery(m);r.step();assert len(calls)==1 and r.phase=='healthy'
 value.update(running=False,state='stopped');m.child=N(poll=lambda:91)
 r.step();assert len(calls)==2 and r.recoveries==1 and r.last_recovery_ms<500
 assert m.operation.acquire(False);m.operation.release()

@pytest.mark.parametrize('state,error',[('revoked',None),('error','identity-rejected')])
def test_rejected_identity_is_never_restarted(tmp_path,state,error):
 m,v,calls=manager(tmp_path);v.update(state=state,error_code=error);r=Recovery(m);r.step()
 assert not calls and r.phase=='blocked'

def test_manual_disconnect_and_disabled_monitor_win(tmp_path):
 m,v,calls=manager(tmp_path);r=Recovery(m)
 control(m.folder,{'connection_desired':False});r.step();assert not calls
 control(m.folder,{'connection_desired':True,'enabled':False});r.step();assert len(calls)==1
 m.child=N(poll=lambda:91);v['running']=False;r.step();assert len(calls)==1 and r.phase=='disabled'

def test_component_bootstrap_gates_core_but_not_web(tmp_path):
 import os
 m,v,calls=manager(tmp_path);r=Recovery(m)
 _atomic(m.folder/'watch-status.json',{'worker_pid':os.getpid(),'components_ready':False})
 r.step();assert not calls and r.phase=='components'
 _atomic(m.folder/'watch-status.json',{'worker_pid':os.getpid(),'components_ready':True})
 r.step();assert len(calls)==1

def test_existing_component_ownership_does_not_delay_core_reconnect(tmp_path):
 import os
 m,_,calls=manager(tmp_path);r=Recovery(m)
 _atomic(m.folder/'watch-status.json',{'worker_pid':os.getpid(),'components_ready':False})
 _atomic(m.folder/'ssh-component-enabled.json',{})
 r.step();assert not calls and r.phase=='components'
 _atomic(m.folder/'tunnel-component-enabled.json',{})
 r.step();assert len(calls)==1 and r.phase=='healthy'


def test_persistent_restart_budget_survives_web_recreation(tmp_path):
 m,v,calls=manager(tmp_path)
 for i in range(5):
  m.child=None;v['running']=False;Recovery(m).step()
 assert len(calls)==5
 m.child=None;v['running']=False;r=Recovery(m);r.step()
 assert len(calls)==5 and r.phase=='backoff' and r.next_retry>time.time()

@pytest.mark.parametrize("payload", [
    b'{"attempts":null}',
    b'{"attempts":[' + b'9' * 320 + b']}',
    b'{"attempts":',
    b'[]',
])
def test_corrupt_restart_history_does_not_prevent_recovery(tmp_path, payload):
    node, _, calls = manager(tmp_path)
    history = node.folder / "core-recovery.json"
    history.write_bytes(payload)

    recovery = Recovery(node)
    recovery.step()

    assert recovery.phase == "healthy"
    assert len(calls) == 1
    assert len(json.loads(history.read_bytes())["attempts"]) == 1


def test_valid_restart_budget_survives_bad_entries(tmp_path):
    node, _, calls = manager(tmp_path)
    history = node.folder / "core-recovery.json"
    _atomic(history, {"attempts": [time.time()] * 5 + [10**320, None]})

    recovery = Recovery(node)
    recovery.step()

    assert recovery.phase == "backoff"
    assert not calls


def test_core_is_not_started_if_restart_history_cannot_be_saved(tmp_path, monkeypatch):
    node, _, calls = manager(tmp_path)
    history = node.folder / "core-recovery.json"
    history.write_bytes(b'{"attempts":null}')

    def reject_write(path, value):
        assert path == history
        raise PermissionError("simulated write failure")

    monkeypatch.setattr("lbc.core_recovery._atomic", reject_write)
    recovery = Recovery(node)
    recovery.step()

    assert recovery.phase == "backoff"
    assert not calls


def test_operation_lock_prevents_racing_user_actions(tmp_path):
 m,v,calls=manager(tmp_path);r=Recovery(m);m.operation.acquire()
 try:r.step();assert not calls
 finally:m.operation.release()
 r.step();assert len(calls)==1

def test_bounded_journal_drops_unapproved_fields(tmp_path):
 from lbc.lifecycle import record
 folder=private_dir(tmp_path/'state')
 for i in range(1200):record(folder,'core-ready',duration_ms=10,password='never-log-me',command='no command')
 files=list(folder.glob('lifecycle*.jsonl'));assert len(files)<=2
 for p in files:
  assert p.stat().st_size<66000 and 'never-log-me' not in p.read_text() and 'no command' not in p.read_text()


def test_core_hang_recovers_only_the_owned_process(tmp_path):
 m,value,calls=manager(tmp_path)
 owned=N(pid=123,poll=lambda:None,wait=lambda timeout:None)
 kills=[]
 def kill():
  kills.append(owned.pid)
  value.update(running=False,state='stopped')
  owned.poll=lambda:-9
 owned.kill=kill
 m.child=owned
 r=Recovery(m)
 value.update(running=True,state='unresponsive',pid=321)
 r.step();assert not kills and not calls
 value['pid']=123
 r.step();assert kills==[123] and len(calls)==1 and r.phase=='healthy'


def test_guardian_progress_ignores_stale_other_generations(tmp_path):
 from lbc.lifeline import guardian_stalled

 path=tmp_path/'guardian-heartbeat.json'
 owner='a'*32
 _atomic(path,{'pid':42,'owner':owner,'progress':60.0,'phase':'running'})
 assert not guardian_stalled(tmp_path,42,owner,50.0,104.9)
 assert guardian_stalled(tmp_path,42,owner,50.0,105.1)
 assert guardian_stalled(tmp_path,42,'b'*32,50.0,95)
 _atomic(path,{'pid':42,'owner':owner,'progress':60.0,'phase':'updating'})
 assert not guardian_stalled(tmp_path,42,owner,50.0,299)
 assert guardian_stalled(tmp_path,42,owner,50.0,301)


def test_recovery_readiness_reports_restart_only_task(tmp_path, monkeypatch):
    from lbc import updater
    from lbc.unattended.core_recovery import recovery_readiness

    install = tmp_path / "install"
    (install / "bin").mkdir(parents=True)
    (install / "bin" / "restart-lbc-task.marker").touch()
    monkeypatch.setattr(updater, "installation", lambda: (install, install))
    monkeypatch.setattr(updater, "release_trust", lambda root: None)
    status = recovery_readiness(tmp_path)
    assert status["restart_task_installed"] is True
    assert status["maintenance_tasks_installed"] is False


def test_restart_budget_survives_wall_clock_rollback(tmp_path, monkeypatch):
    from lbc.unattended import core_recovery

    node, _, calls = manager(tmp_path)
    wall = time.time()
    history = node.folder / "core-recovery.json"
    _atomic(history, {"attempts": [wall + offset for offset in (1201, 1200, 1202, 1203, 1204)]})
    recovery = Recovery(node)

    recovery.step()
    assert recovery.phase == "backoff" and not calls
    assert recovery.next_retry > wall + 590
    assert max(json.loads(history.read_bytes())["attempts"]) < wall + 5

    retry_at = recovery.retry_at
    monkeypatch.setattr(core_recovery.time, "time", lambda: wall + 3600)
    recovery.step()
    assert not calls and recovery.retry_at == retry_at


def test_recovery_rechecks_current_state_under_operation_lock(tmp_path):
    node, value, calls = manager(tmp_path)
    observations = iter([dict(value), dict(value, running=True, state="connecting")])
    node.state = lambda: next(observations)

    recovery = Recovery(node)
    recovery.step()

    assert not calls
    assert recovery.phase == "healthy"
    assert not (node.folder / "core-recovery.json").exists()


def test_control_health_marks_old_generation_as_historical(tmp_path):
    from lbc.local_runtime import InstanceLock, status
    from lbc.unattended.control_health import ControlHealth

    first, second = "a" * 32, "b" * 32
    ControlHealth(tmp_path, generation=first).heartbeat()
    runtime = tmp_path / "runtime.json"
    with InstanceLock(tmp_path / "run.lock"):
        _atomic(runtime, {"generation": second, "state": "online", "updated_at": time.time()})
        assert status(tmp_path)["control_health"]["current"] is False
        current = ControlHealth(tmp_path, generation=second)
        current.transition("awaiting-heartbeat")
        assert status(tmp_path)["control_health"] | {"timeline": []} == {
            "schema": "lbc-control-health/v1", "generation": second,
            "state": "awaiting-heartbeat", "current": True, "timeline": [],
            "updated_at": current.data["updated_at"], "last_heartbeat_at": current.data["last_heartbeat_at"],
        }
        current.heartbeat()
        assert status(tmp_path)["control_health"]["state"] == "healthy"
    assert status(tmp_path)["control_health"]["current"] is False
