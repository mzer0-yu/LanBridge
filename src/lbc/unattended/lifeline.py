"""User-session recovery of the main guardian; no OS service/task or PID killing."""
import contextlib,os,secrets,subprocess,sys,time,webbrowser
from collections import deque
from pathlib import Path
from lbc.local_runtime import InstanceLock,_read_json,_atomic
from lbc.security import Error,private_dir
from .supervisor import control,alive
from lbc.lifecycle import record

GUARDIAN_TIMEOUT = 45
UPDATE_HANDOVER_TIMEOUT = 240


def guardian_stalled(folder, pid, owner, started, now):
    try:
        report = _read_json(folder / 'guardian-heartbeat.json')
    except (OSError, Error, ValueError, RecursionError):
        report = {}
    progress = report.get('progress')
    if (report.get('pid') == pid and report.get('owner') == owner
            and type(progress) in (int, float) and started <= progress <= now):
        timeout = UPDATE_HANDOVER_TIMEOUT if report.get('phase') == 'updating' else GUARDIAN_TIMEOUT
        return now - progress >= timeout
    return now - started >= GUARDIAN_TIMEOUT


def handover(folder):
    generation=os.environ.get('LBC_LIFELINE_GENERATION','')
    if len(generation)!=32:return
    _atomic(Path(folder)/'lifeline-handover.json',{'generation':generation})
    end=time.monotonic()+5
    while time.monotonic()<end:
        try:
            with InstanceLock(Path(folder)/'lifeline.lock',wait=0):return
        except Error:time.sleep(.05)
    raise Error(503,'启动保护尚未完成更新交接')

def supervise(folder,open_browser=True,port=None,resume_intent=False):
    from lbc.local_web import web_status,browser_url
    if port is not None and (type(port) is not int or not 1024<=port<=65535):raise Error(400,'端口须为1024–65535整数')
    folder=private_dir(folder);lock=InstanceLock(folder/'lifeline.lock',wait=.1)
    try:lock.acquire()
    except Error as error:
        if error.status!=409:raise
        for _ in range(150):
            try:value=web_status(folder)
            except (Error,OSError,ValueError):value={}
            if value.get('web_running'):
                if port is not None and value['port']!=port:raise Error(409,'后台已运行，请先关闭实例再修改端口')
                if open_browser:webbrowser.open(browser_url(folder))
                return {'opened':True,'already_running':True}
            time.sleep(.1)
        raise Error(503,'启动保护正在恢复后台，请稍后核对')
    try:existing=web_status(folder)
    except (Error,OSError,ValueError):existing={}
    if existing.get('web_running'):
        lock.close()
        if port is not None and existing['port']!=port:raise Error(409,'后台已运行，请先关闭实例再修改端口')
        if open_browser:webbrowser.open(browser_url(folder))
        return {'opened':True,'already_running':True,'monitor_requires_restart':True}
    child=None;released=False;generation=secrets.token_hex(16);attempts=deque();recoveries=0;next_retry=0;down=None
    child_started = 0.0
    started_once = False
    def publish(phase):
        updated_at = time.time()
        remaining = next_retry - time.monotonic()
        if len(attempts) >= 5:
            remaining = max(remaining, attempts[0] + 600 - time.monotonic())
        _atomic(folder/'lifeline-status.json',{'generation':generation,'pid':os.getpid(),'guardian_pid':child.pid if child else None,
                'phase':phase,'updated_at':updated_at,'recoveries':recoveries,
                'next_retry_at':updated_at+remaining if remaining>0 else None})
    try:
        if not resume_intent:
            control(folder, {'web_desired': True, 'connection_desired': True})
        record(folder,'lifeline-start',generation=generation);publish('starting');last_publish=0
        while True:
            cfg=control(folder)
            request=folder/'lifeline-handover.json'
            if request.exists():
                try:
                    requested_generation = _read_json(request).get('generation')
                except (Error, OSError, ValueError, RecursionError):
                    requested_generation = None
                if requested_generation == generation:
                    released=True;record(folder,'lifeline-update-handover');return {'handed_over':True}
            if not cfg['web_desired']:break
            now = time.monotonic()
            if (child is not None and child.poll() is None and cfg['enabled']
                    and now - last_publish >= 2 and guardian_stalled(folder, child.pid, generation, child_started, now)):
                # The Popen handle came from this lifeline. Never signal a PID from disk.
                record(folder, 'guardian-unresponsive')
                child.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):child.wait(timeout=.5)
            if child is not None and child.poll() is not None:
                code=child.wait();record(folder,'guardian-exit',exit_code=code);child=None;down=time.monotonic()
                next_retry=time.monotonic()+(0 if len(attempts)==1 else min(30,2**max(0,len(attempts)-1)))
            now=time.monotonic()
            while attempts and now-attempts[0]>=600:attempts.popleft()
            if child is None and not alive(folder):
                if started_once and not cfg['enabled']:phase='disabled'
                elif len(attempts)>=5 or now<next_retry:phase='backoff'
                else:
                    # Use this immutable app. A signed update explicitly releases this
                    # lifeline before starting the new app; no pointer following race.
                    app=Path(__file__).resolve().parents[2]
                    env={k:v for k,v in os.environ.items() if not k.startswith('PYTHON') and k!='VIRTUAL_ENV'}
                    env['LBC_LIFELINE_GENERATION']=generation
                    # The embedded Windows interpreter ignores cwd when loading modules.
                    code = (
                        f"import sys;sys.path.insert(0,{str(app)!r});"
                        "from pathlib import Path;from lbc.unattended.supervisor import supervise;"
                        f"supervise(Path({str(folder)!r}),open_browser=False,port={port!r},resume_intent=True)"
                    )
                    args=[sys.executable,'-X','utf8','-B','-c',code]
                    if os.name == 'nt' and (app / 'source_layout.py').is_file():
                        args=[sys._base_executable,'-X','utf8','-B','-c','import sys;sys.path[:]=%r;exec(%r)'%(sys.path,code)]
                    child=subprocess.Popen(args,cwd=app,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
                    child_started = now
                    started_once = True
                    if attempts:recoveries+=1
                    attempts.append(now);phase='starting';record(folder,'guardian-start',worker_pid=child.pid,recoveries=recoveries)
            else:phase='healthy'
            if open_browser:
                try:
                    if web_status(folder).get('web_running'):webbrowser.open(browser_url(folder));open_browser=False
                except (Error,OSError,ValueError):pass
            if now-last_publish>=2:
                publish(phase);last_publish=now
                if down is not None and alive(folder):record(folder,'guardian-restored',duration_ms=round((now-down)*1000,2));down=None
            time.sleep(.1)
        return {'stopped':True}
    finally:
        try:
            if not released:
                try:
                    if child is not None:
                        try:
                            child.wait(timeout=40)
                        except subprocess.TimeoutExpired:
                            # Only our fresh child handle; never act on a stored PID.
                            child.terminate()
                            try:
                                child.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                child.kill()
                                child.wait(timeout=5)
                finally:
                    with contextlib.suppress(OSError, ValueError, Error):
                        publish('stopped')
                    record(folder, 'lifeline-stop')
        finally:
            lock.close()
