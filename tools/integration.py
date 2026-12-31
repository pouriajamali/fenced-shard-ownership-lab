"""Run the bounded fault demo and independent SQL-history oracle.

Windows uses an EXISTING Ubuntu-24.04 WSL instance for Linux services.
The CLI itself executes natively on the calling OS. No package or OS install.
"""
import argparse,concurrent.futures,json,os,platform,re,secrets,subprocess,sys,time
from pathlib import Path
from bounded_fixture import NATIVE_RUNTIME_PROFILE, canonical, kernel_limits
from profile_limits import native_runtime, validate_resource_counters
from check_etcd_fixture import FIELDS, reference
from receipt_oracle import ReceiptOracleError, decode_json, validate_history, validate_receipt

def linux_path(path):
    path=Path(path).resolve()
    if os.name!='nt':return str(path)
    if len(path.drive)!=2 or path.drive[1]!=':':raise ValueError('Local drive required for WSL fixture')
    return '/mnt/'+path.drive[0].lower()+'/'+path.as_posix()[3:]

def atomic(path,data):
    temp=path.with_suffix('.partial');temp.write_text(json.dumps(data)+'\n',encoding='utf-8');os.replace(temp,path)

def require(condition,message='Validation failed'):
    if not condition:raise ValueError(message)

def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--fixtures',type=Path,required=True);parser.add_argument('--out',type=Path,required=True);parser.add_argument('--cli',type=Path,required=True);parser.add_argument('--dotnet',type=Path);parser.add_argument('--service-unit');parser.add_argument('--runtime-profile',choices=[NATIVE_RUNTIME_PROFILE])
    parser.add_argument('--quorum-recovery-race', action='store_true',
                        help='Add the simultaneous stale/current write case after majority recovery')
    a=parser.parse_args()
    require(not a.runtime_profile or (os.name!='nt' and sys.platform=='linux'),'NATIVE_RUNTIME_LINUX_ONLY')
    native_caps=None
    if os.name!='nt':native_caps=native_runtime(a.runtime_profile) if a.runtime_profile else kernel_limits()
    fixture_reference=reference();canonical(a.fixtures.absolute())
    expected_fixture={key:fixture_reference[key] for key in FIELDS}
    windows_budget=None;unit_token=None;terminal=None
    if os.name=='nt':
        from profile_limits import windows
        windows_budget=windows()
        require(a.service_unit and re.fullmatch(r'ownership(?:06|lab)-[a-z0-9-]{8,100}',a.service_unit),'Fresh owned service unit required')
        require(not os.environ.get('OWNERSHIP_SERVICE_UNIT') or a.service_unit==os.environ['OWNERSHIP_SERVICE_UNIT'],'Own controller service unit mismatch')
        unit_token=os.environ.get('OWNERSHIP_PROFILE_TOKEN') or secrets.token_hex(32)
        require(re.fullmatch(r'[0-9a-f]{64}',unit_token),'Own profile token framing')
    out=canonical(a.out.absolute(),exists=False);out.mkdir(parents=True,exist_ok=False);hostdir=out/'host'
    hostscript=Path(__file__).with_name('linux_host.py').resolve()
    hostargs=['python3',linux_path(hostscript),'--fixtures',linux_path(a.fixtures),'--out',linux_path(hostdir)]
    if os.name=='nt':
        terminal=Path(os.environ.get('OWNERSHIP_NATIVE_TERMINAL',str(out.parent/(out.name+'-native-terminal.json')))).absolute()
        canonical(terminal,exists=False);require(terminal.parent==out.parent,'Own native terminal containment')
        if terminal.exists():
            previous=json.loads(terminal.read_bytes());require(previous.get('unit')==a.service_unit and previous.get('token')==unit_token and previous.get('terminal') is True,'Own controller prestart state')
        atomic(terminal,{'unit':a.service_unit,'token':unit_token,'terminal':False,'populated':None,'targetStarted':False})
        hostentry=Path(__file__).with_name('wsl_host_entry.py').resolve()
        hostargs=['wsl','-d','Ubuntu-24.04','--','/usr/bin/python3','-I','-B',linux_path(hostentry),'--unit',a.service_unit,'--token',unit_token,'--terminal',linux_path(terminal),'--fixtures',linux_path(a.fixtures),'--out',linux_path(hostdir)]
    if a.runtime_profile:hostargs+=['--runtime-profile',a.runtime_profile]
    hostlog=(out/'host-console.log').open('wb')
    try:host=subprocess.Popen(hostargs,stdout=hostlog,stderr=subprocess.STDOUT)
    except BaseException:
        if terminal is not None:atomic(terminal,{'unit':a.service_unit,'token':unit_token,'terminal':True,'populated':0,'targetStarted':False,'reason':'WINDOWS_WSL_CLIENT_NOT_CREATED'})
        hostlog.close();raise
    own_children=[];history=[];checks=[];expected={};planned_receipts={};original_sql_texts={};counter=0;started=time.monotonic();configuration=None;receipt=None
    cli=([str(a.dotnet.resolve())] if a.dotnet else [])+[str(a.cli.resolve())]
    def wait_file(path,timeout=120):
        until=time.monotonic()+timeout
        while time.monotonic()<until:
            if path.exists():return
            if (hostdir/'host-error.json').exists():raise RuntimeError('Owned host failed; inspect sanitized host-error.json')
            if host.poll() is not None:raise RuntimeError('Owned Linux host exited before requested fixture result')
            time.sleep(.025)
        raise TimeoutError('Bounded fixture wait: '+path.name)
    def env(extra=None):
        values=os.environ.copy()
        values.pop('OWNERSHIP_LAB_SHARED_RELEASE', None)
        values['OWNERSHIP_LAB_DB']=configuration['connection'];values['DOTNET_PROCESSOR_COUNT']='1';values.update(extra or {});return values
    def call(*args,allowed=(0,),extra=None):
        process=subprocess.run(cli+list(map(str,args)),env=env(extra),capture_output=True,text=True,timeout=25)
        try:reply=decode_json(process.stdout)
        except ReceiptOracleError:raise RuntimeError('CLI did not produce one JSON response; code='+str(process.returncode))
        history.append({'arguments':list(args),'exitCode':process.returncode,'reply':reply})
        if process.returncode not in allowed:raise AssertionError('CLI failed: '+str(args[0])+' '+json.dumps(reply))
        return reply
    def control(action):
        nonlocal counter
        counter+=1;identity='c'+str(counter);atomic(hostdir/'control.json',{'id':identity,'action':action});file=hostdir/(identity+'.json');wait_file(file);return decode_json(file.read_text())
    def mark(name):checks.append(name);print('PASS '+name,flush=True)
    def identity(owner):return [owner[k] for k in ['owner','clusterId','fence','leaseId','ttl']]
    def acquire(name,ttl=3):
        until=time.monotonic()+20
        while time.monotonic()<until:
            reply=call('acquire',configuration['endpoints'][0],name,ttl,allowed=(0,3))
            if 'fence' in reply:return reply
            time.sleep(.1)
        raise TimeoutError('Competing acquisition never completed')
    def plan(name,delta,total_after,owner):
        # Literal fixture totals + confirmed acquisitions, never inspected receipts.
        require(name not in planned_receipts, 'Duplicate planned effect')
        planned_receipts[name]={'operationId':name,'delta':str(delta),'totalAfter':str(total_after),'originalFence':owner['fence']}
    def apply(owner,name,delta,status):
        result=call('apply',configuration['run'],*identity(owner),name,delta,allowed=(0,4))
        require(result['status']==status, (status,result))
        if status in ('APPLIED','REPLAYED'):
            validate_receipt(result.get('receipt'),planned_receipts[name])
        else:
            require(result.get('receipt') is None, 'Rejected request returned a receipt')
        if status=='APPLIED':expected[name]=delta
        return result
    def oracle(owner):
        observed=control('oracle');state=observed['state'];effects=observed['effects']
        planned={name:planned_receipts[name] for name in expected}
        texts=validate_history(observed,planned,owner,configuration['run'],original_sql_texts,
                               effect_limit=6 if a.quorum_recovery_race else 5)
        original_sql_texts.update(texts)
        history.append({'independentSqlOracle':{'fence':state['fence'],'owner':state['owner'],'total':state['total'],'uniqueEffects':len(effects),'completeOriginalReceiptsVerified':True,'receipts':dict(texts)}})
    def paused(action,owner,stage,name=None,delta=None,*,shared_gate=None):
        folder=(shared_gate or out)/('pause-'+str(len(own_children)))
        folder.mkdir()
        args=[action,configuration['run'],*identity(owner)]
        if name is not None:args += [name,delta]
        extra={'OWNERSHIP_LAB_PAUSE':('activation' if action=='activate' else 'effect')+':'+stage,'OWNERSHIP_LAB_HOOK_DIR':str(folder)}
        if shared_gate is not None:
            extra['OWNERSHIP_LAB_SHARED_RELEASE']='1'
        process=subprocess.Popen(cli+list(map(str,args)),env=env(extra),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True);own_children.append(process)
        wait_file(folder/'ready',20);return process,folder
    def gated_reply(process, expected_status):
        stdout, _ = process.communicate(timeout=20)
        reply = decode_json(stdout)
        require(process.returncode == 0 and reply['status'] == expected_status,
                ('Unexpected raced write outcome', expected_status, process.returncode, reply))
        return reply
    def kill(process):
        if process.poll() is None:process.kill()
        return process.communicate(timeout=10)
    try:
        wait_file(hostdir/'ready.json')
        ready=json.loads((hostdir/'ready.json').read_text())
        require(ready.get('fixtureIdentity')==expected_fixture, 'Host fixture identity differs from independent reference')
        if windows_budget is not None:
            from profile_limits import guest
            guest(ready['actualKernelCaps'],a.service_unit)
        if native_caps is not None:
            current=native_runtime(a.runtime_profile) if a.runtime_profile else kernel_limits()
            require(current==native_caps and ready['actualKernelCaps']==current,'PARENT_AND_HOST_ACTUAL_RUNTIME_BUDGET')
        configuration=json.loads((hostdir/'connection.private.json').read_text())
        version=call('--version');run=configuration['run'];endpoint=configuration['endpoints'][0]
        require(call('init',run)['status']=='INITIALIZED_FRESH', 'Validation failed: integration.py:85')
        owner_a=acquire('worker-a',10);require(call('renew',endpoint,*identity(owner_a))['status']=='RENEWED', 'Validation failed: integration.py:86')
        denied=call('acquire',endpoint,'competing-worker',3,allowed=(3,));require(denied['status']=='ACQUISITION_DENIED', 'Validation failed: integration.py:87')
        require(call('activate',run,*identity(owner_a))['status']=='ACTIVATED', 'Validation failed: integration.py:88');mark('real-acquisition-renewal-and-competition')
        plan('original',17,17,owner_a)
        original=apply(owner_a,'original',17,'APPLIED')['receipt'];require(apply(owner_a,'original',17,'REPLAYED')['receipt']==original, 'Validation failed: integration.py:89')
        apply(owner_a,'original',18,'IDENTITY_CONFLICT');oracle(owner_a);mark('same-identity-replay-and-conflict')
        old,folder=paused('apply',owner_a,'BeforeLock','delayed-old',101)
        owner_b=acquire('worker-b');require(int(owner_b['fence'])>int(owner_a['fence']), 'Validation failed: integration.py:92')
        require(call('activate',run,*identity(owner_b))['status']=='ACTIVATED', 'Validation failed: integration.py:93')
        (folder/'continue').write_text('continue');stdout,_=old.communicate(timeout=20)
        require(old.returncode==0 and decode_json(stdout)['status']=='STALE_FENCE', 'Validation failed: integration.py:95')
        apply(owner_a,'late-old',103,'STALE_FENCE');oracle(owner_b);mark('paused-inflight-application-rejected-after-cutover')
        require(apply(owner_b,'original',17,'REPLAYED')['receipt']==original, 'Validation failed: integration.py:97');oracle(owner_b);mark('idempotency-survives-new-generation')
        plan('concurrent',23,40,owner_b)
        def concurrent_apply(_):
            reply=call('apply',run,*identity(owner_b),'concurrent',23)
            validate_receipt(reply.get('receipt'),planned_receipts['concurrent'])
            return reply['status']
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:statuses=list(executor.map(concurrent_apply,range(4)))
        require(statuses.count('APPLIED')==1 and statuses.count('REPLAYED')==3, 'Validation failed: integration.py:100');expected['concurrent']=23
        oracle(owner_b);mark('concurrent-same-identity-single-effect')
        owner_c=acquire('worker-c');process,_=paused('activate',owner_c,'BeforeCommit');oracle(owner_b)
        kill(process);oracle(owner_b);require(call('activate',run,*identity(owner_c))['status']=='ACTIVATED', 'Validation failed: integration.py:103');oracle(owner_c);mark('activation-crash-before-commit')
        owner_d=acquire('worker-d');process,_=paused('activate',owner_d,'AfterCommit');oracle(owner_d)
        apply(owner_c,'after-cutover',107,'STALE_FENCE');kill(process)
        require(call('activate',run,*identity(owner_d))['status']=='ACTIVATED', 'Validation failed: integration.py:106');oracle(owner_d);mark('activation-commit-before-ack')
        process,_=paused('apply',owner_d,'BeforeCommit','before-commit',31);oracle(owner_d);kill(process)
        require(call('lookup',run,'before-commit',31) is None, 'Validation failed: integration.py:108')
        plan('before-commit',31,71,owner_d)
        apply(owner_d,'before-commit',31,'APPLIED');oracle(owner_d);mark('effect-crash-before-commit-resolved-by-same-identity')
        plan('after-commit',41,112,owner_d)
        process,_=paused('apply',owner_d,'AfterCommit','after-commit',41);expected['after-commit']=41;oracle(owner_d)
        lost_stdout,_=kill(process)
        require(not lost_stdout.strip(), 'AfterCommit interruption unexpectedly acknowledged the effect')
        history.append({'callerOutcome':{'operationId':'after-commit','observation':'NO_ACK','resolution':'Same identity required; not an emitted UNKNOWN reply','exitCode':process.returncode}})
        stored=call('lookup',run,'after-commit',41);require(stored is not None, 'Validation failed: integration.py:111')
        validate_receipt(stored,planned_receipts['after-commit'])
        require(apply(owner_d,'after-commit',41,'REPLAYED')['receipt']==stored, 'Validation failed: integration.py:112');oracle(owner_d);mark('effect-commit-before-ack-unknown-resolved')
        wrong=dict(owner_d);wrong['clusterId']='1' if owner_d['clusterId']!='1' else '2'
        require(call('activate',run,*identity(wrong))['status']=='LINEAGE_MISMATCH', 'Validation failed: integration.py:114')
        require(call('activate','wrong-run',*identity(owner_d))['status']=='LINEAGE_MISMATCH', 'Validation failed: integration.py:115')
        require(call('apply',run,*identity(owner_d),'invalid-delta',0,allowed=(2,))['status']=='ERROR', 'Validation failed: integration.py:116');oracle(owner_d);mark('lineage-and-domain-rejections-have-no-effects')
        control('restart-sink');oracle(owner_d);apply(owner_a,'old-after-restart',109,'STALE_FENCE')
        require(apply(owner_d,'after-commit',41,'REPLAYED')['receipt']==stored, 'Validation failed: integration.py:118');oracle(owner_d);mark('ordinary-sink-restart-retains-fence-and-dedup')
        control('stop-sink');require(call('apply',run,*identity(owner_d),'unavailable',53,allowed=(4,))['status']=='UNKNOWN', 'Validation failed: integration.py:119')
        control('start-sink');require(call('lookup',run,'unavailable',53) is None, 'Validation failed: integration.py:120')
        plan('unavailable',53,165,owner_d)
        apply(owner_d,'unavailable',53,'APPLIED');oracle(owner_d);mark('unavailable-sink-outcome-resolved-without-new-identity')
        control('stop-quorum');failed=call('acquire',endpoint,'no-quorum',3,allowed=(2,));require(failed['status']=='ERROR', 'Validation failed: integration.py:122')
        oracle(owner_d)
        if a.quorum_recovery_race:
            gate = out/'quorum-recovery-gate'
            gate.mkdir()
            delayed, _ = paused('apply', owner_d, 'BeforeLock', 'quorum-delayed-old', 113,
                                shared_gate=gate)
        control('start-quorum');mark('real-two-of-three-quorum-loss-denies-new-acquisition')
        owner_e=acquire('worker-e');require(owner_e['clusterId']==owner_d['clusterId'], 'Validation failed: integration.py:124')
        require(call('activate',run,*identity(owner_e))['status']=='ACTIVATED', 'Validation failed: integration.py:125')
        if a.quorum_recovery_race:
            name, delta = 'quorum-current', 67
            plan(name, delta, 232, owner_e)
            current, _ = paused('apply', owner_e, 'BeforeLock', name, delta, shared_gate=gate)
            require(int(owner_e['fence']) > int(owner_d['fence']), 'Recovery fence did not advance')
            oracle(owner_e)
            require(delayed.poll() is None and current.poll() is None and not (gate/'release').exists(),
                    'Both owned workers must be waiting before the shared release')
            atomic(gate/'release', {'stage': 'effect:BeforeLock'})
            old_reply = gated_reply(delayed, 'STALE_FENCE')
            new_reply = gated_reply(current, 'APPLIED')
            require(old_reply.get('receipt') is None, 'Stale request returned a receipt')
            validate_receipt(new_reply.get('receipt'), planned_receipts[name])
            expected[name] = delta
            require(apply(owner_e, name, delta, 'REPLAYED')['receipt'] == new_reply['receipt'],
                    'Retry changed the recovery-race receipt')
            oracle(owner_e)
            race = {
                'barrier': 'both effect transactions before the same shard row lock; one shared release',
                'previous': {'operationId': 'quorum-delayed-old', 'delta': 113,
                             'fence': owner_d['fence'], 'status': old_reply['status']},
                'current': {'operationId': name, 'delta': delta,
                            'fence': owner_e['fence'], 'status': new_reply['status']},
                'retryStatus': 'REPLAYED',
                'persistedRaceEffects': [name],
            }
            history.append({'quorumRecoveryRace': race})
            mark('concurrent-old-and-current-writes-after-majority-recovery')
        apply(owner_d,'late-after-quorum',113,'STALE_FENCE');require(apply(owner_e,'original',17,'REPLAYED')['receipt']==original, 'Validation failed: integration.py:126')
        oracle(owner_e);mark('recovered-quorum-preserves-lineage-and-forward-only-cutover')
        # One composed case, reusing the committed no-ACK identity; no extra effect.
        apply(owner_d,'after-commit',41,'STALE_FENCE')
        apply(owner_d,'after-commit',42,'STALE_FENCE')  # stale before identity conflict
        recovered=call('lookup',run,'after-commit',41)
        validate_receipt(recovered,planned_receipts['after-commit'])
        require(apply(owner_e,'after-commit',41,'REPLAYED')['receipt']==stored, 'Original receipt changed at cutover')
        apply(owner_e,'after-commit',42,'IDENTITY_CONFLICT')
        oracle(owner_e);mark('unknown-ack-original-receipt-preserved-after-cutover')
        telemetry=subprocess.run(cli+list(map(str,['apply',run,*identity(owner_e),'original',17])),env=env({'OWNERSHIP_LAB_TELEMETRY':'1'}),capture_output=True,text=True,timeout=25)
        telemetry_reply=decode_json(telemetry.stdout)
        require(telemetry.returncode==0 and telemetry_reply['status']=='REPLAYED', 'Validation failed: integration.py:129')
        validate_receipt(telemetry_reply.get('receipt'),planned_receipts['original'])
        trace=json.loads(telemetry.stderr);require(trace['signal']=='trace' and trace['operation']=='ownership.apply' and trace['status']=='Ok', 'Validation failed: integration.py:130')
        require('Password' not in telemetry.stderr and configuration['connection'].split('Password=')[1].split(';')[0] not in telemetry.stderr, 'Validation failed: integration.py:131')
        oracle(owner_e);mark('stable-otel-trace-redacted-and-business-result-preserved')
        expected_totals = (17, 6, 232) if a.quorum_recovery_race else (16, 5, 165)
        require((len(checks), len(expected), sum(expected.values())) == expected_totals,
                'Fixed profile invariant changed')
        receipt={'schema':1,'status':'PASS','fixtureIdentity':expected_fixture,'clientOs':platform.system(),'clientArchitecture':platform.machine(),'runtimeProfile':a.runtime_profile or ('windows-coallocated' if windows_budget is not None else 'generic-default-64'),'resourceBudget':{'windows':windows_budget,'linux':ready['actualKernelCaps']},'version':version,'cases':checks,'caseCount':len(checks),'independentSqlOracle':True,'completeOriginalReceiptOracle':True,'effectCount':len(expected),'total':sum(expected.values()),'durationSeconds':round(time.monotonic()-started,3),'history':history,'limits':['Single physical host; local synthetic fixtures only','BeforeLock is an application pause, not packet-delay measurement','Graceful sink restart; arbitrary storage restore/rollback unsupported','No production HA, exactly-once network delivery, orders or latency claim']}
        if a.quorum_recovery_race:
            receipt['quorumRecoveryRace'] = race
        # Publish PASS only after actual host teardown and resource counters below.
    except Exception as error:
        atomic(out/'failure.json',{'status':'FAIL','type':type(error).__name__,'detail':str(error)[:1200],'completedCases':checks,'history':history});raise
    finally:
        for process in own_children:
            if process.poll() is None:kill(process)
        try:
            if configuration is not None and host.poll() is None:
                try:control('shutdown')
                except (OSError,ValueError,RuntimeError,TimeoutError):
                    if os.name!='nt':host.terminate()
            try:host.wait(timeout=35)
            except subprocess.TimeoutExpired:
                if os.name=='nt':
                    # Stop only the exact recorded invocation, never the WSL distro/client.
                    stopped=subprocess.run([*hostargs,'--stop'],stdout=hostlog,stderr=subprocess.STDOUT,timeout=60)
                    require(stopped.returncode==0,'Owned native terminal proof required')
                    host.wait(timeout=15)
                else:host.terminate();host.wait(timeout=10)
            require(host.returncode==0,'Owned service host exited nonzero')
            if os.name=='nt':
                actual=json.loads(terminal.read_bytes());require(actual.get('unit')==a.service_unit and actual.get('token')==unit_token and actual.get('terminal') is True and actual.get('populated')==0,'Actual native group terminal before profile completion')
        finally:hostlog.close()
    stopped=json.loads((hostdir/'stopped.json').read_bytes())
    require(stopped['status']=='OWNED_PROCESSES_STOPPED' and stopped['fixtureIdentity']==expected_fixture,'OWNED_HOST_STOP_IDENTITY')
    receipt['resourceCounters']=validate_resource_counters(stopped['resourceCounters'])
    atomic(out/'receipt.json',receipt);print(json.dumps({k:receipt[k] for k in ['status','clientOs','caseCount','effectCount','total','durationSeconds']}))

if __name__=='__main__':main()
