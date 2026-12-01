import ctypes,json,time,os
import pytest
from ctypes import wintypes as wt
from lbc.local_runtime import _read_json
from lbc.local_web import WebClient,web_status
from test_watchdog import monitored,wait_until

@pytest.mark.parametrize('fault', ['crash', 'hang'])
def test_main_guardian_recovers_via_separate_lifeline(monitored, fault):
 folder,root,client=monitored;old=web_status(folder)
 life=_read_json(folder/'lifeline-status.json');guard=_read_json(folder/'watch-status.json')
 assert life['pid']!=guard['worker_pid'] and life['guardian_pid'] not in (None,life['pid'],guard['worker_pid'])
 k=ctypes.WinDLL('kernel32',use_last_error=True);k.OpenProcess.argtypes=[wt.DWORD,wt.BOOL,wt.DWORD];k.OpenProcess.restype=wt.HANDLE;k.TerminateProcess.argtypes=[wt.HANDLE,wt.UINT];k.CloseHandle.argtypes=[wt.HANDLE]
 handle=k.OpenProcess(0x0801,False,life['guardian_pid']);assert handle
 start=time.monotonic()
 try:
  if fault=='crash':assert k.TerminateProcess(handle,93)
  else:
   nt=ctypes.WinDLL('ntdll')
   nt.NtSuspendProcess.argtypes=[wt.HANDLE];nt.NtSuspendProcess.restype=ctypes.c_long
   assert nt.NtSuspendProcess(handle)==0
 finally:k.CloseHandle(handle)
 new=wait_until(lambda:(lambda v:v if v.get('web_running') and v.get('instance_id')!=old['instance_id'] else None)(web_status(folder)),timeout=55 if fault=='hang' else 10)
 assert new['port']==old['port'] and root.poll() is None
 assert WebClient(folder).call('/api/status')['core_recovery']['running']
 assert _read_json(folder/'lifeline-status.json')['generation']==life['generation']
 result={'fault':'main-guardian-'+fault,'recovery_ms':round((time.monotonic()-start)*1000,2),'same_port':True,'scope':'isolated state only; no enrolled identity'}
 (folder.parent/'guardian-recovery-result.json').write_text(json.dumps(result));print(json.dumps(result))

def test_lifeline_handover_matches_only_current_generation(monitored):
 folder,root,client=monitored
 handover = folder / 'lifeline-handover.json'
 initial = _read_json(folder / 'lifeline-status.json')['generation']
 for request in ('{incomplete', json.dumps({'generation': '0' * 32})):
  handover.write_text(request, encoding='utf-8')
  time.sleep(.3)
  assert root.poll() is None and WebClient(folder).call('/api/status')['watchdog']['running']
  assert _read_json(folder / 'lifeline-status.json')['generation'] == initial
