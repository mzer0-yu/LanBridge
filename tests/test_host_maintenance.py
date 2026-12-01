from concurrent.futures import ThreadPoolExecutor
import os
import time

import asyncssh
import pytest
from fastapi.testclient import TestClient

import lb_access as protocol
from lbc import host_maintenance, updater
from lbc.authorizations import Store
from lbc.execution_policy import configure
from lbc.security import Error
from lbs.gateway import create_gateway
from test_lbc_default_lbs_grant import registered
from test_security import admin_client, service


def provision(tmp_path, monkeypatch, device):
    folder = tmp_path / "data" / "state"
    folder.mkdir(parents=True)
    (folder.parent / "service-install.json").write_text("{}")
    shared = folder.parent / "shared"
    shared.mkdir()
    configure(folder, {"allow_admin": True, "expected_revision": 1})
    monkeypatch.setattr(Store, "device", lambda self: device)
    store = Store(folder)
    request = {"operation": "issue", "delegate": True, "audience": None, "scopes": [],
               "ports": [8080], "hours": 1, "directory": str(shared),
               "maintenance_actions": ["restart-lbc"]}
    return folder, store, store.issue(request)["code"]


def signed(key, code, action, id="b" * 32, expires=None):
    expires = int(time.time()) + 25 if expires is None else expires
    return {"code": code, "action": action, "id": id, "expires": expires,
            "signature": protocol.encode(key.sign(
                protocol.maintenance_payload(code, action, id, expires), b"ssh-ed25519"))}


def test_node_authorizes_only_bound_lbs_and_granted_operations(tmp_path, monkeypatch):
    lbs = asyncssh.generate_private_key("ssh-ed25519")
    node = asyncssh.generate_private_key("ssh-ed25519")
    device = {"device_id": "a" * 32, "ssh_host_private_key": node.export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(lbs)}
    folder, store, code = provision(tmp_path, monkeypatch, device)
    claims, _ = protocol.parse(code)
    assert protocol.MAINTENANCE not in protocol.DEFAULT_LBS_SCOPES
    assert store.issued_record(claims)["maintenance_actions"] == ["restart-lbc"]
    assert store.operate({"operation": "list"})["issued"][0]["maintenance_actions"] == ["restart-lbc"]
    calls = []
    def queue(state, action):
        calls.append((state, action))
        return {"state": "queued"}
    monkeypatch.setattr(host_maintenance, "run_action", queue)

    def reject(request, status):
        with pytest.raises(Error) as caught:
            host_maintenance.operate(folder, request)
        assert caught.value.status == status

    reject(signed(lbs, code, "reboot-host"), 403)
    reject(signed(lbs, code, "restart-lbc", expires=int(time.time()) - 1), 403)
    reject(signed(asyncssh.generate_private_key("ssh-ed25519"), code, "restart-lbc"), 403)
    reject(signed(lbs, code, "restart-lbc") | {"argument": "extra"}, 400)
    request = signed(lbs, code, "restart-lbc")
    assert host_maintenance.operate(folder, request) == {"state": "queued"}
    reject(request, 409)
    configure(folder, {"allow_admin": False, "expected_revision": 2})
    reject(signed(lbs, code, "restart-lbc", "c" * 32), 403)
    configure(folder, {"allow_admin": True, "expected_revision": 3})
    store.operate({"operation": "revoke", "id": claims["id"]})
    reject(signed(lbs, code, "restart-lbc", "c" * 32), 403)
    assert calls == [(folder, "restart-lbc")]


def test_restart_only_grant_keeps_admin_execution_closed(tmp_path, monkeypatch):
    from lbc.authorizations import effective_lbs_permissions
    from lbc.execution_policy import load

    lbs = asyncssh.generate_private_key("ssh-ed25519")
    node = asyncssh.generate_private_key("ssh-ed25519")
    device = {"device_id": "a" * 32, "ssh_host_private_key": node.export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(lbs)}
    folder = tmp_path / "data" / "state"
    folder.mkdir(parents=True)
    (folder.parent / "service-install.json").write_text("{}")
    marker = tmp_path / "bin" / "restart-lbc-task.marker"
    marker.parent.mkdir()
    monkeypatch.setattr(Store, "device", lambda self: device)
    monkeypatch.setattr(updater, "installation", lambda: (tmp_path, tmp_path))
    monkeypatch.setattr(updater, "switching", lambda folder: False)
    monkeypatch.setattr("lbc.local_runtime.status", lambda folder: {"active_sessions": 0})
    monkeypatch.setattr("lbc.ssh_component.snapshot", lambda folder: {"active_sessions": 0})
    tasks = []
    monkeypatch.setattr(host_maintenance, "run_task", tasks.append)
    store = Store(folder)
    issue = {"operation": "issue-restart"}
    with pytest.raises(Error) as missing:
        store.operate(issue)
    assert missing.value.status == 503
    marker.touch()
    with pytest.raises(Error) as foreign:
        store.operate(issue, owner=False)
    assert foreign.value.status == 403
    with pytest.raises(Error):
        store.operate(issue | {"maintenance_actions": ["reboot-host"]})

    grant = store.operate(issue)
    claims, parent = protocol.parse(grant["code"])
    assert parent is None and claims["scopes"] == [protocol.MAINTENANCE] and claims["ports"] == []
    assert claims["target"] == device["device_id"] and claims["audience_key"] == protocol.key_text(lbs)
    assert 0 < claims["expires"] - int(time.time()) <= 3600
    assert grant["maintenance_actions"] == ["restart-lbc"]
    assert not load(folder)["allow_admin"]
    assert effective_lbs_permissions(folder) == {
        "admin_ssh": "not_granted", "admin_delegate": "not_granted", "restart-lbc": "allowed",
        "reboot-host": "not_granted", "apply-approved-update": "not_granted",
    }

    for action in ("reboot-host", "apply-approved-update"):
        with pytest.raises(Error) as denied:
            host_maintenance.operate(folder, signed(lbs, grant["code"], action))
        assert denied.value.status == 403
    for scope in ("ssh", "file.read"):
        with pytest.raises(protocol.GrantError):
            protocol.issue(lbs, claims["target"], claims["target_key"], "c" * 32,
                           protocol.key_text(node), [scope], [], claims["expires"], parent_code=grant["code"])
    request = signed(lbs, grant["code"], "restart-lbc")
    assert host_maintenance.operate(folder, request) == {"state": "queued"}
    with pytest.raises(Error) as replay:
        host_maintenance.operate(folder, request)
    assert replay.value.status == 409
    store.operate({"operation": "revoke", "id": claims["id"]})
    with pytest.raises(Error) as revoked:
        host_maintenance.operate(folder, signed(lbs, grant["code"], "restart-lbc", "c" * 32))
    assert revoked.value.status == 403
    assert tasks == ["restart-lbc"]
    import json

    log = [json.loads(line) for line in (folder / "lifecycle.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [row for row in log if row["event"].startswith("host-maintenance-")]
    assert [row["event"] for row in events] == ["host-maintenance-request", "host-maintenance-queued"]
    assert all(row["request_id"] == request["id"] for row in events)
    assert all("code" not in row and "signature" not in row for row in log)


def test_invalid_release_key_does_not_hide_other_permissions(tmp_path, monkeypatch):
    from lbc.authorizations import effective_lbs_permissions

    lbs = asyncssh.generate_private_key("ssh-ed25519")
    device = {"device_id": "a" * 32,
              "ssh_host_private_key": asyncssh.generate_private_key("ssh-ed25519").export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(lbs)}
    folder, store, _ = provision(tmp_path, monkeypatch, device)
    store.issue({"operation": "issue", "delegate": True, "audience": None, "scopes": [],
                 "ports": [8080], "hours": 1, "directory": str(folder.parent / "shared"),
                 "maintenance_actions": ["apply-approved-update"]})
    binary = tmp_path / "bin"
    binary.mkdir()
    (binary / "maintenance-tasks.marker").touch()
    monkeypatch.setattr(updater, "installation", lambda: (tmp_path, tmp_path))
    trust = binary / "release-trust.pub"

    for key, expected in ((None, "release_key_missing"), ("bad key", "unknown"),
                          (protocol.key_text(asyncssh.generate_private_key("ssh-ed25519")), "allowed")):
        if key is not None:
            trust.write_text(key, encoding="ascii")
        permissions = effective_lbs_permissions(folder)
        assert permissions["apply-approved-update"] == expected
        assert permissions["restart-lbc"] == "allowed"
        assert permissions["reboot-host"] == "not_granted"


def test_actions_use_installation_controls_and_existing_updater(tmp_path, monkeypatch):
    import lbc.local_runtime
    import lbc.ssh_component

    (tmp_path / "bin").mkdir()
    monkeypatch.setattr(updater, "switching", lambda folder: False)
    monkeypatch.setattr(updater, "installation", lambda: (tmp_path, tmp_path))
    monkeypatch.setattr(updater, "release_trust", lambda root: None)
    monkeypatch.setattr(lbc.local_runtime, "status", lambda folder: {"active_sessions": 0})
    monkeypatch.setattr(lbc.ssh_component, "snapshot", lambda folder: {"active_sessions": 1})
    calls = []
    monkeypatch.setattr(host_maintenance, "run_task", calls.append)

    with pytest.raises(Error) as active:
        host_maintenance.run_action(tmp_path, "restart-lbc")
    assert active.value.status == 409
    with pytest.raises(Error) as unverified:
        host_maintenance.run_action(tmp_path, "apply-approved-update")
    assert unverified.value.status == 403
    monkeypatch.setattr(lbc.ssh_component, "snapshot", lambda folder: {"active_sessions": 0})
    with pytest.raises(Error) as absent:
        host_maintenance.run_action(tmp_path, "restart-lbc")
    assert absent.value.status == 503
    (tmp_path / "bin" / "maintenance-tasks.marker").touch()
    assert host_maintenance.run_action(tmp_path, "restart-lbc") == {"state": "queued"}
    assert calls == ["restart-lbc"]

    monkeypatch.setattr(updater, "release_trust", lambda root: "trusted release public key")
    monkeypatch.setattr(updater, "check", lambda folder: {
        "release": {"version": "1.2.3", "sha256": "a" * 64, "extra": "ignored"}})
    def enqueue(folder, request):
        assert request == {"version": "1.2.3", "sha256": "a" * 64}
        return {"job_id": "a" * 32}
    monkeypatch.setattr(updater, "start", enqueue)
    assert host_maintenance.run_action(tmp_path, "apply-approved-update") == {
        "state": "queued", "version": "1.2.3", "job_id": "a" * 32}


@pytest.mark.parametrize("grant_mode", ["manual", "default", "restart-only"])
def test_admin_api_signs_and_forwards_to_connected_target(service, tmp_path, monkeypatch, grant_mode):
    import asyncio
    from threading import Event
    from types import SimpleNamespace

    from lbs import device_ssh

    # The target clock is slightly behind the signing server. Sending a
    # full 30-second proof exceeded the receiver's allowed lifetime.
    monkeypatch.setattr(host_maintenance, "time", SimpleNamespace(time=lambda: time.time() - 3))
    owner = admin_client(service)
    device = registered(owner, service, "maintenance target")
    service.save_site({"name": "LB", "hostname": "lb.example.com", "target": "lanbridge", "human_check": False})
    folder, _, code = provision(tmp_path, monkeypatch, device)
    uid = device["device_id"]
    if grant_mode == "restart-only":
        configure(folder, {"allow_admin": False, "expected_revision": 2})
        marker = tmp_path / "bin" / "restart-lbc-task.marker"
        marker.parent.mkdir()
        marker.touch()
        monkeypatch.setattr(updater, "installation", lambda: (tmp_path, tmp_path))
        code = Store(folder).operate({"operation": "issue-restart"})["code"]
    command_started = Event()

    async def hold_ssh_command(*args, **kwargs):
        command_started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(device_ssh, "execute_command", hold_ssh_command)
    monkeypatch.setattr(service.device_manager.store, "live_ssh_grant", lambda target: target == uid)
    url = f"/api/devices/{uid}/restart"
    other = registered(owner, service, "other node")
    monkeypatch.setattr(host_maintenance, "run_action", lambda folder, action: {"state": "queued"})
    assert owner.post(url, json={"code": code, "action": "unsupported"}).status_code == 400
    assert owner.post(url, json={"use_default": 1}).status_code == 400
    assert owner.post(url, json={"use_default": True, "code": code}).status_code == 400
    other_url = f"/api/devices/{other['device_id']}/restart"
    assert owner.post(other_url, json={"code": code}).status_code == 403
    body = {"code": code}
    if grant_mode == "default":
        from lbs.device_store import default_grant_slot

        body = {"use_default": True}
        assert owner.post(url, json=body).status_code == 404
        service.store.set_secret(default_grant_slot(uid), code)
        assert owner.post(other_url, json=body).status_code == 404
        service.store.set_secret(default_grant_slot(other["device_id"]), code)
        assert owner.post(other_url, json=body).status_code == 403
    assert owner.post(url, json=body).status_code == 503

    with TestClient(create_gateway(service), base_url="https://lb.example.com") as gateway:
        headers = {"Authorization": "Bearer " + device["device_token"]}
        with gateway.websocket_connect("wss://lb.example.com/v1/device/control", headers=headers) as ws:
            assert protocol.MAINTENANCE_CAPABILITY in ws.receive_json()["capabilities"]
            ws.send_json({"type": "host-maintenance-ready"})
            deadline = time.monotonic() + 4
            controls = service.device_manager.hub.controls
            control = controls.get(device["device_id"])
            while (control is None or not control.maintenance_ready) and time.monotonic() < deadline:
                time.sleep(0.01)
                control = controls.get(device["device_id"])
            assert control is not None and control.maintenance_ready
            with ThreadPoolExecutor(max_workers=1) as pool:
                def post():
                    return owner.post(url, json=body)
                future = pool.submit(post)
                request = ws.receive_json()
                assert request.pop("type") == "host-maintenance"
                response = host_maintenance.operate(folder, request)
                ws.send_json({"type": "host-maintenance-result", "id": request["id"], "result": response})
                result = future.result(timeout=5)
                assert result.status_code == 200, result.text
                assert result.json()["state"] == "queued"
                assert result.json()["device_id"] == device["device_id"]
                assert code not in result.text
                assert result.json()["restart"]["state"] == "accepted"
                assert owner.get(url).json()["restart"]["state"] == "waiting"
                assert owner.post(url, json=body).status_code == 409
                other_headers = {"Authorization": "Bearer " + other["device_token"]}
                with gateway.websocket_connect("wss://lb.example.com/v1/device/control", headers=other_headers) as peer:
                    assert peer.receive_json()["type"] == "ready"
                    assert owner.get(url).json()["restart"]["state"] == "waiting"
                # Simulate a command that starts after Windows accepts the
                # maintenance task, then loses its transport during shutdown.
                command_url = f"/api/devices/{uid}/commands"
                job = owner.post(command_url, json={"command": "hostname", "timeout": 30})
                assert job.status_code == 200, job.text
                assert command_started.wait(3)
        job_url = "/api/devices/commands/" + job.json()["job_id"]
        deadline = time.monotonic() + 4
        while owner.get(job_url).json()["status"] == "running" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert owner.get(job_url).json()["status"] == "cancelled"
        assert owner.get(url).json()["restart"]["state"] == "waiting"
        with gateway.websocket_connect("wss://lb.example.com/v1/device/ssh-control", headers=headers) as ssh:
            assert ssh.receive_json()["protocol"] == "lbc-ssh-control/v1"
            assert owner.get(url).json()["restart"]["state"] == "waiting"
        with gateway.websocket_connect("wss://lb.example.com/v1/device/control", headers=headers) as ws:
            assert ws.receive_json()["type"] == "ready"
            ws.send_json({"type": "host-maintenance-ready"})
            deadline = time.monotonic() + 4
            while not (controls.get(uid) and controls[uid].maintenance_ready) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert controls.get(uid) is not control and controls[uid].maintenance_ready
            assert owner.get(url).json()["restart"] == {
                "request_id": request["id"], "state": "restored", "acknowledged": True,
            }
            with ThreadPoolExecutor(max_workers=1) as pool:
                claims, _ = protocol.parse(code)
                Store(folder).operate({"operation": "revoke-permission", "id": claims["id"],
                                       "capability": "restart-lbc"})
                denied_result = pool.submit(post)
                denied_request = ws.receive_json()
                assert denied_request.pop("type") == "host-maintenance"
                with pytest.raises(Error) as denied:
                    host_maintenance.operate(folder, denied_request)
                ws.send_json({"type": "host-maintenance-result", "id": denied_request["id"],
                              "status": denied.value.status})
                assert denied_result.result(timeout=5).status_code == 403
                assert device["device_id"] in service.device_manager.hub.controls
                assert controls[uid].maintenance_ready


def test_restart_timeout_does_not_report_recovery_after_the_deadline(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from lbs import host_maintenance as maintenance

    async def scenario(acknowledged, reconnect):
        control = SimpleNamespace(maintenance_ready=True, maintenance_pending=None)
        hub = SimpleNamespace(controls={"node": control}, restarts={})

        async def dispatch(*args):
            return {"result": {"state": "queued"}} if acknowledged else {"status": 503}

        monkeypatch.setattr(maintenance, "dispatch", dispatch)
        response = await maintenance.dispatch_restart(hub, "node", {"id": "request"})
        assert response["restart"]["acknowledged"] is acknowledged
        if reconnect:
            maintenance.observe_core_reconnect(hub, "node")
        await asyncio.sleep(0.03)
        maintenance.observe_core_reconnect(hub, "node")
        assert maintenance.restart_snapshot(hub)["node"]["state"] == "unconfirmed"

    monkeypatch.setattr(maintenance, "RESTART_SECONDS", 0.015)
    asyncio.run(scenario(acknowledged=True, reconnect=False))
    asyncio.run(scenario(acknowledged=False, reconnect=True))


def test_revoke_one_scope_or_interrupt_explicit_grant(tmp_path, monkeypatch):
    lbs = asyncssh.generate_private_key("ssh-ed25519")
    node = asyncssh.generate_private_key("ssh-ed25519")
    config = {"device_id": "a" * 32, "ssh_host_private_key": node.export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(lbs)}
    folder, store, _ = provision(tmp_path, monkeypatch, config)
    grant = store.issue({"operation": "issue", "delegate": True, "audience": None, "scopes": [],
                         "ports": [8080], "hours": 1, "directory": str(folder.parent / "shared"),
                         "lbs_admin": True, "maintenance_actions": ["restart-lbc"]})
    claims, _ = protocol.parse(grant["code"])
    summary = store.operate({"operation": "revoke-permission", "id": grant["id"],
                             "capability": "restart-lbc"})
    assert summary["maintenance_actions"] == []
    # Releases without scope revocation reject the mutated record on their exact claims comparison.
    assert store.issued_record(claims)["claims"] != claims
    assert store.check_admin_ssh(grant["code"], config["lbs_ssh_public_key"]) == grant["id"]

    summary = store.operate({"operation": "revoke-permission", "id": grant["id"],
                             "capability": "file.write"})
    assert "file.write" not in summary["scopes"]
    assert "file.read" in summary["scopes"]
    store.operate({"operation": "revoke", "id": grant["id"], "terminate_sessions": True})
    assert store.path("interrupted", grant["id"]).is_file()
    with pytest.raises(Error) as denied:
        store.issued_record(claims)
    assert denied.value.status == 403
    assert store.device()["device_id"] == config["device_id"]


def test_forced_revocation_stops_only_matching_ssh_command(tmp_path, monkeypatch):
    import asyncio
    import os
    from lbc import execution_guard
    from lbc.ssh_service import EmbeddedSSH

    if os.name != "nt":
        pytest.skip("Windows administrator-token test")
    monkeypatch.setattr(execution_guard, "windows_elevated", lambda: True)
    monkeypatch.setattr(execution_guard, "windows_administrator", lambda: True)
    server = asyncssh.generate_private_key("ssh-ed25519")
    lbs = asyncssh.generate_private_key("ssh-ed25519")
    secret = server.export_private_key().decode()
    lbs_public = protocol.key_text(lbs)
    config = {"device_id": "b" * 32, "ssh_host_private_key": secret, "lbs_ssh_public_key": lbs_public}
    folder, store, _ = provision(tmp_path, monkeypatch, config)
    issuance = {"operation": "issue", "audience": None, "scopes": [], "ports": [8080],
                "hours": 1, "directory": str(folder.parent / "shared"), "delegate": True, "lbs_admin": True}
    first = store.issue(issuance)
    second = store.issue(issuance)

    async def scenario():
        ssh = EmbeddedSSH(secret, lbs_public, folder)
        port = await ssh.start()
        host_keys = f"[127.0.0.1]:{port} {protocol.key_text(server)}\n".encode()
        try:
            async with asyncssh.connect("127.0.0.1", port=port, username=protocol.SSH_ADMIN_USER,
                                        client_keys=[lbs], known_hosts=host_keys, config=None) as peer:
                proc = await peer.create_process("Write-Output 'started'; Start-Sleep -Seconds 30",
                                                 env={protocol.SSH_ADMIN_GRANT: first["code"]})
                assert (await proc.stdout.readline()).strip() == "started"
                store.operate({"operation": "revoke", "id": first["id"], "terminate_sessions": True})
                result = await proc.wait()
                assert result.exit_status == 126
                assert "grant revoked" in result.stderr
                refused = await peer.run("Write-Output 'denied'", env={protocol.SSH_ADMIN_GRANT: first["code"]})
                assert refused.exit_status == 126
                allowed = await peer.run("Write-Output 'allowed'", env={protocol.SSH_ADMIN_GRANT: second["code"]})
                assert allowed.exit_status == 0 and "allowed" in allowed.stdout
        finally:
            await ssh.close()

    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_lbs_admin_ssh_host_push_uses_signed_device_control_not_remote_command(monkeypatch):
    import asyncio
    import base64
    import hashlib
    import json
    from pathlib import Path
    from types import SimpleNamespace

    import asyncssh
    import lb_access
    from lb_admin_ssh import verify_host_update
    from lbc import admin_ssh_client, reverse
    from lbs import access_routes, host_maintenance

    key = asyncssh.generate_private_key("ssh-ed25519")
    target, grant = "a" * 32, "b" * 32
    pinned = lb_access.key_text(key)
    old = hashlib.sha256(b"old host").hexdigest()
    candidate = b"MZ" + b"x" * 7168
    bound = dict(device_id=target, grant_id=grant, lbs_key=pinned)
    monkeypatch.setattr(access_routes, "admin_ssh_binding", lambda manager, device: bound)
    events = []

    def stage(envelope, raw):
        verified = verify_host_update(envelope, **bound, previous_sha256=old, candidate=raw)
        assert raw == candidate
        return {"state": "queued", "request_id": verified["request_id"]}

    monkeypatch.setattr(admin_ssh_client, "stage_host_update", stage)
    client = SimpleNamespace(credential_file=Path("state/device.secret"))

    async def scenario():
        class Control:
            maintenance_ready = True
            admin_ssh_host_update_ready = False
            maintenance_pending = None

            async def send(self, packet):
                assert "command" not in packet
                response = reverse.ReverseClient.delegated_reply(client, packet)
                assert host_maintenance.reply(self, response)

        async def dispatch(operation, *args):
            return await operation(*args)

        ctl = Control()
        hub = SimpleNamespace(controls={target: ctl}, dispatch=dispatch)
        manager = SimpleNamespace(hub=hub, store=SimpleNamespace(ssh_identity=lambda: key),
            service=SimpleNamespace(store=SimpleNamespace(audit=lambda action, record: events.append((action, record)))))
        body = {"previous_sha256": old, "candidate": base64.b64encode(candidate).decode("ascii")}
        from lbs.device_store import DeviceError
        with pytest.raises(DeviceError, match="暂不支持"):
            await host_maintenance.push_admin_ssh_host(manager, target, body)
        assert not events
        assert host_maintenance.reply(ctl, json.dumps({"type": "admin-ssh-host-update-ready"}))
        result = await host_maintenance.push_admin_ssh_host(manager, target, body)
        assert result["state"] == "queued" and result["sha256"] == hashlib.sha256(candidate).hexdigest()
        assert events[0][0] == "admin_ssh_host_update_queued"
        assert ctl.maintenance_pending is None

    asyncio.run(scenario())

@pytest.mark.skipif(os.name != "nt", reason="Windows sharing restrictions only")
def test_scope_revocation_rechecks_grant_after_temporary_file_denial(tmp_path, monkeypatch):
    from lbc import authorizations

    server, node, caller = (asyncssh.generate_private_key("ssh-ed25519") for _ in range(3))
    config = {"device_id": "a" * 32, "ssh_host_private_key": node.export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(server)}
    _, store, _ = provision(tmp_path, monkeypatch, config)
    peer = "b" * 32
    scopes = ["stream.publish", "stream.subscribe"]
    claims, code = protocol.issue(node, config["device_id"], protocol.key_text(node), peer, protocol.key_text(caller), scopes, [],
                                  int(time.time()) + 3600)
    store.save("issued", claims["id"], {"claims": claims})
    path = store.path("issued", claims["id"])
    original_replace, original_load = os.replace, authorizations.load_private
    faults = {"write": 1, "read": 1}

    def replace_once(source, destination):
        if destination == path and faults["write"]:
            faults["write"] -= 1
            raise PermissionError(13, "injected Windows sharing conflict")
        return original_replace(source, destination)

    def load_once(source):
        if source == path and faults["read"]:
            faults["read"] -= 1
            raise PermissionError(13, "injected temporary read failure")
        return original_load(source)

    monkeypatch.setattr(os, "replace", replace_once)
    store.operate({"operation": "revoke-permission", "id": claims["id"], "capability": "stream.subscribe"})
    monkeypatch.setattr(authorizations, "load_private", load_once)
    active, _ = store.check(code, caller, config)
    assert active["scopes"] == ["stream.publish"]
    assert faults == {"write": 0, "read": 0}

    def blocked(_):
        raise PermissionError(13, "persistent file denial")

    monkeypatch.setattr(authorizations, "load_private", blocked)
    with pytest.raises(PermissionError):
        store.check(code, caller, config)


def test_netdrive_binds_owner_signed_request_and_file_grant(tmp_path, monkeypatch):
    import lbc.lb_file_api
    from lbc import netdrive_maintenance as maintenance
    from lbc.netdrive import drive

    lbs = asyncssh.generate_private_key("ssh-ed25519")
    source_key = asyncssh.generate_private_key("ssh-ed25519")
    key = asyncssh.generate_private_key("ssh-ed25519")
    source, destination = "d" * 32, "a" * 32
    sid = "S-1-5-21-100-200-300-1001"
    device = {"device_id": destination, "ssh_host_private_key": key.export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(lbs)}
    folder, _, lbs_code = provision(tmp_path, monkeypatch, device)
    (folder.parent / "service-install.json").write_text('{"auth_operator_sid": "' + sid + '"}')
    monkeypatch.setattr(updater, "switching", lambda _: False)

    def issue():
        return protocol.issue(source_key, source, protocol.key_text(source_key), destination,
                              protocol.key_text(key), ["file.read"], [], int(time.time()) + 600)

    grant, code = issue()
    point = str(tmp_path / "mount")
    policy = {"operation": "netdrive-maintenance", "role": "mount", "peer": source,
              "grant_id": grant["id"], "location": point}
    monkeypatch.setattr(drive, "validate_mount", lambda location, _: location)
    calls = []

    def file_request(_, data):
        calls.append(data)
        return {}

    monkeypatch.setattr(lbc.lb_file_api, "local_request", file_request)

    def request(grant_code, nonce, peer=source):
        action, expires = "netdrive-mount", int(time.time()) + 25
        options = {"peer": peer, "code": grant_code}
        payload = protocol.maintenance_payload(lbs_code, action, nonce, expires, options)
        return {"code": lbs_code, "action": action, "id": nonce, "expires": expires,
                "options": options, "signature": protocol.encode(lbs.sign(payload, b"ssh-ed25519"))}

    def reject(data, status):
        with pytest.raises(Error) as error:
            host_maintenance.operate(folder, data)
        assert error.value.status == status

    reject(request(code, "1" * 32), 403)
    with pytest.raises(Error):
        maintenance.configure(folder, policy, owner=False)
    assert maintenance.configure(folder, policy, owner=True)["configured"]

    wrong = request(code, "2" * 32)
    wrong["options"]["peer"] = "e" * 32
    reject(wrong, 403)
    reject(request(code, "3" * 32, "e" * 32), 403)
    reject(request(issue()[1], "4" * 32), 403)
    assert calls == []
    valid = request(code, "5" * 32)
    assert host_maintenance.operate(folder, valid) == {"state": "completed"}
    assert calls[-1] == {"operation": "mount", "uid": source, "authorization_id": grant["id"],
                         "mount_point": point, "read_only": True, "auto_recover": True,
                         "local_account": {"sid": sid, "revision": "installed"}}
    reject(valid, 409)
    maintenance.configure(folder, {"operation": "netdrive-maintenance", "role": "mount"}, owner=True)
    reject(request(code, "6" * 32), 403)


def test_lbs_netdrive_provision_relays_grant_without_returning_it(tmp_path, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    import lbc.authorizations
    import lbc.lb_file_api
    from lbc import netdrive_maintenance as maintenance
    from lbc.netdrive import drive
    from lbs import host_maintenance as lbs_maintenance
    from lbs.device_store import default_grant_slot

    ids = ("a" * 32, "b" * 32)
    lbs = asyncssh.generate_private_key("ssh-ed25519")
    keys = {uid: asyncssh.generate_private_key("ssh-ed25519") for uid in ids}
    devices = {uid: {"device_id": uid, "ssh_host_private_key": key.export_private_key().decode(),
                     "lbs_ssh_public_key": protocol.key_text(lbs)} for uid, key in keys.items()}
    nodes, codes = {}, {}
    for index, uid in enumerate(ids):
        folder, _, code = provision(tmp_path / str(index), monkeypatch, devices[uid])
        (folder.parent / "service-install.json").write_text('{"auth_operator_sid": "S-1-5-21-1-2-3-1001"}')
        nodes[uid], codes[default_grant_slot(uid)] = folder, code
    lookup = {folder: devices[uid] for uid, folder in nodes.items()}
    monkeypatch.setattr(Store, "device", lambda self: lookup[self.folder])
    monkeypatch.setattr(lbc.authorizations, "request", lambda device, data: {"key": protocol.key_text(keys[data["uid"]])})
    monkeypatch.setattr(updater, "switching", lambda _: False)
    monkeypatch.setattr(drive, "validate_mount", lambda point, folder: point)
    observed = []
    monkeypatch.setattr(lbc.lb_file_api, "local_request",
                        lambda folder, data: observed.append((folder, data)) or {})
    source, target = ids
    share = maintenance.configure(nodes[source], {
        "operation": "netdrive-maintenance", "role": "share", "peer": target,
        "location": str(nodes[source].parent / "shared"),
    }, owner=True)
    maintenance.configure(nodes[target], {
        "operation": "netdrive-maintenance", "role": "mount", "peer": source,
        "grant_id": share["grant_id"], "location": str(tmp_path / "mount"),
    }, owner=True)
    audit = []

    class Control:
        maintenance_ready = True
        maintenance_pending = None

        def __init__(self, uid):
            self.uid = uid

        async def send(self, packet):
            request = {name: value for name, value in packet.items() if name != "type"}
            result = host_maintenance.operate(nodes[self.uid], request)
            assert lbs_maintenance.reply(self, json.dumps({
                "type": "host-maintenance-result", "id": request["id"], "result": result,
            }))

    class Hub:
        controls = {uid: Control(uid) for uid in ids}

        async def dispatch(self, operation, *args):
            return await operation(*args)

    store = SimpleNamespace(get=lambda uid: {"host_key": protocol.key_text(keys[uid])},
                            require_remote_operations=lambda row: None, ssh_identity=lambda: lbs,
                            store=SimpleNamespace(secret=codes.get))
    manager = SimpleNamespace(store=store, hub=Hub(),
                              service=SimpleNamespace(store=SimpleNamespace(
                                  audit=lambda name, fields: audit.append((name, fields)))))
    result = asyncio.run(lbs_maintenance.operate(manager, {
        "action": "netdrive-provision", "source": source, "destination": target,
    }))
    assert result == {"state": "completed", "source": source, "destination": target}
    assert observed[-1][0] == nodes[target] and observed[-1][1]["authorization_id"] == share["grant_id"]
    assert "lba1." not in repr(audit)
    assert all(control.maintenance_pending is None for control in manager.hub.controls.values())


def test_netdrive_lbs_signed_directory_policy_changes_only_its_own_directories(tmp_path, monkeypatch):
    from lbc.lb_file_directories import Directories

    lbs = asyncssh.generate_private_key("ssh-ed25519")
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    host = "a" * 32
    visitor = "b" * 32
    device = {"device_id": host, "ssh_host_private_key": host_key.export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(lbs)}
    folder, _, code = provision(tmp_path, monkeypatch, device)
    (folder.parent / "service-install.json").write_text("{}")
    registry = Directories(folder)
    managed = registry.create("lbs", "new-directory", 0)
    private = registry.create(visitor, "visitor-owned", 0)

    def request(row, nonce, action=protocol.NETDRIVE_DIRECTORY_POLICY):
        expiry = int(time.time()) + 25
        options = {"id": row["id"]}
        if action == protocol.NETDRIVE_DIRECTORY_POLICY:
            options.update(owners=["lbs"], visitors={visitor: ["file.read"]})
        payload = protocol.maintenance_payload(code, action, nonce, expiry, options)
        return {"code": code, "action": action, "id": nonce, "expires": expiry,
                "options": options, "signature": protocol.encode(lbs.sign(payload, b"ssh-ed25519"))}

    data = request(managed, "1" * 32)
    assert host_maintenance.operate(folder, data) == {"state": "completed"}
    assert registry.available_scopes(managed["id"], visitor) == {"file.read"}
    with pytest.raises(Error) as error:
        host_maintenance.operate(folder, request(private, "2" * 32))
    assert error.value.status == 403
    submitted = host_maintenance.operate(folder, request(managed, "3" * 32, protocol.NETDRIVE_DIRECTORY_REMOVE))
    assert submitted["directory"] == {"id": managed["id"], "state": "queued"}
    registry.drain_one()
    status = host_maintenance.operate(folder, request(managed, "4" * 32, protocol.NETDRIVE_DIRECTORY_STATUS))
    assert status["directory"] == {"id": managed["id"], "state": "removed"}


@pytest.mark.parametrize("wrong_signature", [False, True])
def test_sshex_rescue_reuses_fixed_maintenance_signature_and_replay_checks(tmp_path, monkeypatch, wrong_signature):
    import asyncio
    import json
    from types import SimpleNamespace
    from lbc.sshex_unattended import poll
    from lbs import sshex_update

    key = asyncssh.generate_private_key("ssh-ed25519")
    node = asyncssh.generate_private_key("ssh-ed25519")
    device = {"device_id": "a" * 32, "ssh_host_private_key": node.export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(key)}
    folder, _, code = provision(tmp_path, monkeypatch, device)
    claims, _ = protocol.parse(code)
    monkeypatch.setattr(Store, "automatic_record", lambda self: {"admin": {"code": code}})
    monkeypatch.setattr(Store, "check_admin_ssh", lambda self, value, peer: claims["id"])
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/sshex-rescue.enabled").touch()
    monkeypatch.setattr(updater, "installation", lambda: (tmp_path, None))
    calls = []
    monkeypatch.setattr(host_maintenance, "run_action", lambda *args: calls.append(args) or {"state": "queued"})
    inbox = updater.sshex_inbox(tmp_path)
    inbox.mkdir(parents=True)
    manager = SimpleNamespace(store=SimpleNamespace(store=SimpleNamespace(root=tmp_path, get=lambda _: None),
                                                    ssh_identity=lambda: key))
    monkeypatch.setattr(sshex_update, "load_profile", lambda *a: {"address": None, "source": None,
                                                                 "port": 50019, "host_key": node.convert_to_public()})
    monkeypatch.setattr(sshex_update, "admin_ssh_binding", lambda *a: {"grant_id": claims["id"]})
    monkeypatch.setattr(sshex_update, "default_admin_ssh_grant", lambda *a: code)

    async def deliver(root, port, host_key, client_key, job, *, restart, **kwargs):
        assert client_key == key and job is None
        if wrong_signature:
            restart["signature"] = signed(asyncssh.generate_private_key("ssh-ed25519"), code, "restart-lbc",
                                          restart["id"], restart["expires"])["signature"]
        assert "code" not in restart
        (inbox / ".rescue-restart.json").write_text(json.dumps(restart))
        return {"id": restart["id"], "phase": "staged"}

    monkeypatch.setattr(sshex_update, "request", deliver)
    receipt = asyncio.run(sshex_update.operate(manager, device["device_id"], {"rescue_restart": True}, lambda: None))
    assert receipt["phase"] == "staged"
    (folder / "runtime.json").write_text(json.dumps({
        "schema": "lbc-runtime/v1", "generation": "1" * 32,
    }), encoding="ascii")
    poll(folder, announce=True)
    poll(folder, announce=True)
    result = json.loads((folder / "sshex-restart-status.json").read_text())
    assert result["phase"] == ("failed" if wrong_signature else "queued")
    baseline = json.loads((folder / "sshex-restart-baseline.json").read_text())
    assert baseline["id"] == receipt["id"] and baseline["generation"] == "1" * 32
    assert type(baseline["requested_at"]) is float
    assert calls == ([] if wrong_signature else [(folder, "restart-lbc")])

def netdrive_grant_request(key, code, action, options, nonce):
    expires = int(time.time()) + 25
    return {"id": nonce * 32, "code": code, "action": action, "options": options, "expires": expires,
            "signature": protocol.encode(key.sign(
                protocol.maintenance_payload(code, action, nonce * 32, expires, options), b"ssh-ed25519"))}


def test_lbs_admin_can_issue_and_revoke_selected_netdrive_directory(tmp_path, monkeypatch):
    lbs = asyncssh.generate_private_key("ssh-ed25519")
    node = asyncssh.generate_private_key("ssh-ed25519")
    recipient = asyncssh.generate_private_key("ssh-ed25519")
    device = {"device_id": "a" * 32, "ssh_host_private_key": node.export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(lbs)}
    folder, store, ordinary = provision(tmp_path, monkeypatch, device)
    chosen = folder.parent / "incoming"
    chosen.mkdir()
    administrator = store.issue({"operation": "issue", "delegate": True, "audience": None,
                                 "scopes": [], "ports": [8080], "hours": 2, "directory": str(folder.parent / "shared"),
                                 "lbs_admin": True, "maintenance_actions": ["restart-lbc"]})["code"]
    options = {"directory": str(chosen), "audience": "c" * 32,
               "scopes": ["file.read", "file.write"], "hours": 1}
    action = protocol.NETDRIVE_GRANT_ISSUE
    with pytest.raises(Error) as denied:
        host_maintenance.operate(folder, netdrive_grant_request(lbs, ordinary, action, options, "1"))
    assert denied.value.status == 403

    def issue(nonce):
        result = host_maintenance.operate(
            folder, netdrive_grant_request(lbs, administrator, action, options, nonce))
        parent, _ = protocol.parse(result["code"])
        _, child = protocol.issue(lbs, device["device_id"], protocol.key_text(node), options["audience"],
                                  protocol.key_text(recipient), options["scopes"], [], parent["expires"],
                                  parent_code=result["code"])
        authorize = store.bind_file_rpc(child, recipient, device)
        live, bound = authorize(writable=True)
        assert live["scopes"] == options["scopes"]
        assert live["expires"] <= int(time.time()) + 3600
        assert bound["directory"] == str(chosen)
        assert bound["managed_by_lbs"]["id"] == protocol.parse(administrator)[0]["id"]
        with pytest.raises(Error):
            authorize(deletable=True)
        other = asyncssh.generate_private_key("ssh-ed25519")
        _, misdirected = protocol.issue(lbs, device["device_id"], protocol.key_text(node), "d" * 32,
                                        protocol.key_text(other), options["scopes"], [], parent["expires"],
                                        parent_code=result["code"])
        with pytest.raises(Error) as wrong_recipient:
            store.bind_file_rpc(misdirected, other, device)
        assert wrong_recipient.value.status == 403
        return parent["id"], authorize

    grant_id, authorize = issue("2")
    request = netdrive_grant_request(
        lbs, administrator, protocol.NETDRIVE_GRANT_REVOKE, {"id": grant_id}, "3")
    assert host_maintenance.operate(folder, request) == {"state": "completed"}
    with pytest.raises(Error) as revoked:
        authorize(writable=True)
    assert revoked.value.status == 403

    _, second = issue("4")
    configure(folder, {"allow_admin": False, "expected_revision": 2})
    with pytest.raises(Error) as disabled:
        second(writable=True)
    assert disabled.value.status == 403


def test_netdrive_admin_api_delivers_only_the_child_and_revokes_on_failure(service, tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from lbs import access_routes, host_maintenance as server
    from lbs.device_store import DeviceError

    lbs = asyncssh.generate_private_key("ssh-ed25519")
    node = asyncssh.generate_private_key("ssh-ed25519")
    peer = asyncssh.generate_private_key("ssh-ed25519")
    device = {"device_id": "a" * 32, "ssh_host_private_key": node.export_private_key().decode(),
              "lbs_ssh_public_key": protocol.key_text(lbs)}
    folder, store, _ = provision(tmp_path, monkeypatch, device)
    administrator = store.issue({"operation": "issue", "delegate": True, "audience": None,
                                 "scopes": [], "ports": [8080], "hours": 2, "directory": str(folder.parent / "shared"),
                                 "lbs_admin": True, "maintenance_actions": ["restart-lbc"]})["code"]
    recipient = "c" * 32
    hosts = {device["device_id"]: {"host_key": protocol.key_text(node)},
             recipient: {"host_key": protocol.key_text(peer)}}
    signed_parents = []
    delivery_fail = False
    receiver_closed = False

    def require_remote_operations(row):
        if row is hosts[recipient] and receiver_closed:
            raise DeviceError(403, "recipient remote operations are disabled")

    async def dispatch(operation, hub, target, packet):
        assert target == device["device_id"]
        assert packet["code"] == administrator

        async def send(message):
            result = host_maintenance.operate(folder, {k: v for k, v in message.items() if k != "type"})
            if "code" in result:
                signed_parents.append(protocol.parse(result["code"])[0]["id"])
            assert server.reply(control, json.dumps({
                "type": "host-maintenance-result", "id": message["id"], "result": result,
            }))

        control = SimpleNamespace(send=send, maintenance_ready=True, maintenance_pending=None)
        return await operation(SimpleNamespace(controls={target: control}), target, packet)

    async def deliver(manager, data):
        child = protocol.control_delivery_claims(data["code"], protocol.key_text(lbs), recipient)
        if delivery_fail:
            raise DeviceError(503, "recipient unavailable")
        return {"id": child["id"], "imported": True}

    monkeypatch.setattr(access_routes, "default_admin_ssh_grant", lambda *_: administrator)
    monkeypatch.setattr(access_routes, "deliver_grant", deliver)
    manager = SimpleNamespace(store=SimpleNamespace(get=hosts.__getitem__, ssh_identity=lambda: lbs,
                                                     require_remote_operations=require_remote_operations),
                              service=SimpleNamespace(store=SimpleNamespace(audit=lambda *args: None)),
                              hub=SimpleNamespace(dispatch=dispatch))
    payload = {"action": protocol.NETDRIVE_GRANT_ISSUE, "target": device["device_id"],
               "options": {"directory": str(folder.parent / "shared"), "audience": recipient,
                           "scopes": ["file.read", "file.write"], "hours": 1}}
    # Keep the real HTTP authentication and dispatch. Route only the manager
    # argument to the isolated target and avoid patching recursive calls.
    original_manager = server.manage_netdrive_grant

    async def select_manager(_manager, data):
        return await original_manager(manager, data)

    monkeypatch.setattr(server, "manage_netdrive_grant", select_manager)
    client = admin_client(service)
    url = "/api/authorizations/maintenance"
    assert TestClient(client.app).post(url, json=payload).status_code in (401, 403)
    api = client.post(url, json=payload)
    assert api.status_code == 200, api.text
    response = api.json()
    assert response["imported"] is True and "code" not in response
    assert response["directory_grant_id"] == signed_parents[0]
    assert store.path("issued", signed_parents[0]).is_file()
    revoke = {"action": protocol.NETDRIVE_GRANT_REVOKE, "target": device["device_id"],
              "options": {"id": response["directory_grant_id"]}}
    revoked = client.post(url, json=revoke | {"code": administrator})
    assert revoked.status_code == 200 and revoked.json()["state"] == "completed"
    assert not store.path("issued", signed_parents[0]).exists()

    delivery_fail = True
    assert client.post(url, json=payload).status_code == 503
    assert not store.path("issued", signed_parents[1]).exists()

    receiver_closed = True
    assert client.post(url, json=payload).status_code == 403
    assert len(signed_parents) == 2

    manual = payload | {"options": payload["options"] | {"import_by_caller": True}}
    pending = client.post(url, json=manual)
    assert pending.status_code == 200
    result = pending.json()
    assert result["imported"] is False and result["directory_grant_id"] == signed_parents[2]
    assert set(result) == {"id", "target", "expires", "code", "directory_grant_id", "imported"}
    child, _ = protocol.parse(result["code"])
    assert child["audience"] == recipient
    assert client.post(url, json=revoke | {"options": {"id": signed_parents[2]}}).status_code == 200
    assert not store.path("issued", signed_parents[2]).exists()

