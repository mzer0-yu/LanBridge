"""Bounded lifecycle diagnostics: fixed metadata, never commands or credentials."""
import json,os,re,time
from pathlib import Path

def record(folder,event,**fields):
    allowed={'pid','worker_pid','exit_code','duration_ms','generation','reason','recoveries','grant_id','action','caller_id','caller_fingerprint','target_id','service','session_id','job_id','status'}
    data={'time':time.time(),'event':event,'pid':os.getpid()}
    data.update({k:v for k,v in fields.items() if k in allowed and type(v) in (str,int,float,bool,type(None))})
    request_id = fields.get('request_id')
    if isinstance(request_id, str) and re.fullmatch(r'[a-f0-9]{32}', request_id):
        data['request_id'] = request_id
    try:
        from .local_runtime import _plain_path
        path=_plain_path(Path(folder)/'lifecycle.jsonl')
        if path.exists() and path.stat().st_size>=65536:
            old=_plain_path(path.with_suffix('.previous.jsonl'));os.replace(path,old)
        with path.open('a',encoding='utf-8') as out:out.write(json.dumps(data,ensure_ascii=False,allow_nan=False)+'\n')
    except (OSError,ValueError):pass
