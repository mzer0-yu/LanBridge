"""Manual-session supervision: no boot tasks, services, PID lookup or server changes."""
import contextlib
from collections import deque
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
import webbrowser

from lbc.local_runtime import InstanceLock, _atomic, _read_json, _plain_path
from lbc.security import Error, private_dir, load_private

DEFAULT={'enabled':True,'interval_seconds':10,'web_desired':True,'connection_desired':True}

def control(folder,changes=None):
    folder=_plain_path(folder)
    if not folder.exists():folder=private_dir(folder)
    if not folder.is_dir():raise Error(400,'监控状态目录无效')
    with InstanceLock(folder/'watch-control.lock',wait=3):
        path=folder/'watch-control.json'
        value=DEFAULT.copy()
        if path.exists():
            saved=_read_json(path)
            if set(saved)!=set(DEFAULT):raise Error(409,'监控配置无效，请核对本机状态')
            value.update(saved)
        if changes is not None:
            if not isinstance(changes,dict) or set(changes)-set(DEFAULT):raise Error(400,'监控配置字段无效')
            value.update(changes)
        if any(type(value[k]) is not bool for k in ('enabled','web_desired','connection_desired')) or type(value['interval_seconds']) is not int or not 5<=value['interval_seconds']<=300:
            raise Error(400,'监控开关须为布尔值，检查周期须为5–300秒整数')
        if changes is not None:_atomic(path,value)
        return value

def alive(folder):
    path=Path(folder)/'watch.lock'
    if not path.exists():return False
    try:
        with InstanceLock(path,wait=0):return False
    except Error as e:
        if e.status==409:return True
        raise

def snapshot(folder):
    config=control(folder)
    result={'running':alive(folder),'enabled':config['enabled'],'interval_seconds':config['interval_seconds'],
            'connection_desired':config['connection_desired'],'phase':'not_running','recoveries':0,
            'failure_threshold':3,'restart_limit':5,'restart_window_seconds':600}
    try:
        saved=_read_json(Path(folder)/'watch-status.json')
        for key in ('phase','recoveries','failures','next_retry_at','worker_pid','components_ready','web_start_ms'):
            if key in saved:result[key]=saved[key]
        checked_at = saved.get('checked_at')
        now = time.time()
        valid_timestamp = type(checked_at) in (int, float) and 0 <= checked_at <= now
        if valid_timestamp:
            result['checked_at'] = checked_at
        if result['running'] and (not valid_timestamp or now - checked_at > max(45, config['interval_seconds'] * 3 + 10)):
            result['phase'] = 'stale'
    except (Error, OSError, ValueError, RecursionError):
        if result['running']:
            result['phase'] = 'stale'
    if not result['running']:result['phase']='not_running'
    elif not config['enabled']:result['phase']='disabled'
    return result

def configure(folder,data):
    if not isinstance(data,dict) or set(data)!={'enabled','interval_seconds'}:raise Error(400,'需要监控开关与检查周期')
    control(folder,data)
    return snapshot(folder)

def connection_failed(config,runtime):
    return bool(config['connection_desired'] and runtime.get('credential_ready') and runtime.get('state')!='revoked'
        and runtime.get('error_code')!='identity-rejected' and (not runtime['running'] or runtime.get('state')=='unresponsive'))

class OwnedGroup:
    """Only the child we just created, and its descendants, may be terminated."""
    def __init__(self, child):
        self.child = child
        self.job = None
        if os.name == 'nt':
            from lbc.windows_job import WindowsJob

            self.job = WindowsJob()
            try:
                self.job.attach(child._handle)
            except BaseException:
                self.job.close()
                raise

    def terminate(self):
        if self.job:
            self.job.terminate()
        elif os.name != 'nt':
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.child.pid, signal.SIGKILL)
        elif self.child.poll() is None:
            self.child.kill()
        self.child.wait(timeout=10)

    def close(self):
        if self.job:
            self.job.close()
            self.job = None


def probe(folder, *, expected_pid=None):
    """One bounded authenticated request; never confuse remote network loss with a hang."""
    saved=load_private(Path(folder)/'web-endpoint.secret')
    if saved.get('management_transport') == 'named_pipe' or saved.get('management_pipe_only') is True:
        from lbc.windows_pipe import management_request
        value = management_request(folder, {'operation':'health','token':saved['token']}, 2,
                                   expected_pid=expected_pid)
        if not isinstance(value, dict) or value.get('schema') != 'lbc-web/v1':
            raise OSError('Invalid worker health response')
        return value
    connection=http.client.HTTPConnection('127.0.0.1',saved['port'],timeout=2)
    try:
        connection.request('GET','/health',headers={'X-LBC-Launch':saved['token']})
        response=connection.getresponse();raw=response.read(16385)
        if response.status!=200 or len(raw)>16384:raise OSError('健康检查未就绪')
        try:
            value = json.loads(raw)
        except RecursionError as error:
            raise OSError('健康检查响应结构过深') from error
        if not isinstance(value, dict) or value.get('schema') != 'lbc-web/v1':
            raise OSError('健康检查不匹配')
        if expected_pid is not None and value.get('pid') != expected_pid:
            raise OSError('Health response belongs to a different worker')
        return value
    finally:connection.close()

def worker_gate(folder,generation):
    # No business process is created until the parent has assigned the Windows Job.
    deadline=time.monotonic()+15
    while time.monotonic()<deadline:
        if not alive(folder):raise Error(409,'客户端监控已经退出')
        try:
            record=_read_json(Path(folder)/'watch-status.json')
            if record.get('generation')==generation and record.get('worker_pid')==os.getpid():return
        except (OSError,ValueError,Error):pass
        time.sleep(.05)
    raise Error(503,'客户端监控尚未确认进程组')

def supervise(folder,open_browser=True,port=None,resume_intent=False):
    from lbc.local_web import browser_url, web_status
    folder=private_dir(folder)
    if port is not None and (type(port) is not int or not 1024<=port<=65535):raise Error(400,'端口须为1024–65535整数')
    lock=InstanceLock(folder/'watch.lock',wait=.1)
    try:lock.acquire()
    except Error as e:
        if e.status!=409:raise
        # The first launcher may still be starting the child; don't spawn a second one.
        for _ in range(80):
            try:
                value=web_status(folder)
                if value.get('web_running'):break
            except (OSError,Error,ValueError):pass
            time.sleep(.1)
        else:raise Error(503,'监控正在恢复后台，请稍后重新检测')
        if port is not None and value['port']!=port:raise Error(409,'后台已运行，请先关闭实例再修改端口')
        if open_browser:webbrowser.open(browser_url(folder))
        return {'opened':True,'already_running':True}
    child=group=None;handed_over=False;components_ready=False;web_started_ms=None;maintenance=None
    from lbc.lifecycle import record
    generation=secrets.token_hex(16);recoveries=0;failures=0;attempts=deque();next_retry=0
    importer = None
    started_once = False
    last_heartbeat = 0.0
    owner_generation = os.environ.get('LBC_LIFELINE_GENERATION', '')
    launch_id = os.environ.get('LBC_UPDATE_START_ID')

    def heartbeat(phase='running'):
        nonlocal last_heartbeat
        now = time.monotonic()
        if len(owner_generation) != 32 or (phase == 'running' and now - last_heartbeat < 2):
            return
        _atomic(folder/'guardian-heartbeat.json', {'pid': os.getpid(), 'owner': owner_generation,
                                                  'progress': now, 'phase': phase})
        last_heartbeat = now

    def retry_delay():
        return 0 if len(attempts) == 1 else min(60, 2**min(len(attempts)-1, 6))

    def publish(phase):
        checked_at = time.time()
        remaining = next_retry - time.monotonic()
        _atomic(folder/'watch-status.json',{'generation':generation,'launch_id':launch_id,'worker_pid':child.pid if child else None,
            'phase':phase,'checked_at':checked_at,'recoveries':recoveries,'failures':failures,
            'next_retry_at':checked_at+remaining if remaining>0 else None,'components_ready':components_ready,'web_start_ms':web_started_ms})
    try:
        # Never adopt an existing unmanaged process or terminate it by a saved PID.
        try:existing=web_status(folder)
        except (Error,OSError):existing={}
        if existing.get('web_running'):
            if port is not None and existing['port']!=port:raise Error(409,'请先关闭已有后台再修改端口')
            if open_browser:webbrowser.open(browser_url(folder))
            return {'opened':True,'already_running':True,'monitor_requires_restart':True}
        if not resume_intent:control(folder,{'web_desired':True,'connection_desired':True})
        from lbc import updater
        from lbc.update_guardian import start_importer, try_handover

        importer = start_importer(folder)
        while True:
            heartbeat()
            config=control(folder)
            if not config['web_desired']:break
            update_deferred=False
            if updater.pending(folder):
                def stop_worker():
                    nonlocal child,group
                    if maintenance:maintenance.close()
                    from lbc.local_runtime import request_stop
                    with contextlib.suppress(Error,OSError):request_stop(folder,5)
                    if group:group.terminate();group.close()
                    group=None;child=None
                def release_guardian():
                    nonlocal handed_over
                    from .lifeline import handover
                    handover(folder)
                    handed_over=True;lock.close()
                if try_handover(folder, heartbeat, stop_worker, release_guardian):
                    return {'updated':True}
                update_deferred=updater.pending(folder)
            now=time.monotonic()
            if child is None:
                while attempts and now-attempts[0]>=600:attempts.popleft()
                if started_once and not config['enabled']:
                    publish('disabled');time.sleep(1);continue
                if len(attempts)>=5 or now<next_retry:
                    if len(attempts)>=5:next_retry=max(next_retry,attempts[0]+600)
                    publish('backoff');time.sleep(1);continue
                if attempts:recoveries+=1
                attempts.append(now)
                started_once = True
                entry=Path(__file__).resolve().parents[2]/'lbc-core.py'
                env={k:v for k,v in os.environ.items() if not k.startswith('PYTHON') and k!='VIRTUAL_ENV'}
                args=[sys.executable,'-X','utf8','-B',str(entry),'--state',str(folder),'web-worker','--generation',generation]
                if port is not None:args+=['--port',str(port)]
                if os.name == 'nt' and (entry.parent / 'source_layout.py').is_file():
                    # Pass Dev dependencies through each managed launch, including
                    # when the guardian already uses the base Windows interpreter.
                    code='import sys,runpy;sys.path[:]=%r;sys.argv=%r;runpy.run_path(%r,run_name="__main__")'%(sys.path,args[args.index(str(entry)):],str(entry))
                    args=[sys._base_executable,'-X','utf8','-B','-c',code]
                child=subprocess.Popen(args,cwd=entry.parent,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0,start_new_session=os.name!='nt')
                try:group=OwnedGroup(child)
                except BaseException:
                    if child.poll() is None:child.kill();child.wait()
                    raise
                components_ready=False;web_started_ms=None;worker_started=time.monotonic();failures=0
                publish('starting')
                record(folder,'web-worker-start',worker_pid=child.pid,recoveries=recoveries)
                deadline=time.monotonic()+15
                while time.monotonic()<deadline and child.poll() is None:
                    heartbeat()
                    try:
                        probe(folder, expected_pid=child.pid)
                        web_started_ms=round((time.monotonic()-worker_started)*1000,2)
                        record(folder,'web-api-ready',duration_ms=web_started_ms)
                        if open_browser:webbrowser.open(browser_url(folder));open_browser=False
                        break
                    except (Error,OSError,ValueError,KeyError):time.sleep(.1)
                if web_started_ms is None:
                    group.terminate();group.close();group=None;child=None
                    failures=3
                    if control(folder)['enabled']:
                        next_retry=time.monotonic()+retry_delay()
                        publish('backoff')
                        record(folder,'web-worker-start-failed',recoveries=recoveries)
                    continue
                from .module_maintenance import Maintenance
                if maintenance is None or maintenance.stop.is_set():maintenance=Maintenance(folder).start()
                # A newly responsive worker can hang while optional components warm up.
                # Keep probing it independently of component readiness.
                components_ready=maintenance.ready.is_set();publish('healthy' if components_ready else 'starting')
                # Explicit startup ports apply to recovery too; never touch another listener.
            deadline=time.monotonic()+config['interval_seconds']
            while time.monotonic()<deadline and child.poll() is None:
                heartbeat()
                config=control(folder)
                if not config['web_desired'] or (updater.pending(folder) and not update_deferred):break
                # Unblock Core startup as soon as the first component pass is
                # complete, independently of the periodic watchdog check.
                if not components_ready and maintenance.ready.is_set():
                    components_ready = True
                    publish('healthy' if config['enabled'] else 'disabled')
                time.sleep(.25)
            config=control(folder)
            if not config['web_desired']:break
            if updater.pending(folder) and not update_deferred:continue
            if child.poll() is not None:
                group.terminate();group.close();group=None;child=None
                failures=3
            elif config['enabled']:
                try:
                    health=probe(folder, expected_pid=child.pid);runtime=health['runtime']
                    recovery=health.get('core_recovery',{})
                    if not isinstance(runtime, dict) or not isinstance(recovery, dict):
                        raise OSError('Invalid Web runtime health response')
                    bad=connection_failed(config,runtime) and (runtime.get('running') or recovery.get('running') is not True)
                    failures=failures+1 if bad else 0
                except (Error,OSError,ValueError,KeyError):failures+=1
            if failures>=3 and config['enabled']:
                publish('recovering')
                if group:
                    # Try normal generation-bound cleanup first. The fallback only uses our Job/handle.
                    from lbc.local_runtime import request_stop
                    with contextlib.suppress(Error,OSError):request_stop(folder,3)
                    config=control(folder)
                    if not config['web_desired']:break
                    if not config['enabled']:
                        failures=0;publish('disabled');continue
                    group.terminate();group.close();group=None;child=None
                next_retry=time.monotonic()+retry_delay();publish('backoff')
                record(folder,'web-worker-recovery',recoveries=recoveries)
            else:
                components_ready = maintenance is not None and maintenance.ready.is_set()
                if not config['enabled']:
                    publish('disabled')
                elif failures:
                    publish('unhealthy')
                else:
                    publish('healthy' if components_ready else 'starting')
        return {'stopped':True}
    finally:
        def drain_worker():
            if child and child.poll() is None:
                # Normal quit already asked the worker to drain.
                try:
                    child.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    if group:
                        group.terminate()

        def publish_stopped():
            with contextlib.suppress(OSError, Error):
                publish('stopped')

        # A timeout in one shutdown stage must not skip the remaining stages.
        with contextlib.ExitStack() as cleanup:
            cleanup.callback(lock.close)
            if not handed_over:
                cleanup.callback(publish_stopped)
            if group:
                cleanup.callback(group.close)
            cleanup.callback(drain_worker)
            if maintenance:
                cleanup.callback(maintenance.close)
            if importer is not None:
                cleanup.callback(importer.close)
