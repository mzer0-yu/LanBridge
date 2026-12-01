"""Real owned process failures, recovery, and intentional-stop boundaries."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from lbc.security import Error
from lbc.local_runtime import _read_json
from lbc.watchdog import control,configure,snapshot,connection_failed,alive

def wait_until(fn,timeout=25):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        try:
            result=fn()
            if result:return result
        except (Error,OSError,ValueError,KeyError):pass
        time.sleep(.1)
    raise AssertionError('Expected watchdog transition did not complete')

def test_policy_and_recovery_boundaries(tmp_path):
    cfg=control(tmp_path)
    for bad in ({'enabled':1,'interval_seconds':10},{'enabled':True,'interval_seconds':True},{'enabled':False,'interval_seconds':4},{'enabled':True,'interval_seconds':301},{'enabled':True}):
        with pytest.raises(Error):configure(tmp_path,bad)
    normal={'running':True,'credential_ready':True,'state':'reconnecting'}
    assert not connection_failed(cfg,normal)
    assert connection_failed(cfg,normal|{'running':False})
    assert connection_failed(cfg,normal|{'state':'unresponsive'})
    assert not connection_failed(cfg,normal|{'running':False,'state':'revoked'})
    assert not connection_failed(cfg,normal|{'running':False,'error_code':'identity-rejected'})
    assert not connection_failed(cfg|{'connection_desired':False},normal|{'running':False})
    assert not connection_failed(cfg,normal|{'credential_ready':False,'running':False})

@pytest.mark.skipif(os.name!='nt',reason='Windows Job descendant cleanup')
def test_owned_job_reclaims_worker_and_descendant():
    from ctypes import wintypes as w
    from lbc.watchdog import OwnedGroup
    # The helper waits before creating a descendant, just like the actual worker gate.
    code='import sys,subprocess,time;sys.stdin.readline();p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(90)"]);print(p.pid,flush=True);time.sleep(90)'
    child=subprocess.Popen([sys._base_executable,'-c',code],stdin=subprocess.PIPE,stdout=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW)
    group=OwnedGroup(child);handle=None
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD];kernel.OpenProcess.restype=w.HANDLE
    kernel.WaitForSingleObject.argtypes=[w.HANDLE,w.DWORD];kernel.CloseHandle.argtypes=[w.HANDLE]
    try:
        child.stdin.write(b'go\n');child.stdin.flush()
        descendant=int(child.stdout.readline())
        handle=kernel.OpenProcess(0x100000,False,descendant);assert handle
        group.terminate()
        assert kernel.WaitForSingleObject(handle,5000)==0
    finally:
        if child.poll() is None:group.terminate()
        group.close()
        if handle:kernel.CloseHandle(handle)


@pytest.mark.parametrize('failure', ['worker_exit', 'health_timeout'])
def test_unready_worker_never_starts_optional_components(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace

    from lbc import local_web, module_maintenance, watchdog

    control(tmp_path, {'interval_seconds': 300})
    clock = 0

    def advance(seconds):
        nonlocal clock
        clock += seconds

    monkeypatch.setattr(watchdog, 'time', SimpleNamespace(
        time=lambda: clock, monotonic=lambda: clock, sleep=advance))
    monkeypatch.setattr(local_web, 'web_status', lambda folder: {})
    child = SimpleNamespace(pid=123, poll=lambda: 1 if failure == 'worker_exit' else None)
    monkeypatch.setattr(watchdog, 'subprocess', SimpleNamespace(
        Popen=lambda *args, **kwargs: child,
        DEVNULL=subprocess.DEVNULL, CREATE_NO_WINDOW=getattr(subprocess, 'CREATE_NO_WINDOW', 0)))

    def start_maintenance(folder):
        pytest.fail('Unready worker started optional maintenance')

    monkeypatch.setattr(module_maintenance, 'Maintenance', start_maintenance)

    def failed_probe(folder, *, expected_pid):
        assert expected_pid == child.pid
        raise OSError('Worker is not listening')

    monkeypatch.setattr(watchdog, 'probe', failed_probe)
    cleanups = []
    monkeypatch.setattr(watchdog, 'OwnedGroup', lambda process: SimpleNamespace(
        terminate=lambda: cleanups.append(process), close=lambda: cleanups.append('closed')))
    states = []
    atomic = watchdog._atomic

    def capture_status(path, value):
        if path.name == 'watch-status.json':
            states.append(value)
            if value['phase'] == 'backoff':
                control(tmp_path, {'web_desired': False})
        return atomic(path, value)

    monkeypatch.setattr(watchdog, '_atomic', capture_status)
    assert watchdog.supervise(tmp_path, open_browser=False, resume_intent=True) == {'stopped': True}
    assert cleanups == [child, 'closed']
    assert [item['phase'] for item in states] == ['starting', 'backoff', 'stopped']
    assert states[1]['worker_pid'] is None
    assert not states[1]['components_ready']
    assert clock < 16

@pytest.mark.parametrize("monitor_name", ["lifeline", "supervisor"])
def test_disabled_monitor_stays_stopped_after_attempt_window(tmp_path, monkeypatch, monitor_name):
    from importlib import import_module
    from types import SimpleNamespace

    from lbc import local_web, update_guardian

    monitor = import_module(f"lbc.unattended.{monitor_name}")
    clock = 10.0
    sleeps = 0
    launches = []

    def sleep(seconds):
        nonlocal clock, sleeps
        sleeps += 1
        clock += 601 if sleeps == 1 else seconds
        if sleeps >= 3:
            control(tmp_path, {"web_desired": False})

    def start_child(*args, **kwargs):
        launches.append(clock)
        return SimpleNamespace(pid=123, poll=lambda: 1, wait=lambda **kwargs: 1)

    control(tmp_path, {"enabled": False})
    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=lambda: clock, monotonic=lambda: clock, sleep=sleep))
    monkeypatch.setattr(monitor, "subprocess", SimpleNamespace(Popen=start_child, DEVNULL=subprocess.DEVNULL,
                        CREATE_NO_WINDOW=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
    monkeypatch.setattr(local_web, "web_status", lambda folder: {})
    monkeypatch.setattr(update_guardian, "start_importer", lambda folder: None)
    if monitor_name == "supervisor":
        monkeypatch.setattr(monitor, "OwnedGroup", lambda child: SimpleNamespace(terminate=lambda: None, close=lambda: None))
    assert monitor.supervise(tmp_path, open_browser=False, resume_intent=True) == {"stopped": True}
    assert len(launches) == 1


@pytest.mark.parametrize("checked_at", [None, "invalid", float("nan"), float("inf"), 2**53])
def test_invalid_watchdog_timestamp_is_stale(tmp_path, monkeypatch, checked_at):
    from lbc import watchdog

    monkeypatch.setattr(watchdog, "alive", lambda folder: True)
    (tmp_path / "watch-status.json").write_text(json.dumps({"phase": "healthy", "checked_at": checked_at}), encoding="utf-8")
    report = snapshot(tmp_path)
    assert report["phase"] == "stale"
    assert "checked_at" not in report


@pytest.mark.parametrize("raw", [b"[]", b"[" * 1100 + b"]" * 1100])
def test_malformed_http_health_reply_is_a_probe_failure(tmp_path, monkeypatch, raw):
    from types import SimpleNamespace
    from lbc import watchdog

    closed = []
    response = SimpleNamespace(status=200, read=lambda size: raw)
    connection = SimpleNamespace(request=lambda *args, **kwargs: None,
                                 getresponse=lambda: response, close=lambda: closed.append(True))
    monkeypatch.setattr(watchdog, "load_private", lambda path: {"port": 1234, "token": "fixture"})
    monkeypatch.setattr(watchdog.http.client, "HTTPConnection", lambda *args, **kwargs: connection)
    with pytest.raises(OSError):
        watchdog.probe(tmp_path, expected_pid=123)
    assert closed == [True]


def test_supervisor_releases_resources_when_component_cleanup_times_out(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lbc import local_web, module_maintenance, update_guardian, updater, watchdog

    calls = []
    child = SimpleNamespace(pid=123, poll=lambda: None, wait=lambda **kwargs: calls.append("worker"))
    group = SimpleNamespace(close=lambda: calls.append("job"))
    monkeypatch.setattr(watchdog, "subprocess", SimpleNamespace(
        Popen=lambda *args, **kwargs: child, DEVNULL=subprocess.DEVNULL,
        CREATE_NO_WINDOW=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
    monkeypatch.setattr(watchdog, "OwnedGroup", lambda child: group)
    monkeypatch.setattr(local_web, "web_status", lambda folder: {})
    monkeypatch.setattr(update_guardian, "start_importer", lambda folder: None)
    monkeypatch.setattr(updater, "pending", lambda folder: False)

    def healthy_then_stop(folder, *, expected_pid):
        control(folder, {"web_desired": False})
        return {}

    def close_components():
        raise Error(503, "component cleanup timed out")

    maintenance = SimpleNamespace(ready=SimpleNamespace(is_set=lambda: True), close=close_components)
    monkeypatch.setattr(module_maintenance, "Maintenance", lambda folder: SimpleNamespace(start=lambda: maintenance))
    monkeypatch.setattr(watchdog, "probe", healthy_then_stop)

    with pytest.raises(Error, match="component cleanup timed out"):
        watchdog.supervise(tmp_path, open_browser=False, resume_intent=True)
    assert calls == ["worker", "job"]
    assert not alive(tmp_path)
    assert _read_json(tmp_path / "watch-status.json")["phase"] == "stopped"


def test_sshex_inbox_starts_before_failed_core_and_closes_on_stop(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lbc import sshex_unattended, local_web, updater, watchdog

    install = tmp_path / "install"
    (install / "bin").mkdir(parents=True)
    (install / "bin/sshex-unattended.enabled").touch()
    control(tmp_path)
    seen = []

    class Importer:
        def __init__(self, folder):
            assert folder == tmp_path

        def start(self):
            seen.append("inbox started")
            return self

        def close(self):
            seen.append("inbox stopped")

    def spawn(*args, **kwargs):
        assert seen == ["inbox started"]
        control(tmp_path, {"web_desired": False})
        return SimpleNamespace(pid=123, poll=lambda: 1)

    monkeypatch.setattr(updater, "installation", lambda: (install, install))
    monkeypatch.setattr(sshex_unattended, "Importer", Importer)
    monkeypatch.setattr(local_web, "web_status", lambda folder: {})
    monkeypatch.setattr(watchdog, "subprocess", SimpleNamespace(
        Popen=spawn, DEVNULL=subprocess.DEVNULL, CREATE_NO_WINDOW=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
    monkeypatch.setattr(watchdog, "OwnedGroup", lambda child: SimpleNamespace(
        terminate=lambda: None, close=lambda: None))
    assert watchdog.supervise(tmp_path, open_browser=False, resume_intent=True) == {"stopped": True}
    assert seen == ["inbox started", "inbox stopped"]


def test_component_readiness_is_published_before_next_watchdog_check(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from lbc import local_web, module_maintenance, watchdog

    control(tmp_path, {'interval_seconds': 300})
    clock = [0.0]
    monkeypatch.setattr(watchdog, 'time', SimpleNamespace(
        time=lambda: clock[0], monotonic=lambda: clock[0],
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    monkeypatch.setattr(local_web, 'web_status', lambda folder: {})
    child = SimpleNamespace(pid=123, poll=lambda: None, wait=lambda **options: 0)
    monkeypatch.setattr(watchdog, 'subprocess', SimpleNamespace(
        Popen=lambda *args, **kwargs: child, DEVNULL=subprocess.DEVNULL,
        CREATE_NO_WINDOW=getattr(subprocess, 'CREATE_NO_WINDOW', 0)))
    monkeypatch.setattr(watchdog, 'OwnedGroup', lambda child: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(watchdog, 'probe', lambda folder, expected_pid: {})
    maintenance = SimpleNamespace(ready=SimpleNamespace(is_set=lambda: clock[0] >= 1.0),
                                  close=lambda: None)
    monkeypatch.setattr(module_maintenance, 'Maintenance',
                        lambda folder: SimpleNamespace(start=lambda: maintenance))
    atomic = watchdog._atomic
    ready_at = []

    def capture_status(path, value):
        result = atomic(path, value)
        if path.name == 'watch-status.json' and value['phase'] == 'healthy':
            assert value['components_ready'] is True
            assert value['worker_pid'] == child.pid
            ready_at.append(clock[0])
            control(tmp_path, {'web_desired': False})
        return result

    monkeypatch.setattr(watchdog, '_atomic', capture_status)
    assert watchdog.supervise(tmp_path, open_browser=False, resume_intent=True) == {'stopped': True}
    assert ready_at == [1.0]


@pytest.fixture
def monitored(tmp_path):
    from lbc.local_web import WebClient,stop_web
    folder=tmp_path/'state';control(folder,{'interval_seconds':5})
    entry=Path(__file__).resolve().parents[2]/'src/lbc-core.py'
    args=[sys.executable,'-B',str(entry),'--state',str(folder),'supervise']
    if os.name=='nt' and sys.prefix!=sys.base_prefix:
        args=[sys._base_executable,'-B','-c','import sys,runpy;sys.path[:]=%r;sys.argv=%r;runpy.run_path(%r,run_name="__main__")'%(sys.path,args[2:],str(entry))]
    child=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
    try:
        client=wait_until(lambda:WebClient(folder))
        yield folder,child,client
    finally:
        try:stop_web(folder)
        except (Error,OSError):control(folder,{'web_desired':False})
        try:child.wait(timeout=35)
        except subprocess.TimeoutExpired:child.kill();child.wait()

def test_web_cli_mcp_policy_and_manual_quit(monitored):
    from lbc.local_web import stop_web
    from lbc.mcp_local import invoke
    folder,child,client=monitored
    assert client.call('/api/status')['watchdog']['running']
    assert invoke(folder,'lbc_watchdog_status',{})['interval_seconds']==5
    assert invoke(folder,'lbc_watchdog_config',{'enabled':False,'interval_seconds':6})['enabled'] is False
    with pytest.raises(Error):invoke(folder,'lbc_watchdog_config',{'enabled':'false','interval_seconds':6})
    assert client.call('/api/watchdog',{'enabled':True,'interval_seconds':5})['enabled']
    client.call('/api/disconnect',{})
    assert not control(folder)['connection_desired']
    stop_web(folder)
    assert child.wait(timeout=10)==0 and not alive(folder)
    assert not control(folder)['web_desired']
    time.sleep(.5)
    assert not alive(folder)

@pytest.mark.skipif(os.name!='nt',reason='Windows crash with disabled monitor')
def test_disabled_monitor_does_not_restart_dead_backend(monitored):
    from ctypes import wintypes as w
    from lbc.local_web import stop_web
    folder,child,client=monitored
    client.call('/api/watchdog',{'enabled':False,'interval_seconds':5})
    record=_read_json(folder/'watch-status.json')
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD];kernel.OpenProcess.restype=w.HANDLE
    kernel.TerminateProcess.argtypes=[w.HANDLE,w.UINT];kernel.CloseHandle.argtypes=[w.HANDLE]
    handle=kernel.OpenProcess(1,False,record['worker_pid']);assert handle
    try:assert kernel.TerminateProcess(handle,92)
    finally:kernel.CloseHandle(handle)
    wait_until(lambda:snapshot(folder)['phase']=='disabled')
    time.sleep(.5)
    assert snapshot(folder)['recoveries']==0 and child.poll() is None
    # Even with no HTTP listener, the named CLI helper can stop the local supervisor.
    stop_web(folder)
    assert not alive(folder)

@pytest.mark.skipif(os.name!='nt',reason='Windows owned-job failure injection')
@pytest.mark.parametrize('fault',['crash','hang'])
def test_real_worker_crash_or_hang_recovers_same_port_and_session(monitored,fault):
    from ctypes import wintypes as w
    from lbc.local_web import WebClient,web_status
    folder,child,client=monitored
    old=web_status(folder);cookie,csrf=client.cookie,client.csrf
    record=_read_json(folder/'watch-status.json')
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD];kernel.OpenProcess.restype=w.HANDLE
    kernel.TerminateProcess.argtypes=[w.HANDLE,w.UINT];kernel.CloseHandle.argtypes=[w.HANDLE]
    # Only this test's freshly launched worker is targeted; never a real installed device.
    handle=kernel.OpenProcess(0x0801,False,record['worker_pid']);assert handle
    try:
        if fault=='crash':assert kernel.TerminateProcess(handle,91)
        else:
            nt=ctypes.WinDLL('ntdll');nt.NtSuspendProcess.argtypes=[w.HANDLE];nt.NtSuspendProcess.restype=ctypes.c_long
            assert nt.NtSuspendProcess(handle)==0
        new=wait_until(lambda:(lambda v:v if v.get('web_running') and v.get('instance_id')!=old['instance_id'] else None)(web_status(folder)),timeout=50)
        assert new['port']==old['port'] and child.poll() is None
        recovered=WebClient(folder)
        recovered.cookie=cookie;recovered.csrf=csrf
        assert recovered.call('/api/status')['watchdog']['recoveries']>=1
        assert control(folder)['connection_desired'] is True
    finally:kernel.CloseHandle(handle)
