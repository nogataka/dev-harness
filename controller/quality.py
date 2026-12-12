"""Evidence-bound review and acceptance checks. No automatic merge."""
import hashlib,json,os,signal,subprocess,time
from pathlib import Path

def digest(data): return hashlib.sha256(data).hexdigest()
def fingerprint(repo):
    # Include tracked changes and nonignored untracked files; exclude harness run artifacts.
    names=subprocess.check_output(['git','ls-files','-z','--cached','--others','--exclude-standard'],cwd=repo).split(b'\0')
    h=hashlib.sha256()
    for raw in sorted(set(names)-{b''}):
        if raw.startswith(b'.harness/runs/'): continue
        p=repo/os.fsdecode(raw); h.update(raw+b'\0')
        if p.is_symlink(): h.update(b'L'+os.fsencode(os.readlink(p)))
        elif p.is_file(): h.update(b'F'+p.read_bytes()+str(p.stat().st_mode).encode())
        elif p.exists(): raise ValueError('Unsupported repository entry: '+str(p))
        else: h.update(b'M')
        h.update(b'\0')
    return h.hexdigest()

def execute(argv,repo,log,timeout):
    if timeout<=0:return 124
    with open(log,'wb') as f:
        try: p=subprocess.Popen(argv,cwd=repo,stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
        except OSError:return 127
        try:return p.wait(timeout=timeout)
        except (subprocess.TimeoutExpired,KeyboardInterrupt):
            try: os.killpg(p.pid,signal.SIGKILL)
            except ProcessLookupError: pass
            p.wait();return 124

def review_result(path,acceptance):
    # Prefer Claude's schema-constrained structured output, while retaining
    # compatibility with the older JSON-in-result envelope.
    obj=json.loads(Path(path).read_text())
    if isinstance(obj,dict) and isinstance(obj.get('structured_output'),dict):
        obj=obj['structured_output']
    elif isinstance(obj,dict) and isinstance(obj.get('result'),str):
        obj=json.loads(obj['result'])
    if not isinstance(obj,dict): return False
    if obj.get('verdict')!='PASS' or obj.get('findings')!=[]:return False
    rows=obj.get('acceptance',[])
    return isinstance(rows,list) and all(isinstance(r,dict) for r in rows) and len(rows)==len(acceptance) and sorted(r.get('criterion','') for r in rows)==sorted(acceptance) and all(r.get('status')=='PASS' and isinstance(r.get('evidence'),str) and r['evidence'].strip() for r in rows)
