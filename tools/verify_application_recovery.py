"""Launch the real Windows entry with isolated data and exercise its watchdog."""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASES = {'normal-close': 'CLOSED', 'scheduled': 'CLOSED', 'before-commit': 'CLOSED', 'receipt-pending': 'CLOSED',
         'wait-before-commit': 'CLOSED', 'wait-before-link': 'CLOSED', 'after-link': 'CLOSED', 'wait-twice':'CLOSED',
         'disabled': 'DISABLED', 'crash-loop': 'LIMIT_REACHED',
         'stockout-queued': 'CLOSED','stockout-claimed': 'CLOSED'}


def read(path):
    return json.loads(path.read_text('utf-8'))


def assert_no_restart_children(out, state_path, owner, state, launched):
    # Checking active_children() in a restarted Windows app misses a worker
    # still constructing its pipe when a previous app process disappeared.
    if sys.platform != 'win32':
        return None
    sys.path.insert(0, str(ROOT / 'src'))
    from benchmark_export_exe import windows_children
    parents = {launched, owner['pid'], state['watchdog_pid']}
    for event in state['events']:
        parents.update(event[k] for k in ('main_pid', 'previous_pid') if event.get(k))
    registered = read(state_path.with_name('owner.json'))
    parents.add(registered['pid'])
    start = time.monotonic()
    seen = set(parents)
    while True:
        tree = windows_children()
        live = {pid for children in tree.values() for pid in children}
        for_parent = list(seen)
        for parent in for_parent:
            for child in tree.get(parent, ()):
                if child not in seen:
                    seen.add(child)
                    for_parent.append(child)
        left = sorted(live.intersection(seen))
        if not left or time.monotonic()-start >= 8:
            break
        time.sleep(.1)
    receipt = dict(owners=sorted(parents), detected=sorted(seen-parents), remaining=left,
                   wait_seconds=round(time.monotonic()-start,3))
    (out/'exited-tree.json').write_text(json.dumps(receipt, indent=2), encoding='utf8')
    if left:
        raise AssertionError(f'{out.name} 恢复后仍存在本次验收进程 {left}')
    return receipt


def verify(mode, out, command):
    out.mkdir()
    (out / 'synthetic.json').write_text(json.dumps({'synthetic': True, 'live_platform': False, 'mode': mode}), 'utf-8')
    env = {**os.environ, 'REPLENISHMENT_DATA_DIR': str(out / 'settings'),
           'LOCALAPPDATA': str(out / 'localappdata'), 'PYTHONUTF8': '1'}
    for name in ('PYTHONHOME', 'QT_PLUGIN_PATH', 'QT_QPA_PLATFORM', 'REPLENISHMENT_APP_RECOVERY_TICKET'):
        env.pop(name, None)
    with (out / 'process.log').open('w', encoding='utf-8') as log:
        process = subprocess.Popen(command + ['--app-recovery-smoke', str(out)], env=env, stdout=log, stderr=log)
        started = time.monotonic()
        while time.monotonic() - started < 120:
            if (out / 'started.json').is_file():
                owner = read(out / 'started.json')
                state_path = Path(owner['status_path'])
                if state_path.is_file():
                    state = read(state_path)
                    if state['state'] in ('CLOSED', 'DISABLED', 'LIMIT_REACHED', 'WATCH_FAILED', 'DATA_UNAVAILABLE', 'SUPERSEDED'):
                        break
            time.sleep(.1)
        else:
            raise TimeoutError(f'验收未完成 {out}，初始进程退出状态 {process.poll()}')
    assert state['state'] == CASES[mode], state
    assert state['watchdog_pid'] != owner['pid'], state
    code = process.wait(timeout=10)
    assert code == (0 if mode == 'normal-close' else 23), code
    attempts = [event for event in state['events'] if event['state'] == 'RESTARTING']
    assert len(attempts) == {'normal-close': 0, 'disabled': 0, 'crash-loop': 3}.get(mode,1), state
    result = {'mode': mode, 'original_exit_code': code, 'watchdog_pid': state['watchdog_pid'],
              'original_pid': owner['pid'], 'restart_attempts': len(attempts), 'watchdog_final_state': state['state'],
              'elapsed_seconds': round(time.monotonic() - started, 2), 'watchdog_log': str(state_path)}
    result['exited_tree'] = assert_no_restart_children(out, state_path, owner, state, process.pid)
    if state['state'] == 'CLOSED':
        report = read(out / 'report.json')
        assert report['passed'], report
        if mode != 'normal-close':
            assert report['original_main_pid'] == owner['pid'] != report['pid']
            if mode.startswith('stockout-'):
                assert report['production_platform_submissions']==0 and report['original_run_id']
            else:
                assert report['completed'] == [1, 1 if mode == 'receipt-pending' else 2] and report['reserve_calls'] == 1
                assert len(report['local_jobs'])==1 and report['local_jobs'][0][0]==report['platform_command']
                assert report['actions']==read(out/'platform-actions.json')
                assert report['configuration_sources']==read(out/'configuration-reads.json')
                assert report['link_attempts']==read(out/'link-attempts.json')
                assert report['configuration_reads']==len(report['configuration_sources'])
                assert report['configuration_sources'].count('export')==len(report['link_attempts'])
                assert report['configuration_sources'].count('binding')==sum(not w['external'].get('ax') for w in report['write_waits'])
                if mode=='after-link':
                    assert report['actions'][-3:]==['status','reserve','status']
                if mode in ('wait-before-commit','wait-before-link','wait-twice'):
                    rollback=read(out/'busy-rollback.json')
                    wait=report['write_wait']
                    assert rollback['run_id']==wait['id']==report['run_id'] and not rollback['committed']
                    assert report['uncommitted_result_absent_on_restart'] and wait['automatic_retry']>=1
                    assert rollback['epoch']<report['precommit_epoch']<report['recovered_epoch']
                    assert report['write_waits']==read(out/'write-waits.json')
                    if mode in ('wait-before-link','wait-twice'):
                        assert rollback['local_jobs']==wait['local_jobs']==[]
                        assert rollback['command_id']!=report['platform_command']
                        assert report['actions']==['configuration']*report['configuration_reads']+['reserve','status']
                        assert report['configuration_sources'][-3:]==['export','binding','export']
                    if mode=='wait-twice':
                        basis=read(out/'basis-rollback.json')
                        assert basis['run_id']==report['run_id'] and not basis['committed']
                        assert basis['epoch']<rollback['epoch'] and report['configuration_reads']>=4
                        assert report['configuration_sources'][0]=='binding'
        result['desktop'] = report
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--exe', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--case', choices=CASES, action='append')
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    command = [str(args.exe.resolve())] if args.exe else [sys.executable, str(ROOT / 'src/app.py')]
    results = [verify(case, out / case, command) for case in (args.case or CASES)]
    exe_hash = None
    if args.exe:
        with args.exe.open('rb') as file:
            exe_hash = hashlib.file_digest(file, 'sha256').hexdigest()
    report = {'passed': True, 'exe_sha256': exe_hash, 'live_platform': False, 'cases': results}
    (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), 'utf-8')
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
