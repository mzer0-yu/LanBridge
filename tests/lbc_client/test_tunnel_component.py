from pathlib import Path
from types import SimpleNamespace
import pytest
from lbc import tunnel_component as component
from lbc.tunnel_state import _atomic,desired

def test_tunnel_not_coupled_to_ssh_opt_out(tmp_path):
    _atomic(tmp_path/'watch-control.json',{'web_desired':True,'connection_desired':True})
    _atomic(tmp_path/'bridge.json',{'embedded_ssh':False})
    assert desired(tmp_path)
    _atomic(tmp_path/'watch-control.json',{'web_desired':True,'connection_desired':False})
    assert not desired(tmp_path)

@pytest.mark.parametrize('same,active',[(True,0),(True,1),(False,1)])
def test_unchanged_or_busy_transport_not_restarted(tmp_path,monkeypatch,same,active):
    from lbc import updater
    (tmp_path/'device.secret').write_bytes(b'fixture')
    monkeypatch.setattr(component,'desired',lambda _:True)
    monkeypatch.setattr(updater,'installation',lambda:(tmp_path,tmp_path))
    monkeypatch.setattr(component,'plan',lambda _:('b'*64,{}))
    monkeypatch.setattr(component,'snapshot',lambda _:{'running':True,'component':('b' if same else 'a')*64,'state':'online','active_sessions':active})
    monkeypatch.setattr(component,'supervised',lambda _:same)
    monkeypatch.setattr(component,'prepare',lambda *a:pytest.fail('active/unchanged transport was rebuilt'))
    monkeypatch.setattr(component,'stop',lambda *a:pytest.fail('active/unchanged transport was stopped'))
    result=component.ensure(tmp_path)
    assert result.get('update_pending',False)==(not same)

def test_main_status_keeps_transport_when_core_down(tmp_path,monkeypatch):
    from lbc import local_runtime
    _atomic(tmp_path/'tunnel-component-enabled.json',{})
    monkeypatch.setattr(component,'snapshot',lambda _:{'paths':[{'session_id':'a'*32}],'route':{},'running':True})
    value=local_runtime.status(tmp_path)
    assert not value['running'] and value['direct_tunnels']==[{'session_id':'a'*32}]


def test_capsule_digest_excludes_core_ui_and_release_version(tmp_path,monkeypatch):
    import hashlib,shutil
    from lbc import hot_web
    from scripts.build_lbc import FILES
    from source_layout import source_file
    source = Path(__file__).resolve().parents[2] / 'src'
    app = tmp_path / 'app'
    (app / 'lbc').mkdir(parents=True)
    for name in FILES:
        if name.startswith('lbc/') and name.count('/') == 1 and name.endswith('.py'):
            shutil.copy2(source_file(source, name), app / name)
    shutil.copytree(source / 'shared', app / 'shared', ignore=shutil.ignore_patterns('__pycache__'))
    (app / 'lbc/webhmi/assets').mkdir(parents=True, exist_ok=True)
    for name in ('lb_access.py', 'lb_rpc_frames.py'):
        shutil.copy2(source / name, app / name)
    def inventory(path):
        rows={}
        for p in [*(app/'lbc').glob('*.py'), *(app/'shared').rglob('*.py'), app/'lb_access.py', app/'lb_rpc_frames.py']:
            raw=p.read_bytes();rows[p.relative_to(app).as_posix()]={'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw)}
        rows['.lbc-runtime/python.exe']={'sha256':'a'*64,'bytes':10}
        return {},rows
    monkeypatch.setattr(hot_web,'inventory',inventory)
    before=component.plan(app)[0]
    (app/'lbc/client_version.py').write_text('CLIENT_VERSION="99.0.0"')
    (app/'lbc/local_web.py').write_text('# different core web')
    (app/'lbc/webhmi/assets/app.js').write_text('// different UI')
    assert component.plan(app)[0]==before
    frames = app / 'lb_rpc_frames.py'
    saved = frames.read_bytes()
    frames.write_bytes(saved + b'\n# changed shared frame format\n')
    assert component.plan(app)[0] != before
    frames.write_bytes(saved)
    p=app/'lbc/tunnel_mux.py';p.write_text(p.read_text()+'\n# changed protocol implementation\n')
    assert component.plan(app)[0]!=before
    assert 'lbc/update_transport.py' in component.plan(app)[1]


@pytest.mark.parametrize('credential_change',[False,True])
def test_idle_update_fence_drains_and_identity_change_still_stops(tmp_path,credential_change):
    import asyncio,os
    from lbc.tunnel_daemon import Agent
    async def scenario():
        identity=tmp_path/'device.secret';identity.write_bytes(b'fixture')
        _atomic(tmp_path/'watch-control.json',{'web_desired':True,'connection_desired':True})
        agent=Agent(tmp_path,'a'*64);agent.route=SimpleNamespace(tasks=set(),socks=None,tunnel_broker=SimpleNamespace(active_flows=1))
        _atomic(tmp_path/'tunnel-stop.json',{'generation':agent.generation,'idle_only':True})
        task=asyncio.create_task(agent.monitor())
        try:
            await asyncio.sleep(.15)
            assert agent.route.draining and not agent.stop.is_set()
            if credential_change:
                stamp=identity.stat().st_mtime_ns;os.utime(identity,ns=(stamp+1000000000,stamp+1000000000))
            else:agent.route.tunnel_broker.active_flows=0
            await asyncio.wait_for(task,2);assert agent.stop.is_set()
        finally:
            task.cancel();await asyncio.gather(task,return_exceptions=True)
    asyncio.run(scenario())


def test_capsule_planning_uses_utf8_on_legacy_windows_locale(monkeypatch):
    from lbc.tunnel_capsule import sources,shims
    source=Path(__file__).resolve().parents[2]/'src'
    original=Path.read_text
    def legacy_read(path,*args,**kwargs):
        if not args and 'encoding' not in kwargs:kwargs['encoding']='gbk'
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,'read_text',legacy_read)
    modules = sources(source)
    assert {'tunnel_daemon.py', 'update_transport.py'} <= set(modules)
    reverse_shim = shims(source)['lbc/reverse.py']
    assert 'AuthenticatedConnect' in reverse_shim
    assert 'from importlib.util import find_spec' in reverse_shim
    assert 'rpc_transport.py' not in modules


def test_program_cleanup_refuses_the_installation_root(tmp_path, monkeypatch):
    from lbc.unattended import module_maintenance

    def unexpected_delete(path):
        pytest.fail(f"cleanup tried to delete the installation root: {path}")

    monkeypatch.setattr(module_maintenance.shutil, "rmtree", unexpected_delete)
    with pytest.raises(ValueError, match="Unexpected LBC program path"):
        module_maintenance.discard_program_copy(tmp_path, tmp_path)


def test_capsule_cleanup_keeps_current_rollback_and_unknown_folders(tmp_path):
    from lbc.module_maintenance import prune_capsules

    schema = 'lbc-tunnel-capsule/v1'
    old, previous, active, unknown = (tmp_path / (name * 64) for name in 'abcd')
    for path in (old, previous, active, unknown):
        path.mkdir()
    for path in (old, previous, active):
        _atomic(path / 'component.json', {'schema': schema, 'digest': path.name})
    import os
    os.utime(old / "component.json", (1, 1))
    prune_capsules(active, schema, (1, 0))
    assert not old.exists()
    assert previous.is_dir() and active.is_dir() and unknown.is_dir()



@pytest.mark.parametrize('name', ['ssh', 'tunnel'])
@pytest.mark.parametrize('failure', ['launch', 'readiness'])
@pytest.mark.parametrize('previously_managed', [False, True])
def test_failed_component_start_preserves_previous_core_ownership(tmp_path, monkeypatch, name, failure, previously_managed):
    from lbc import ssh_component, updater
    module = ssh_component if name == 'ssh' else component
    (tmp_path / 'device.secret').write_bytes(b'fixture')
    marker = tmp_path / f'{name}-component-enabled.json'
    if previously_managed:
        _atomic(marker, {'schema': f'lbc-{name}-managed/v1'})
    digest = 'a' * 64
    monkeypatch.setattr(updater, 'installation', lambda: (tmp_path, tmp_path))
    monkeypatch.setattr(module, 'desired', lambda _: True)
    monkeypatch.setattr(module, 'compatible', lambda _: True)
    monkeypatch.setattr(module, 'plan', lambda _: (digest, {}))
    monkeypatch.setattr(module, 'prepare', lambda *_: (digest, tmp_path))
    monkeypatch.setattr(module, 'supervised', lambda _: False)
    monkeypatch.setattr(module, 'alive', lambda _: False)
    def launch(*_):
        if failure == 'launch':
            raise OSError('spawn failed')
        return SimpleNamespace(poll=lambda: 1)
    def wait_ready(*_):
        raise module.Error(503, 'readiness failed')
    monkeypatch.setattr(module, 'launch', launch)
    monkeypatch.setattr(module, 'wait_ready', wait_ready)

    with pytest.raises((OSError, module.Error), match='failed'):
        module.ensure(tmp_path)

    assert module.managed(tmp_path) is previously_managed


@pytest.mark.parametrize('mode', ['healthy', 'stopped', 'stale', 'no_route', 'bad_timestamp'])
def test_tunnel_snapshot_only_advertises_ports_from_a_fresh_running_worker(tmp_path, mode):
    import time
    from contextlib import nullcontext

    from lbc import local_runtime
    from lbc.tunnel_state import InstanceLock

    now = time.time()
    route = {'socks_port': 51080, 'http_port': 51880, 'route_supported': True,
             'route_enabled': True, 'exit_enabled': True}
    path = {'session_id': 'b' * 32}
    record = {'schema': 'lbc-tunnel/v1', 'state': 'online', 'active_sessions': 2,
              'component': 'a' * 64, 'generation': 'b' * 32, 'updated_at': now,
              'paths': [path], 'route': route}
    if mode == 'stale':
        record['updated_at'] -= 12
    elif mode == 'no_route':
        del record['route']
    elif mode == 'bad_timestamp':
        record['updated_at'] = 'unavailable'
    _atomic(tmp_path / 'tunnel-status.json', record)
    _atomic(tmp_path / 'tunnel-component-enabled.json', {})
    lock = InstanceLock(tmp_path / 'tunnel.lock') if mode != 'stopped' else nullcontext()

    with lock:
        value = local_runtime.status(tmp_path)
        tunnel = value['tunnel_component']
        assert not value['running']  # Independent Tunnel must not imply Core liveness.
        if mode == 'healthy':
            assert tunnel['running'] and tunnel['state'] == 'online'
            assert value['http_port'] == 51880 and value['socks_port'] == 51080
            assert value['direct_tunnels'] == [path]
        else:
            assert value['http_port'] is None and value['socks_port'] is None
            assert value['route_enabled'] is False
            if mode != 'no_route':
                assert value['direct_tunnels'] == []
        if mode == 'stopped':
            assert not tunnel['running'] and tunnel['state'] == 'stopped'
            assert tunnel['active_sessions'] == 0
        if mode in ('stale', 'bad_timestamp'):
            assert tunnel['running'] and tunnel['state'] == 'unresponsive'
