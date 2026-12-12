import argparse,json,subprocess,time,uuid,sys,shutil
import math
from pathlib import Path
from quality import fingerprint, review_result, digest
from verification import impact_report, replay_acceptance, verification_baseline, VerificationError
from managed_policy import load_enforced_policy, check_core, ManagedPolicyError
from log_redaction import run_redacted
ROOT=Path(__file__).resolve().parents[1]
def read(p): return json.loads(p.read_text())
def validate_task(task):
 if not isinstance(task,dict): return 'Task must be a JSON object'
 if not isinstance(task.get('id'),str) or not task['id'].strip(): return 'Task id must be a non-empty string'
 kind=task.get('type')
 if kind not in ['feature','bugfix','refactor','investigation']: return 'Unsupported task type'
 if not isinstance(task.get('goal'),str) or not task['goal'].strip(): return 'Task goal must be a non-empty string'
 acceptance=task.get('acceptance')
 if not isinstance(acceptance,list) or not acceptance or not all(isinstance(x,str) and x.strip() for x in acceptance): return 'Acceptance must contain non-empty strings'
 if len(set(acceptance))!=len(acceptance): return 'Acceptance criteria must be unique'
 if 'requires_approval' in task and not isinstance(task['requires_approval'],bool): return 'requires_approval must be a boolean'
 attempts=task.get('max_attempts',3)
 if isinstance(attempts,bool) or not isinstance(attempts,int) or not 1<=attempts<=3: return 'Invalid attempt budget'
 return None
def task_contract(task):
 keys=('id','type','goal','acceptance','requires_approval','max_attempts')
 result={key:task[key] for key in keys if key in task}
 result.setdefault('requires_approval',True)
 return result
def semantic_task_digest(task):
 return digest(json.dumps({key:task[key] for key in ('id','type','goal','acceptance')},sort_keys=True,separators=(',',':')).encode())
def task_approval_digest(task):
 return digest(json.dumps({'requires_approval':task.get('requires_approval',True),'max_attempts':task.get('max_attempts',3)},sort_keys=True,separators=(',',':')).encode())
def finite_number(value):
 try:return math.isfinite(value)
 except (OverflowError,TypeError,ValueError):return False
def usage_record(log_path,call_name,model=None,expected_model=None):
 record={'call':call_name,'model':model or 'CLI default','expected_model':expected_model,'observed_models':[],'model_verified':False,'model_mismatch':False,'cost_usd':None,'usage_status':'unavailable','tokens':{}}
 try:
  payload=json.loads(Path(log_path).read_text())
  if not isinstance(payload,dict):return record
  models=payload.get('modelUsage')
  cost=payload.get('total_cost_usd')
  if cost is None:
   if isinstance(models,dict):
    values=[row.get('costUSD') for row in models.values() if isinstance(row,dict) and isinstance(row.get('costUSD'),(int,float)) and not isinstance(row.get('costUSD'),bool) and finite_number(row.get('costUSD'))]
    if values:cost=sum(values)
  if isinstance(cost,(int,float)) and not isinstance(cost,bool) and finite_number(cost) and cost>=0:record['cost_usd']=cost
  usage=payload.get('usage')
  if isinstance(models,dict):record['observed_models']=sorted(k for k,v in models.items() if isinstance(k,str) and isinstance(v,dict))
  elif isinstance(payload.get('model'),str):record['observed_models']=[payload['model']]
  if expected_model and record['observed_models']:
   normalized=expected_model.casefold()
   record['model_verified']=all(normalized in observed.casefold() for observed in record['observed_models'])
   record['model_mismatch']=not record['model_verified']
  if isinstance(usage,dict):
   for key in ('input_tokens','output_tokens','cache_creation_input_tokens','cache_read_input_tokens'):
    value=usage.get(key)
    if isinstance(value,int) and not isinstance(value,bool) and value>=0:record['tokens'][key]=value
  if record['cost_usd'] is not None or record['tokens'] or record['observed_models']:record['usage_status']='reported'
 except (OSError,ValueError,TypeError):pass
 return record
def main():
 p=argparse.ArgumentParser();p.add_argument('action',choices=['init','run','resume']);p.add_argument('task',nargs='?');a=p.parse_args();repo=Path.cwd();h=repo/'.harness'
 if a.action=='init':
  h.mkdir(exist_ok=True);(h/'tasks').mkdir(exist_ok=True)
  for name,data in [('config.json',{'version':'0.1.0','max_wall_seconds':1800,'commands':{}}),('tasks/example.json',{'id':'EX-1','type':'feature','goal':'Describe change','acceptance':['AC-1: describe expected behavior'],'requires_approval':True})]:
   f=h/name
   if not f.exists(): f.write_text(json.dumps(data,indent=2))
  print('Configure commands and approval before use.');return 0
 start=time.monotonic()
 if a.action=='run':
  run=h/'runs'/uuid.uuid4().hex;run.mkdir(parents=True,exist_ok=True);state={'run_id':run.name}
  def save_early(phase,**kw):
   state.update(kw,phase=phase);(run/'state.json').write_text(json.dumps(state,indent=2))
  def early_block(reason):
   save_early('BLOCKED',reason=reason);(run/'controller.log').write_text(reason+'\n');print(f'{reason} (run: {run.name})');return 1
  task_bytes=None
  try:
   task_path=Path(a.task) if a.task else None
   task_bytes=task_path.read_bytes() if task_path else None
   task=json.loads(task_bytes) if task_bytes is not None else None
  except (OSError,ValueError,UnicodeError) as e: return early_block(f'Invalid task input: {e}')
  error=validate_task(task)
  if error: return early_block(error)
  state.update(task_id=task['id'],semantic_task_digest=semantic_task_digest(task),approval_digest=task_approval_digest(task));(run/'task.json').write_bytes(task_bytes)
  sidecar_digest=None
  safe_link_id=isinstance(task['id'],str) and task['id'] not in ('.','..') and all(c.isalnum() or c in '._-' for c in task['id']) and not task['id'].startswith('.')
  sidecar_root=h/'kit'/'task-links'
  sidecar_path=sidecar_root/f"{task['id']}.json" if safe_link_id else None
  if (h/'kit').is_symlink() or sidecar_root.is_symlink():return early_block('Task-link directory cannot be a symbolic link')
  if sidecar_path is not None and (sidecar_path.exists() or sidecar_path.is_symlink()):
   try:
    if sidecar_path.is_symlink():raise ValueError('task sidecar source cannot be a symbolic link')
    resolved_sidecar=sidecar_path.resolve()
    if sidecar_root.resolve() not in resolved_sidecar.parents:raise ValueError('task sidecar source is outside the trusted task-link directory')
    sidecar_bytes=sidecar_path.read_bytes();sidecar=json.loads(sidecar_bytes)
    if sidecar.get('schema_version')!='1.0' or sidecar.get('task_id')!=task['id'] or sidecar.get('contract_sha256')!=semantic_task_digest(task):raise ValueError('task sidecar does not match the immutable task semantics')
    if any(not isinstance(sidecar.get(k),str) or not sidecar[k].strip() for k in ('spec_id','spec_version')) or any(not isinstance(sidecar.get(k),str) or len(sidecar[k])!=64 or any(c not in '0123456789abcdef' for c in sidecar[k]) for k in ('spec_sha256','contract_sha256')):raise ValueError('task sidecar spec identity or hash is invalid')
    amap=sidecar.get('acceptance_map');signatures=sidecar.get('ac_signatures')
    if not isinstance(amap,dict) or set(amap)!=set(task['acceptance']) or not isinstance(signatures,dict) or set(signatures)!=set(amap.values()) or len(set(amap.values()))!=len(amap):raise ValueError('task sidecar acceptance mapping is incomplete or ambiguous')
    if any(not isinstance(v,str) or not v.strip() for v in amap.values()) or any(not isinstance(v,str) or len(v)!=64 or any(c not in '0123456789abcdef' for c in v) for v in signatures.values()):raise ValueError('task sidecar signature is invalid')
    (run/'task-link.json').write_bytes(sidecar_bytes);sidecar_digest=digest(sidecar_bytes)
   except (OSError,ValueError,TypeError) as e:return early_block(f'Invalid task sidecar: {e}')
  state.update(task_link_digest=sidecar_digest)
 else: task=None
 try:
  cfg=read(h/'config.json');policy=read(ROOT/'policies/quality.json')
 except (OSError,ValueError,UnicodeError) as e:
  if a.action=='run': return early_block(f'Invalid or missing configuration: {e}')
  print(f'Invalid or missing configuration: {e}');return 1
 config_digest=digest((h/'config.json').read_bytes())
 strict=cfg.get('verification') is not None
 if a.action=='resume':
  if not a.task or len(a.task)!=32 or any(c not in '0123456789abcdef' for c in a.task): return 1
  run=h/'runs'/a.task;state=read(run/'state.json');task=read(run/'task.json')
  sidecar=run/'task-link.json'
  actual_sidecar=digest(sidecar.read_bytes()) if sidecar.is_file() else None
  legacy_checkpoint=(state.get('phase')=='AWAITING_REVIEW' and 'approval_digest' not in state and 'semantic_task_digest' not in state and 'task_link_digest' not in state and 'managed_policy_digest' not in state and 'operator_digest' not in state and 'verification_baseline' not in state and 'baseline_digest' not in state and 'verification_paths_by_criterion' not in state and 'verification_coverage' not in state and 'replay' not in state and 'impact' not in state and cfg.get('verification') is None and not sidecar.exists())
  raw_inputs_match=state.get('run_id')==run.name and state.get('task_id')==task.get('id') and state.get('base_commit')==subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip() and state.get('fingerprint')==fingerprint(repo) and state.get('config_digest')==config_digest and state.get('task_digest')==digest((run/'task.json').read_bytes())
  derived_match=state.get('task_link_digest')==actual_sidecar and state.get('approval_digest')==task_approval_digest(task) and state.get('semantic_task_digest')==semantic_task_digest(task)
  if state.get('phase') not in ['AWAITING_REVIEW','AWAITING_VERIFICATION'] or not raw_inputs_match or not (derived_match or legacy_checkpoint): print('Resume refused: state or inputs changed');return 1
  if legacy_checkpoint:
   state.update(task_link_digest=actual_sidecar,approval_digest=task_approval_digest(task),semantic_task_digest=semantic_task_digest(task))
 else:
  if a.action!='run': print('Task argument required');return 1
  state.update(task_id=task['id'],run_id=run.name)
 if a.action!='resume':state.setdefault('config_digest',config_digest)
 def save(phase,**kw):
  state.update(kw,phase=phase);tmp=run/'state.tmp';tmp.write_text(json.dumps(state,indent=2));tmp.replace(run/'state.json')
 def block(reason): save('BLOCKED',reason=reason);(run/'controller.log').write_text(reason+'\n');print(f'{reason} (run: {run.name})');return 1
 try:
  enforced_policy=load_enforced_policy(repo)
  managed_constraints=check_core(enforced_policy,task,cfg,policy['required_gates'])
 except ManagedPolicyError as e:return block(f'Managed policy denied Core run: {e}')
 required=managed_constraints['required_gates']
 cfg['max_wall_seconds']=managed_constraints['max_wall_seconds']
 managed_policy_digest=managed_constraints['policy_digest']
 if a.action=='resume' and state.get('managed_policy_digest')!=managed_policy_digest:return block('Managed policy changed since the saved run')
 if a.action=='resume':state['managed_policy_digest']=managed_policy_digest
 usage_events=state.get('usage',[])
 def execute(args,name,limit):
  remaining=cfg['max_wall_seconds']-(time.monotonic()-start)
  if remaining<=0:return 124
  try:rc=run_redacted(args,repo,run/(name+'.log'),min(limit,remaining)).returncode
  except OSError:rc=127
  if cfg.get('capture_usage',False) and args and Path(args[0]).name=='claude':
   model=args[args.index('--model')+1] if '--model' in args and args.index('--model')+1<len(args) else None
   usage=usage_record(run/(name+'.log'),name,model,cfg.get('expected_model') if cfg.get('require_fixed_model') else None)
   usage_events.append(usage)
   save(state.get('phase','RUNNING'),usage=usage_events)
   if cfg.get('require_fixed_model') and (not usage['model_verified'] or usage['model_mismatch']):return block('Requested model does not match the model reported by Claude CLI')
  return rc
 def portable_replay(result):
  result=dict(result);rows=[]
  for item in result.get('results',[]):
   row=dict(item);raw_path=Path(row.get('log',''));path=(raw_path if raw_path.is_absolute() else run/raw_path).resolve()
   try:
    relative=path.relative_to(run.resolve())
    actual_digest=digest(path.read_bytes())
    if row.get('log_sha256') not in (None,actual_digest):raise ValueError('replay log digest mismatch')
    row['log']=relative.as_posix();row['log_sha256']=actual_digest
   except (OSError,ValueError):
    row['log_sha256']=None
    result['passed']=False
    result.setdefault('blockers',[]).append('replay log is missing or outside the run directory')
   rows.append(row)
  result['results']=rows
  return result
 def review():
  if digest((h/'config.json').read_bytes())!=config_digest:return block('Configuration or operator commands changed before review')
  before=fingerprint(repo);save('AWAITING_REVIEW',fingerprint=before,config_digest=digest((h/'config.json').read_bytes()),task_digest=digest((run/'task.json').read_bytes()),task_link_digest=state.get('task_link_digest'),approval_digest=task_approval_digest(task),semantic_task_digest=semantic_task_digest(task))
  if not cfg.get('auto_review',False) and not strict: print(run);return 0
  if not cfg.get('auto_review',False):return block('Strict verification requires auto_review=true')
  reviewer_specs=[('review','Independently review implementation and acceptance evidence.'),('counterexample','Adversarially seek concrete counterexamples that disprove each acceptance criterion; return every plausible counterexample as a finding.')]
  for name,instruction in reviewer_specs if strict else reviewer_specs[:1]:
   verified_context={'run_directory':run.relative_to(repo).as_posix(),'gates':state.get('gates',[]),'acceptance_replay':state.get('replay') if strict else None,'impact_coverage':state.get('impact') if strict else None,'fingerprint_semantics':{'verification_baseline':'per-path SHA-256 snapshot digest over path, regular-file bytes, and mode captured pre-worker','acceptance_replay_snapshot_manifest':'per-path raw file-content SHA-256 plus mode; this is not a Git blob OID','committed_tree':'Kit independently compares committed blob bytes and executable mode to the replay manifest'}}
   prompt=instruction+' Inspect repository and tests using read-only tools only. Do not modify files or run mutating commands. Findings must contain only unresolved defects, concrete counterexamples, or missing required proof; informational observations belong in each criterion evidence. The following controller evidence records configured command exits, per-criterion replay logs/hashes and impact coverage; treat it as a starting evidence index and inspect underlying paths as needed: '+json.dumps(verified_context)+' Return only JSON with verdict PASS or FAIL, findings array, and acceptance array of objects criterion (exact text), status PASS or FAIL, evidence (file and test references). Task contract: '+json.dumps(task_contract(task))
   review_schema=json.dumps({'type':'object','additionalProperties':False,'required':['verdict','findings','acceptance'],'properties':{'verdict':{'type':'string','enum':['PASS','FAIL']},'findings':{'type':'array','items':{'type':'string'}},'acceptance':{'type':'array','items':{'type':'object','additionalProperties':False,'required':['criterion','status','evidence'],'properties':{'criterion':{'type':'string'},'status':{'type':'string','enum':['PASS','FAIL']},'evidence':{'type':'string'}}}}}})
   args=['claude','-p',prompt,'--output-format','json','--json-schema',review_schema,'--tools','Read,Grep,Glob','--permission-mode','dontAsk']
   model=cfg.get('counterexample_model') if name=='counterexample' else cfg.get('review_model')
   if model:args+=['--model',model]
   rc=execute(args,name,600)
   if state.get('phase')=='BLOCKED':return 1
   if digest((h/'config.json').read_bytes())!=config_digest:return block('Configuration or operator commands changed during review')
   if fingerprint(repo)!=before:return block('Repository changed during review')
   try: passed=rc==0 and review_result(run/(name+'.log'),task['acceptance'])
   except (ValueError,KeyError,TypeError):passed=False
   if not passed:
    if name=='counterexample':return block('counterexample failed, incomplete, or reported findings')
    reason=f'{name} failed or incomplete';save('AWAITING_REVIEW',reason=reason);(run/'controller.log').write_text(reason+'\n');print(f'{reason} (run: {run.name})');return 1
  save('AWAITING_CI',reason='AI review passed; independent human/CI evidence still required');print(run);return 0
 if a.action!='resume': save('NEW')
 if task['type']=='investigation':return block('Investigation is read-only; use the investigator agent')
 if task.get('requires_approval',True):return block('Approval required; maintainer must update contract')
 if cfg.get('version')!='0.1.0' or not isinstance(cfg.get('max_wall_seconds'),(int,float)) or isinstance(cfg.get('max_wall_seconds'),bool) or not finite_number(cfg['max_wall_seconds']) or not 0<cfg['max_wall_seconds']<=7200:return block('Invalid configuration')
 verification_cfg=cfg.get('verification')
 config_digest=digest((h/'config.json').read_bytes())
 if strict:
  if not isinstance(verification_cfg,dict):return block('Invalid verification configuration')
  replay_commands=verification_cfg.get('commands');criteria=task['acceptance']
  if not isinstance(replay_commands,dict) or set(replay_commands)!=set(criteria):return block('Verification commands must cover each acceptance criterion exactly')
  if any(not isinstance(argv,list) or not argv or not all(isinstance(arg,str) and arg and '\0' not in arg for arg in argv) for argv in replay_commands.values()):return block('Invalid trusted acceptance command (argv array required)')
  paths_by_criterion=verification_cfg.get('paths_by_criterion',{})
  if not isinstance(paths_by_criterion,dict) or set(paths_by_criterion)-set(criteria):return block('Invalid verification path mapping')
  coverage=verification_cfg.get('coverage')
  if not isinstance(coverage,dict):return block('Strict verification requires an explicit impact coverage mapping')
  operator_digest=digest(json.dumps({'commands':replay_commands,'paths_by_criterion':paths_by_criterion,'coverage':coverage},sort_keys=True,separators=(',',':')).encode())
  if a.action=='resume' and state.get('operator_digest')!=operator_digest:return block('Pinned operator commands changed since the saved run')
  if not cfg.get('auto_review',False):return block('Strict verification requires auto_review=true')
 commands=cfg.get('commands',{})
 if cfg.get('require_fixed_model'):
  expected_model=cfg.get('expected_model')
  if not cfg.get('capture_usage') or not isinstance(expected_model,str) or not expected_model.strip() or cfg.get('worker_model')!=expected_model:return block('Fixed-model mode requires usage capture and an explicit matching worker_model')
  if cfg.get('auto_review') and cfg.get('review_model')!=expected_model:return block('Fixed-model mode requires an explicit matching review_model')
  if strict and cfg.get('counterexample_model')!=expected_model:return block('Fixed-model mode requires an explicit matching counterexample_model')
 if any(not isinstance(commands.get(k),list) or not commands[k] or not all(isinstance(v,str) for v in commands[k]) for k in required):return block('Missing trusted gate commands (argv arrays)')
 if not shutil.which('claude'):return block('Claude CLI not installed')
 if subprocess.run(['git','rev-parse','--is-inside-work-tree'],capture_output=True).returncode:return block('Git repository required')
 if a.action=='resume':
  if strict:
   if digest((h/'config.json').read_bytes())!=config_digest:return block('Configuration or operator commands changed during resume')
   resume_base=state['base_commit'];before=fingerprint(repo)
   results=[]
   for gate in required:
    name='resume-'+gate;results.append({'gate':gate,'exit':execute(commands[gate],name,300),'log':name+'.log'})
   if digest((h/'config.json').read_bytes())!=config_digest:return block('Configuration or operator commands changed during resume')
   if fingerprint(repo)!=before:return block('Resume gates changed repository content')
   if not all(row['exit']==0 for row in results):return block('Resume quality gate failed')
   try:
    baseline=state.get('verification_baseline')
    if not isinstance(baseline,dict) or state.get('baseline_digest')!=digest(json.dumps(baseline,sort_keys=True,separators=(',',':')).encode()):return block('Saved strict verification baseline is missing or corrupt')
    impact=impact_report(repo,resume_base,coverage,baseline=baseline)
    remaining=cfg['max_wall_seconds']-(time.monotonic()-start)
    replay=portable_replay(replay_acceptance(repo,resume_base,task['acceptance'],replay_commands,paths_by_criterion=paths_by_criterion,log_dir=run/'acceptance-resume',timeout=min(300,remaining)))
   except (OSError,ValueError,KeyError,TypeError,VerificationError) as e:return block(f'Resume impact/replay failed: {e}')
   save('VERIFYING',gates=results,impact=impact,replay=replay,operator_digest=operator_digest)
   if digest((h/'config.json').read_bytes())!=config_digest:return block('Configuration changed during resume verification')
   if not impact.get('complete'):return block('Resume impact coverage incomplete')
   if not replay.get('passed'):return block('Resume acceptance replay failed: '+'; '.join(replay.get('blockers',[])))
  return review()
 if subprocess.check_output(['git','status','--porcelain','--untracked-files=no']).strip():return block('Start from clean tracked working tree')
 base=subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()
 baseline=verification_baseline(repo) if strict else None
 save('PLANNED',base_commit=base,config_digest=config_digest,operator_digest=operator_digest if strict else None,managed_policy_digest=managed_policy_digest,verification_baseline=baseline,baseline_digest=digest(json.dumps(baseline,sort_keys=True,separators=(',',':')).encode()) if strict else None,verification_paths_by_criterion=paths_by_criterion if strict else None,verification_coverage=coverage if strict else None)
 feedback='';attempts=task.get('max_attempts',3)
 if not isinstance(attempts,int) or not 1<=attempts<=3:return block('Invalid attempt budget')
 for i in range(1,attempts+1):
  save('IMPLEMENTING',attempt=i);prompt=(ROOT/f"skills/run/playbooks/{task['type']}.md").read_text()+'\n'+(ROOT/'principles/core.md').read_text()+'\n'+json.dumps(task_contract(task))+feedback
  args=['claude','-p',prompt]
  if cfg.get('capture_usage',False):args+=['--output-format','json']
  if cfg.get('worker_model'):args+=['--model',cfg['worker_model']]
  rc=execute(args,f'agent-{i}',900)
  if state.get('phase')=='BLOCKED':return 1
  if rc:return block(f'Agent exit {rc}')
  if digest((h/'config.json').read_bytes())!=config_digest:return block('Configuration or operator commands changed during implementation')
  save('VERIFYING');results=[];gate_fingerprint=fingerprint(repo)
  for k in required:
   name=f'{i}-{k}';results.append({'gate':k,'exit':execute(commands[k],name,300),'log':name+'.log'})
  save('VERIFYING',gates=results)
  if fingerprint(repo)!=gate_fingerprint:return block('Gate commands changed repository content')
  if digest((h/'config.json').read_bytes())!=config_digest:return block('Configuration or operator commands changed during gates')
  if all(x['exit']==0 for x in results):
   if strict:
    try:
     impact=impact_report(repo,base,coverage,baseline=baseline)
     remaining=cfg['max_wall_seconds']-(time.monotonic()-start)
     replay=portable_replay(replay_acceptance(repo,base,task['acceptance'],replay_commands,paths_by_criterion=paths_by_criterion,log_dir=run/'acceptance',timeout=min(300,remaining)))
    except (OSError,ValueError,KeyError,TypeError,VerificationError) as e:
     return block(f'Impact/replay verification failed: {e}')
    save('VERIFYING',gates=results,impact=impact,replay=replay,operator_digest=operator_digest)
    if digest((h/'config.json').read_bytes())!=config_digest:return block('Configuration changed during verification')
    if not impact.get('complete'):return block('Impact coverage incomplete')
    if not replay.get('passed'):return block('Acceptance replay failed: '+'; '.join(replay.get('blockers',[])))
   return review()
  feedback='\nFix failed gates; logs in '+str(run)+json.dumps(results)
 return block('Retry budget exhausted')
if __name__=='__main__':sys.exit(main())
