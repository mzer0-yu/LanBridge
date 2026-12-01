"""Local issuance, import, and authoritative checks for LBC grants."""

import hashlib
import os
import secrets
import time
from pathlib import Path

import asyncssh

import lb_access as protocol
from .identity import read_device
from .security import Error, load_private, private_dir, save_private
from .ssh_state import InstanceLock


PATH = "/v1/device/authorizations"
FILE_SCOPES = protocol.FILE_SCOPES
DEFAULT_GRANT_RENEWAL_SECONDS = 30 * 86400
LBS_ADMIN_SCOPES = {protocol.SSH_ADMIN, protocol.SSH_ADMIN_DELEGATE}
OWNER_SCOPES = LBS_ADMIN_SCOPES | protocol.ADMIN_FILE_SCOPES
REVOCABLE_SCOPES = FILE_SCOPES | OWNER_SCOPES | {"stream.publish", "stream.subscribe", "task.package"}


def command_grant_hint(*, admin):
    permission = "管理员控制权限" if admin else "普通控制权限"
    return f"请向本机当前接入的 LBS 管理员申请对目标 LBC 的{permission}，并提供双方设备 UID。"


def require_owner(owner):
    if not owner:
        raise Error(403, "只有 LBC 所有者可以变更管理员授权", reason="lbc_owner_required")


def request(device, data):
    from .client import API
    return API(device["server_url"], device["device_token"]).call(PATH, data)


def grant_file_io(operation, *args):
    # Windows can temporarily deny reads or replacement while a peer holds
    # a handle to the grant file. Only a successful fresh read authorizes.
    attempts = 8 if os.name == "nt" else 1
    for attempt in range(attempts):
        try:
            return operation(*args)
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(.02)


def save_record(path, value):
    temp = path.with_name("." + secrets.token_hex(12))
    try:
        save_private(temp, value)
        grant_file_io(os.replace, temp, path)
    finally:
        temp.unlink(missing_ok=True)



def import_control_delivery(folder, data):
    """Import on the LBC service identity after checking the enrolled LBS and the named grant."""
    fields = {'id', 'code', 'expires', 'signature', 'verify'}
    if (not isinstance(data, dict) or set(data) not in (fields, fields | {'administrator'})
            or type(data['verify']) is not bool or ('administrator' in data and data['administrator'] is not True)):
        raise Error(400, '控制授权交付请求无效')
    from .local_runtime import _read_json

    store = Store(folder)
    if not store.automatic_policy()[0] or _read_json(Path(folder).parent / "service-install.json").get("auto_lbs_grant") is not True:
        raise Error(403, "The LBC has disabled LBS management")
    device = store.device()
    administrator = data.get('administrator', False)
    now = int(time.time())
    try:
        protocol.uid(data['id'])
        claims = protocol.control_delivery_claims(data['code'], device['lbs_ssh_public_key'],
                                                  device['device_id'], now=now, administrator=administrator)
        if (type(data['expires']) is not int or not now < data['expires'] <= now + 60
                or not isinstance(data['signature'], str) or len(data['signature']) > 200
                or not protocol.public(device['lbs_ssh_public_key']).verify(
                    protocol.control_delivery_payload(data['code'], device['device_id'], data['id'],
                                                      data['expires'], data['verify'], administrator=administrator),
                    protocol.decode(data['signature']))):
            raise Error(403, '控制授权交付签名或时限无效')
    except protocol.GrantError as error:
        raise Error(error.status, error.message) from None
    except (ValueError, TypeError):
        raise Error(403, '控制授权交付签名或时限无效') from None
    if data['verify'] and 'ssh' not in claims['scopes']:
        raise Error(400, '验证需要普通命令范围')
    if administrator:
        record = store.automatic_record()
        if not store.automatic_policy()[1] or not record or record.get('revoked') or not record.get('admin'):
            raise Error(403, '接收设备没有给当前 LBS 开放本机管理员授权')
        store.check_admin_ssh(record['admin']['code'], device['lbs_ssh_public_key'])
    store.import_code(data['code'])
    stored, _ = store.imported(claims['id'])
    if stored != claims:
        raise Error(409, '本机已存在其他同 ID 授权')
    result = {'id': claims['id'], 'target': claims['target'], 'expires': claims['expires']}
    if data['verify']:
        import asyncio
        from .rpc_exec import execute

        async def probe():
            # A cold path can take thirteen seconds before TLS and hostname.
            # Keep the device's probe below the LBS's 22-second receipt timeout.
            async with asyncio.timeout(18):
                if administrator:
                    from .access_operations import execute as execute_as
                    command = ('[Security.Principal.WindowsPrincipal]::new('
                               '[Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole('
                               '[Security.Principal.WindowsBuiltInRole]::Administrator)')
                    output = await execute_as(folder, claims['id'], command, admin=True)
                    if output['exit_status'] != 0:
                        return 'command-rejected'
                    return 'administrator' if output['stdout'].strip().lower() == 'true' else 'token-unconfirmed'
                output = await execute(folder, claims['id'], 'hostname')
                return output['exit_status'] == 0

        try:
            verification = asyncio.run(probe())
        except (Error, OSError, TimeoutError, protocol.GrantError):
            verification = 'connection-unavailable' if administrator else False
        result['verified'] = verification == 'administrator' if administrator else verification
        if administrator:
            result['verification_status'] = verification
    return result


class Store:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.base = self.folder / "authorizations"

    def device(self):
        return read_device(self.folder / "device.secret")

    def path(self, group, grant_id):
        return self.base / group / (protocol.uid(grant_id) + ".secret")

    def records(self, group):
        for path in sorted((self.base / group).glob("*.secret")):
            try:
                yield load_private(path)
            except FileNotFoundError:
                continue

    def save(self, group, grant_id, record):
        self.base.mkdir(exist_ok=True)
        with InstanceLock(self.base / "write.lock"):
            path = self.path(group, grant_id)
            if path.exists():
                return
            if sum(1 for _ in self.records(group)) >= 128:
                raise Error(409, "授权列表已满，请先清理已过期授权")
            save_record(path, record)

    def automatic_record(self):
        try:
            return grant_file_io(load_private, self.base / "default-lbs.secret")
        except FileNotFoundError:
            return None

    def automatic_policy(self):
        binary = self.folder.parent.parent / "bin"
        enabled = not (binary / "lbs-management-disabled.marker").is_file()
        return enabled, enabled and (binary / "lbs-admin-grant.marker").is_file()

    def automatic_admin_status(self, state):
        from .local_runtime import _read_json

        enabled, admin_enabled = self.automatic_policy()
        if not enabled:
            return "management_disabled"
        try:
            if _read_json(self.folder.parent / "service-install.json").get("auto_lbs_grant") is not True:
                return "install_setting_missing"
        except FileNotFoundError:
            return "install_setting_missing"
        if not admin_enabled:
            return "admin_selection_missing"
        row = self.automatic_record()
        if row:
            if row.get("revoked"):
                return "revoked"
            claims = row["claims"]
            device = self.device()
            if claims["target"] != device["device_id"] or claims["audience_key"] != device["lbs_ssh_public_key"]:
                return "identity_mismatch"
            if row.get("admin"):
                return "submitted" if state == "confirmed" else "server_ack_pending"
        return "local_error" if state == "retrying" else "pending"

    def confirmed_admin_ssh_binding(self, state, acknowledged_digest):
        from lb_admin_ssh import binding_from_grant

        status = self.automatic_admin_status(state)
        if status in {"management_disabled", "install_setting_missing", "admin_selection_missing", "revoked", "identity_mismatch"}:
            raise Error(403, "当前 LBC 未向此 LBS 开放管理员 SSH，请核对本机授权设置。")
        if status != "submitted":
            raise Error(409, "等当前 LBS 确认管理员 SSH 授权后再继续。")
        row = self.automatic_record()
        if not row or row.get("revoked") or not row.get("admin"):
            raise Error(409, "当前管理员 SSH 授权已变更，请重新检查。")
        code = row["admin"]["code"]
        if hashlib.sha256(code.encode("ascii")).hexdigest() != acknowledged_digest:
            raise Error(409, "当前 LBS 尚未确认这一份管理员 SSH 授权。")
        device = self.device()
        host = asyncssh.import_private_key(device["ssh_host_private_key"])
        return binding_from_grant(code, device_id=device["device_id"],
                                  host_key=protocol.key_text(host), lbs_key=device["lbs_ssh_public_key"])

    def default_lbs_grant(self, config, *, standing=False, administrator=False, delegation=False):
        from .local_runtime import _read_json
        enabled, admin_enabled = self.automatic_policy()
        if not enabled:
            return ""
        try:
            if _read_json(self.folder.parent / "service-install.json").get("auto_lbs_grant") is not True:
                return None
        except FileNotFoundError:
            return None
        administrator = administrator and standing and admin_enabled
        if delegation and not administrator:
            return ""
        group = "peer_admin" if delegation else "admin"
        self.base.mkdir(exist_ok=True)
        with InstanceLock(self.base / "write.lock"):
            row = self.automatic_record()
            key = asyncssh.import_private_key(config["ssh_host_private_key"])
            target_key = protocol.key_text(key)
            now = int(time.time())
            if row is not None:
                claims = row["claims"]
                if row.get("revoked") or claims["audience_key"] != config["lbs_ssh_public_key"]:
                    return ""
                if claims["target"] != config["device_id"]:
                    # The local installer opted in and the peer's pinned LBS key is unchanged.
                    # A previous registration's signed grants cannot be reused for a new UID.
                    if not administrator:
                        return ""
                    row = None
                elif claims["target_key"] != target_key:
                    return ""
            if row is not None:
                if administrator and row.get(group):
                    return row[group]["code"]
                if standing and not administrator and row.get("standing"):
                    return row["standing"]["code"]
                if not standing:
                    if claims["expires"] > now + DEFAULT_GRANT_RENEWAL_SECONDS:
                        return row["code"]
                    renewed, code = protocol.issue(key, claims["target"], target_key, "lbs", claims["audience_key"],
                                                   claims["scopes"], claims["ports"], now + protocol.MAX_LIFETIME,
                                                   delegate=True)
                    row = row | {"claims": renewed, "code": code,
                                 "previous_claims": claims if claims["expires"] > now else None}
            else:
                from .lb_file_fs import shared_root
                folder = private_dir(self.folder.parent / "LBS-Shared")
                root = shared_root(self.folder, str(folder))
                claims, code = protocol.issue(key, config["device_id"], target_key, "lbs", config["lbs_ssh_public_key"],
                                              sorted(protocol.DEFAULT_LBS_SCOPES), [], now + protocol.MAX_LIFETIME,
                                              delegate=True)
                row = {"claims": claims, "code": code, "directory": str(root.path), "root": list(root.identity)}
            if administrator:
                scopes = protocol.DEFAULT_LBS_DELEGATION_SCOPES if delegation else protocol.DEFAULT_LBS_ADMIN_SCOPES
                claims, code = protocol.issue(key, config["device_id"], target_key, "lbs", config["lbs_ssh_public_key"],
                                              sorted(scopes), [], 0, delegate=True)
                row[group] = {"claims": claims, "code": code}
                if not delegation:
                    row[group]["maintenance_actions"] = list(protocol.DEFAULT_LBS_MAINTENANCE)
                save_record(self.base / "default-lbs.secret", row)
                return code
            if standing:
                # Preserve the timed grant and its children for a mixed-version fleet.
                claims = row["claims"]
                trusted, code = protocol.issue(key, claims["target"], target_key, "lbs", claims["audience_key"],
                                               claims["scopes"], claims["ports"], 0, delegate=True)
                row["standing"] = {"claims": trusted, "code": code}
            save_record(self.base / "default-lbs.secret", row)
            return row["standing"]["code"] if standing else row["code"]

    def issue(self, data, *, owner=True, admin_file_root=None, managed_by_lbs=None, managed_recipient=None):
        fields = {"operation", "audience", "scopes", "ports", "directory", "delegate"}
        if not fields <= set(data) or set(data) - fields - {"hours", "vpn_port", "ssh_admin", "lbs_admin", "ssh_admin_delegate", "maintenance_actions"}:
            raise Error(400, "签发授权参数无效")
        hours = data.get("hours", 0)
        if type(data["delegate"]) is not bool or type(hours) is not int or not 0 <= hours <= 8760:
            raise Error(400, "授权有效期须为 0 至 8760 小时，0 表示长期有效")
        lbs_admin = data.get("lbs_admin", False)
        if (type(lbs_admin) is not bool or (lbs_admin and not data["delegate"])
                or ("lbs_admin" in data and "ssh_admin" in data)):
            raise Error(400, "管理员权限只能由本机授予当前 LBS")
        ssh_admin = data.get("ssh_admin", lbs_admin)
        if type(ssh_admin) is not bool or (ssh_admin and not data["delegate"]):
            raise Error(400, "管理员级 SSH 只能授权当前 LBS")
        ssh_admin_delegate = data.get("ssh_admin_delegate", False)
        if type(ssh_admin_delegate) is not bool or (ssh_admin_delegate and not data["delegate"]):
            raise Error(400, "只有当前 LBS 可以获得代签管理员级授权的权限")
        if ssh_admin or ssh_admin_delegate:
            require_owner(owner)
        maintenance_actions = data.get("maintenance_actions", [])
        if (not isinstance(maintenance_actions, list) or len(maintenance_actions) > len(protocol.MAINTENANCE_ACTIONS)
                or any(action not in protocol.MAINTENANCE_ACTIONS for action in maintenance_actions)
                or len(set(maintenance_actions)) != len(maintenance_actions)
                or maintenance_actions and not data["delegate"]):
            raise Error(400, "主机维护只能按具体操作授权当前 LBS")
        vpn_port = data.get("vpn_port")
        if vpn_port is not None:
            if not data["delegate"] or type(vpn_port) is not int or not 1024 <= vpn_port <= 65535:
                raise Error(400, "VPN 控制只能授权当前 LBS，并须指定本机入口")
            from .science_config import selected
            vpn_exit = selected(self.folder, vpn_port, vpn=True)
        config = self.device()
        target = config["device_id"]
        key = asyncssh.import_private_key(config["ssh_host_private_key"])
        if data["delegate"]:
            if data["audience"] is not None or not isinstance(data["scopes"], list):
                raise Error(400, "委托授权的接收方必须为当前 LBS")
            extra = set()
            if vpn_port is not None:
                extra.add(protocol.VPN_CONTROL)
            if ssh_admin:
                extra.add(protocol.SSH_ADMIN)
            if ssh_admin_delegate:
                extra.add(protocol.SSH_ADMIN_DELEGATE)
            if maintenance_actions:
                extra.add(protocol.MAINTENANCE)
            if data["scopes"]:
                scopes, ports = protocol.permissions(data["scopes"], data["ports"])
                if extra or not set(scopes) <= protocol.FILE_DELEGATION_SCOPES:
                    raise Error(400, "目录委托只支持文件读取及写入")
                if not isinstance(data["directory"], str) or not data["directory"].strip():
                    raise Error(400, "目录委托必须明确指定共享目录")
            else:
                scopes, ports = protocol.permissions(sorted(protocol.SCOPES | extra), data["ports"])
            audience = "lbs"
            audience_key = config["lbs_ssh_public_key"]
        else:
            scopes, ports = protocol.permissions(data["scopes"], data["ports"])
            if OWNER_SCOPES.intersection(scopes):
                require_owner(owner)
            audience = data["audience"]
            admin_file = bool(protocol.ADMIN_FILE_SCOPES.intersection(scopes))
            if admin_file and audience is None:
                raise Error(400, "管理员文件授权须指定接收设备或当前 LBS")
            audience_key = None
            if admin_file and audience == "lbs":
                audience_key = config["lbs_ssh_public_key"]
            elif audience is not None:
                protocol.uid(audience)
                if audience == target:
                    raise Error(400, "接收设备不能是本机")
                audience_key = request(config, {"operation": "peer", "uid": audience})["key"]
        directory = data["directory"]
        if admin_file_root is not None:
            if (not protocol.ADMIN_FILE_SCOPES.issuperset(scopes) or not isinstance(directory, str)
                    or not 1 <= len(directory) <= 4096 or not Path(directory).is_absolute()
                    or len(Path(directory).parts) < 2 or Path(directory).drive.startswith(chr(92) * 2)
                    or type(admin_file_root) is not list or len(admin_file_root) != 2
                    or any(type(value) is not int or value < 0 for value in admin_file_root)):
                raise Error(400, "管理员文件目录绑定无效")
            root_identity = admin_file_root
        elif (FILE_SCOPES | protocol.ADMIN_FILE_SCOPES).intersection(scopes) or "transfer.receive" in scopes:
            from .lb_file_fs import shared_root
            root = shared_root(self.folder, directory)
            directory = str(root.path)
            root_identity = list(root.identity)
        elif directory is not None:
            raise Error(400, "仅 LB File 权限使用共享目录")
        else:
            root_identity = None
        binding = (protocol.admin_file_directory_binding(directory, root_identity)
                   if protocol.ADMIN_FILE_SCOPES.intersection(scopes) else None)
        claims, code = protocol.issue(key, target, protocol.key_text(key), audience, audience_key,
                                      scopes, ports, int(time.time()) + hours * 3600 if hours else 0,
                                      delegate=data["delegate"], directory_binding=binding)
        record = {"claims": claims, "directory": directory, "root": root_identity}
        if lbs_admin:
            from .execution_policy import load

            record["lbs_admin_revision"] = load(self.folder)["revision"]
        if maintenance_actions:
            record["maintenance_actions"] = sorted(maintenance_actions)
        if vpn_port is not None:
            record["vpn_exit"] = {key: vpn_exit[key] for key in ("port", "route_id", "device_id")}
        if managed_by_lbs is not None:
            record["managed_by_lbs"] = managed_by_lbs
            record["managed_recipient"] = managed_recipient
        self.save("issued", claims["id"], record)
        (self.folder / "lb-file-requested").touch(exist_ok=True)
        return issued_summary(record) | {"code": code}

    def import_code(self, code):
        claims, parent = protocol.parse(code)
        device = self.device()
        key = asyncssh.import_private_key(device["ssh_host_private_key"])
        if (claims["delegate"] or claims["target"] == device["device_id"]
                or claims["audience"] not in (None, device["device_id"])
                or claims["audience_key"] not in (None, protocol.key_text(key))):
            raise Error(403, "授权对象与本机不匹配")
        self.save("imported", claims["id"], {"claims": claims, "code": code})
        return summary(claims, parent)

    def issue_netdrive_directory(self, folder_id, caller, caller_key, config, *, write):
        from .lb_file_directories import Directories

        scopes = Directories(self.folder).available_scopes(folder_id, caller)
        if write and 'file.write' not in scopes:
            raise Error(403, 'NetDrive 目录只允许读取')
        scopes = sorted(scopes if write else {'file.read'})
        key = asyncssh.import_private_key(config["ssh_host_private_key"])
        claims, code = protocol.issue(key, config["device_id"], protocol.key_text(key), caller,
                                      protocol.key_text(caller_key), scopes, [], 0)
        self.save("issued", claims["id"], {"claims": claims, "netdrive_directory": folder_id,
                                            "directory": None, "root": None})
        return {"code": code, "id": claims["id"], "scopes": scopes}

    def check(self, code, caller_key, config):
        return self._active_grant(*self._verified_grant(code, caller_key, config))

    def check_lbs_exec(self, code, caller_key, config):
        live, record = self._active_grant(*self._verified_grant(code, caller_key, config, allow_lbs_exec=True))
        if "ssh" not in live["scopes"]:
            raise Error(403, "当前 LBS 的普通命令授权已撤销")
        return live, record

    def bind_file_rpc(self, code, caller_key, config, *, administrator=False):
        claims, parent = self._verified_grant(code, caller_key, config)
        read, write, delete = ((protocol.ADMIN_FILE_READ, protocol.ADMIN_FILE_WRITE,
                                protocol.ADMIN_FILE_DELETE) if administrator else
                               ('file.read', 'file.write', 'file.delete'))

        directory, root = None, None
        _, bound = self._active_grant(claims, parent)
        managed_binding = bound.get('_managed_binding')
        if administrator:
            live, record = self._active_grant(claims, parent)
            directory, root = record.get('directory'), record.get('root')
            if (read not in live['scopes'] or not isinstance(directory, str) or not directory
                    or not isinstance(root, list) or len(root) != 2
                    or any(type(value) is not int for value in root)):
                raise Error(403, 'Administrator file authorization has no valid directory binding')
            root = tuple(root)

        def authorize(writable=False, deletable=False):
            live, record = self._active_grant(claims, parent)
            if administrator and (directory != record.get('directory') or list(root) != record.get('root')):
                raise Error(403, 'Administrator file directory binding changed')
            if managed_binding != record.get('_managed_binding'):
                raise Error(409, 'NetDrive 存储或回收站设置已变化，请重新连接')
            scopes = live['scopes']
            if read not in scopes or (writable and write not in scopes) or (deletable and delete not in scopes):
                raise Error(403, 'File operation is not authorized')
            return live, record

        return authorize

    @staticmethod
    def _verified_grant(code, caller_key, config, *, allow_lbs_exec=False):
        claims, parent = protocol.parse(code)
        command_root = (allow_lbs_exec and parent is None and claims["audience"] == "lbs"
                        and claims["audience_key"] == config["lbs_ssh_public_key"])
        if claims["target"] != config["device_id"] or (claims["delegate"] and not command_root):
            raise Error(403, "授权目标或类型不匹配")
        if caller_key.get_algorithm() != "ssh-ed25519":
            raise Error(403, "调用设备公钥无效")
        if claims["audience_key"] not in (None, protocol.key_text(caller_key)):
            raise Error(403, "授权接收设备不匹配")
        if parent and parent["audience_key"] != config["lbs_ssh_public_key"]:
            raise Error(403, "委托服务端身份已变化")
        if claims["audience"] == "lbs" and claims["audience_key"] != config["lbs_ssh_public_key"]:
            raise Error(403, "LBS 身份已变化")
        return claims, parent

    def _active_grant(self, claims, parent):
        now = int(time.time())
        for grant in (claims, parent):
            if grant and grant["expires"] and not now < grant["expires"] <= now + protocol.MAX_LIFETIME:
                raise Error(403, 'Authorization has expired')
        record = self.issued_record(parent or claims)
        if administrator := record.get("managed_by_lbs"):
            from .execution_policy import load

            if parent is None or claims["audience"] != record.get("managed_recipient"):
                raise Error(403, "目录授权只允许指定接收设备访问")
            config = self.device()
            if (administrator["target"] != config["device_id"]
                    or administrator["audience_key"] != config["lbs_ssh_public_key"]
                    or not load(self.folder)["allow_admin"]):
                raise Error(403, "目录授权对应的 LBS 管理权限已失效")
            live, _ = self._active_grant(administrator, None)
            if not {protocol.SSH_ADMIN, protocol.MAINTENANCE} <= set(live["scopes"]):
                raise Error(403, "目录授权对应的 LBS 管理权限已撤销")
        if parent and self.path("revoked", claims["id"]).exists():
            raise Error(403, "子授权已撤销")
        denied = set(record.get("revoked_scopes", ()))
        if parent and protocol.SSH_ADMIN_DELEGATE in denied:
            denied.add(protocol.SSH_ADMIN)
        if denied:
            current = [scope for scope in claims["scopes"] if scope not in denied]
            if not current:
                raise Error(403, "授权的操作已撤销")
            claims = claims | {"scopes": current}
        if folder_id := record.get("netdrive_directory"):
            from .lb_file_directories import Directories

            registry = Directories(self.folder)
            owner = claims["audience"]
            managed = registry.open_record(folder_id, owner)
            allowed = registry.scopes(managed, owner)
            record = record | {"_managed_binding": [managed[key] for key in ('path', 'dev', 'ino', 'recycle_disabled')]}
            current = [scope for scope in claims["scopes"] if scope in allowed]
            if "file.read" not in current:
                raise Error(403, "NetDrive 目录访问权限已撤销")
            claims = claims | {"scopes": current}
        return claims, record

    def check_admin_ssh(self, code, peer_key):
        claims, parent = protocol.parse(code)
        config = self.device()
        host_key = protocol.key_text(asyncssh.import_private_key(config["ssh_host_private_key"]))
        try:
            protocol.require_admin_binding(claims, parent, config["device_id"], host_key, config["lbs_ssh_public_key"])
        except protocol.GrantError as error:
            raise Error(error.status, error.message) from None
        if peer_key != claims["audience_key"]:
            raise Error(403, "当前 LBS 未获管理员级 SSH 授权")
        record = self.issued_record(claims)
        if protocol.SSH_ADMIN in record.get("revoked_scopes", ()):
            raise Error(403, "当前 LBS 的管理员级 SSH 授权已撤销")
        from .execution_policy import load

        policy = load(self.folder)
        if not policy["allow_admin"] and record.get("lbs_admin_revision") != policy["revision"]:
            raise Error(403, "目标机尚未启用此 LBS 的管理员级 SSH")
        return claims["id"]

    def issued_record(self, root):
        if self.path("interrupted", root["id"]).is_file():
            raise Error(403, "授权已撤销")
        try:
            record = grant_file_io(load_private, self.path("issued", root["id"]))
        except FileNotFoundError:
            record = self.automatic_record()
            if not record or record.get("revoked"):
                raise Error(403, "授权已撤销") from None
            enabled, admin_enabled = self.automatic_policy()
            if not enabled:
                raise Error(403, "已关闭 LBS 自动授权") from None
            administrator_grant = any(record.get(group, {}).get("claims") == root for group in ("admin", "peer_admin"))
            if administrator_grant and not admin_enabled:
                raise Error(403, "当前安装设置未允许 LBS 自动管理员授权") from None
            if record.get("peer_admin", {}).get("claims") == root:
                from .local_runtime import _read_json

                try:
                    management = _read_json(self.folder.parent / "service-install.json").get("auto_lbs_grant")
                except FileNotFoundError:
                    management = None
                if management is not True:
                    raise Error(403, "当前安装设置未允许 LBS 管理") from None
            for alternative in (record.get("admin"), record.get("peer_admin"), record.get("standing")):
                if alternative and alternative["claims"] == root:
                    return record | alternative
            previous = record.get("previous_claims")
            if previous and previous == root and previous["expires"] > time.time():
                return record | {"claims": previous}
            if record["claims"]["id"] != root["id"]:
                raise Error(403, "授权已撤销") from None
        stored = record["claims"]
        if stored.get("permission_revocation_record") is True:
            stored = {key: value for key, value in stored.items() if key != "permission_revocation_record"}
        if stored != root:
            raise Error(403, "授权与本机签发记录不匹配")
        if protocol.ADMIN_FILE_SCOPES.intersection(root["scopes"]):
            try:
                binding = protocol.admin_file_directory_binding(record.get("directory"), record.get("root"))
            except protocol.GrantError:
                raise Error(403, "管理员文件授权的目录记录无效") from None
            if binding != root.get("directory_binding"):
                raise Error(403, "管理员文件目录与签名绑定不匹配")
        return record

    def revoke_delegated(self, code, *, owner=True):
        claims, parent = protocol.parse(code)
        if protocol.SSH_ADMIN in claims["scopes"]:
            require_owner(owner)
        config = self.device()
        if (not parent or claims["target"] != config["device_id"]
                or parent["audience_key"] != config["lbs_ssh_public_key"]):
            raise Error(403, "仅能撤销本机委托签发的普通授权")
        self.issued_record(parent)
        with InstanceLock(self.base / "write.lock"):
            revoked = self.path("revoked", claims["id"])
            if not revoked.exists():
                for row in self.records("revoked"):
                    if row["expires"] and row["expires"] <= time.time():
                        self.path("revoked", row["id"]).unlink(missing_ok=True)
                save_record(revoked, {"id": claims["id"], "expires": claims["expires"]})
        return {"id": claims["id"], "removed": True}

    def imported(self, grant_id):
        try:
            row = load_private(self.path("imported", grant_id))
        except FileNotFoundError:
            raise Error(404, "没有找到此已导入授权") from None
        claims, _ = protocol.parse(row["code"])
        return claims, row["code"]

    def command_grant(self, grant_id, *, admin):
        hint = command_grant_hint(admin=admin)
        try:
            claims, code = self.imported(grant_id)
        except Error as error:
            if error.status != 404:
                raise
            raise Error(404, "本机没有找到此控制授权，命令未发送。",
                        reason="lbc_control_grant_required", hint=hint) from None
        except protocol.GrantError as error:
            if error.status != 403:
                raise
            raise Error(403, error.message, reason="lbc_control_grant_invalid", hint=hint) from None
        scope = protocol.SSH_ADMIN if admin else "ssh"
        if scope not in claims["scopes"]:
            raise Error(403, "当前授权不包含所选执行身份的控制权限，命令未发送。",
                        reason="lbc_control_scope_required", hint=hint)
        return claims, code

    def revoke_permission(self, data, *, owner):
        scope = data["capability"]
        if not isinstance(scope, str) or scope not in REVOCABLE_SCOPES | set(protocol.MAINTENANCE_ACTIONS):
            raise Error(400, "请选择有效的可撤销权限")
        if scope in OWNER_SCOPES:
            require_owner(owner)
        path = self.path("issued", data["id"])
        with InstanceLock(self.base / "write.lock"):
            try:
                row = load_private(path)
            except FileNotFoundError:
                raise Error(404, "未找到本机手动签发的授权") from None
            if scope in protocol.MAINTENANCE_ACTIONS:
                row["maintenance_actions"] = [name for name in row.get("maintenance_actions", ()) if name != scope]
            elif scope in row["claims"]["scopes"]:
                row["revoked_scopes"] = sorted(set(row.get("revoked_scopes", ())) | {scope})
            else:
                raise Error(400, "此授权不包含所选权限")
            # An older release compares the whole record with the signed grant.
            # Force it to reject this grant rather than silently ignore scope revocations.
            row["claims"]["permission_revocation_record"] = True
            save_record(path, row)
        from .lifecycle import record
        record(self.folder, "permission-revoked", grant_id=data["id"], capability=scope)
        return issued_summary(row)

    def operate(self, data, *, owner=True):
        operation = data.get("operation")
        if operation == "revoke-permission" and set(data) == {"operation", "id", "capability"}:
            return self.revoke_permission(data, owner=owner)
        if operation == "list" and set(data) == {"operation"}:
            result = {"issued": [issued_summary(row) for row in self.records("issued")],
                      "imported": [summary(row["claims"]) for row in self.records("imported")]}
            row = self.automatic_record()
            enabled, admin_enabled = self.automatic_policy()
            if enabled and row and not row.get("revoked"):
                visible = (row.get("admin") if admin_enabled else None) or row.get("standing") or row
                result["issued"].append(issued_summary(visible) | {"automatic": True})
            return result
        if operation == "admin-file-issue" and set(data) - {"hours"} == {"operation", "audience", "scopes", "directory", "root"}:
            require_owner(owner)
            if data["root"] is None:
                raise Error(400, "管理员文件目录绑定无效")
            request = {key: data[key] for key in ("audience", "scopes", "directory")}
            request["hours"] = data.get("hours", 0)
            return self.issue(request | {"operation": "issue", "delegate": False, "ports": []},
                              owner=owner, admin_file_root=data["root"])
        if operation == "issue-restart" and set(data) == {"operation"}:
            require_owner(owner)
            from .updater import installation
            from .unattended.host_maintenance import restart_task_installed

            root, _ = installation()
            if not restart_task_installed(root):
                raise Error(503, "未安装 LBC 专用重启任务")
            config = self.device()
            key = asyncssh.import_private_key(config["ssh_host_private_key"])
            claims, code = protocol.issue(key, config["device_id"], protocol.key_text(key), "lbs",
                                          config["lbs_ssh_public_key"], [protocol.MAINTENANCE], [],
                                          int(time.time()) + 3600, delegate=True)
            row = {"claims": claims, "directory": None, "root": None, "maintenance_actions": ["restart-lbc"]}
            self.save("issued", claims["id"], row)
            return issued_summary(row) | {"code": code}
        if operation == "issue":
            return self.issue(data, owner=owner)
        if operation == "import" and set(data) == {"operation", "code"}:
            return self.import_code(data["code"])
        if operation == "revoke-delegated" and set(data) == {"operation", "code"}:
            return self.revoke_delegated(data["code"], owner=owner)
        if (operation in ("revoke", "remove", "admin-file-revoke") and set(data) == {"operation", "id"}
                or operation == "revoke" and set(data) == {"operation", "id", "terminate_sessions"}
                and type(data["terminate_sessions"]) is bool):
            admin_file = operation == "admin-file-revoke"
            if admin_file:
                require_owner(owner)
            group = "imported" if operation == "remove" else "issued"
            path = self.path(group, data["id"])
            self.base.mkdir(exist_ok=True)
            with InstanceLock(self.base / "write.lock"):
                if admin_file:
                    try:
                        selected = load_private(path)
                    except FileNotFoundError:
                        raise Error(404, "未找到管理员文件授权") from None
                    if not protocol.ADMIN_FILE_SCOPES.intersection(selected["claims"]["scopes"]):
                        raise Error(400, "指定 ID 不是管理员文件授权")
                row = self.automatic_record() if operation == "revoke" else None
                previous = (row.get("previous_claims") or {}) if row else {}
                standing = row.get("standing", {}).get("claims", {}) if row else {}
                automatic_admin = row.get("admin", {}).get("claims", {}) if row else {}
                if row and not row.get("revoked") and data["id"] in (
                        row["claims"]["id"], previous.get("id"), standing.get("id"), automatic_admin.get("id")):
                    if automatic_admin:
                        require_owner(owner)
                    row.pop("code", None)
                    row.pop("standing", None)
                    row.pop("admin", None)
                    row["revoked"] = True
                    save_record(self.base / "default-lbs.secret", row)
                else:
                    claim = load_private(path)["claims"] if group == "issued" and path.is_file() else None
                    if claim and OWNER_SCOPES.intersection(claim["scopes"]):
                        require_owner(owner)
                    if claim and data.get("terminate_sessions"):
                        if not claim["delegate"] or protocol.SSH_ADMIN not in claim["scopes"]:
                            raise Error(400, "此操作仅用于含管理员级 SSH 的 LBS 授权")
                        for marker in self.records("interrupted"):
                            if marker["expires"] <= time.time():
                                self.path("interrupted", marker["id"]).unlink(missing_ok=True)
                        save_record(self.path("interrupted", data["id"]),
                                    {"id": data["id"], "expires": claim["expires"] + 120})
                    path.unlink(missing_ok=True)
            return {"id": data["id"], "removed": True}
        raise Error(400, "授权操作无效")


def effective_lbs_permissions(folder):
    """Describe the node's local authorization without returning any grant or key."""
    from .execution_policy import load
    from .ssh_component import snapshot as ssh_status
    from .updater import installation, release_trust

    store = Store(folder)
    device = store.device()
    policy = load(folder)
    now = time.time()
    grants = list(store.records("issued"))
    automatic = store.automatic_record()
    _, admin_enabled = store.automatic_policy()
    if automatic and not automatic.get("revoked") and automatic.get("admin") and admin_enabled:
        grants.append(automatic["admin"])
        if automatic.get("peer_admin"):
            grants.append(automatic["peer_admin"])
    grants = [row for row in grants if (
        (claim := row["claims"])["delegate"] and claim["target"] == device["device_id"]
        and claim["audience_key"] == device["lbs_ssh_public_key"] and (claim["expires"] == 0 or claim["expires"] > now))]
    result = dict.fromkeys(protocol.PERMISSION_STATUS_FIELDS, "not_granted")
    ssh = [row for row in grants if protocol.SSH_ADMIN in row["claims"]["scopes"]
           and protocol.SSH_ADMIN not in row.get("revoked_scopes", ())]
    if ssh:
        active = {row["claims"]["id"] for row in ssh
                  if policy["allow_admin"] or row.get("lbs_admin_revision") == policy["revision"]}
        if not active:
            result["admin_ssh"] = "policy_disabled"
        else:
            worker = ssh_status(folder)
            if not worker["running"] or worker["state"] != "online":
                result["admin_ssh"] = "ssh_unavailable"
            else:
                from .admin_ssh_client import status as admin_worker_status

                if worker.get("administrator") is True or admin_worker_status() in active:
                    result["admin_ssh"] = "allowed"
                elif worker.get("administrator") is None:
                    result["admin_ssh"] = "unknown"
                else:
                    result["admin_ssh"] = "token_unavailable"
    if any(protocol.SSH_ADMIN_DELEGATE in row["claims"]["scopes"]
           and protocol.SSH_ADMIN_DELEGATE not in row.get("revoked_scopes", ()) for row in grants):
        result["admin_delegate"] = "allowed"
    actions = set().union(*(row.get("maintenance_actions", ()) for row in grants
                           if protocol.MAINTENANCE in row["claims"]["scopes"]))
    if actions:
        from .unattended.host_maintenance import restart_task_installed

        installed = None
        limited_restart = any(row["claims"]["scopes"] == [protocol.MAINTENANCE]
                              and "restart-lbc" in row.get("maintenance_actions", ()) for row in grants)
        if policy["allow_admin"] or limited_restart:
            try:
                installed, _ = installation()
            except Error:
                pass
        for action in actions.intersection(protocol.MAINTENANCE_ACTIONS):
            if action == "restart-lbc" and limited_restart and (
                    not policy["allow_admin"] or installed and restart_task_installed(installed)):
                result[action] = "allowed" if installed and restart_task_installed(installed) else "component_missing"
            elif not policy["allow_admin"]:
                result[action] = "policy_disabled"
            elif installed is None:
                result[action] = "component_missing"
            elif action == "apply-approved-update":
                try:
                    result[action] = "allowed" if release_trust(installed) else "release_key_missing"
                except (Error, OSError, ValueError):
                    result[action] = "unknown"
            elif ((installed / "bin" / "maintenance-tasks.marker").is_file()
                  or (action == "restart-lbc" and restart_task_installed(installed))):
                result[action] = "allowed"
            else:
                result[action] = "component_missing"
    return result


class LocalAdvertisement:
    def __init__(self, folder, name, port, token, ttl):
        self.path = Path(folder) / f"{name}-authorization.secret"
        self.token = token
        save_record(self.path, {"port": port, "token": token, "expires": time.time() + (ttl or 365 * 86400)})

    def close(self):
        try:
            if load_private(self.path).get("token") == self.token:
                self.path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


def advertise_local(folder, name, port, token, ttl):
    return LocalAdvertisement(folder, name, port, token, ttl)


def issued_summary(record):
    result = summary(record["claims"])
    if "maintenance_actions" in record:
        result["maintenance_actions"] = record["maintenance_actions"]
    if "revoked_scopes" in record:
        result["revoked_scopes"] = record["revoked_scopes"]
        result["scopes"] = [scope for scope in result["scopes"] if scope not in record["revoked_scopes"]]
    return result


def summary(claims, parent=None):
    result = {key: claims[key] for key in ("id", "target", "audience", "scopes", "ports", "expires", "delegate")}
    result["expired"] = claims["expires"] != 0 and claims["expires"] <= time.time()
    if parent:
        result["parent"] = parent["id"]
    return result
