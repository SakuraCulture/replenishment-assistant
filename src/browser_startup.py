"""Startup connection checks. No exports, task replay, or catalogue adoption."""
import time


REBIND_REQUIRED = 'ACCOUNT_REBIND_REQUIRED'


def result(state, message, code=''):
    return {'state': state, 'message': message, 'code': code}


def yield_startup(host, kind, *, progress=lambda _: None, cancel=None):
    """Business work can cancel our read-only probe, never another business task."""
    startup = getattr(host, 'browser_startup', None)
    worker = startup.workers.get(kind) if startup else None
    if worker is None:
        return
    worker.cancel.handoff = True
    worker.cancel.set()
    progress('等待自动登录检查安全让出连接；原业务任务优先…')
    while not worker.released.wait(.1):
        if cancel and cancel.is_set():
            from runtime_support import Cancelled
            raise Cancelled('已取消等待连接')


def error_result(error):
    code = error.get('code', '') if isinstance(error, dict) else getattr(error, 'code', '')
    message = error.get('message', '') if isinstance(error, dict) else str(error)
    if code == 'WAIT_BROWSER_SETUP':
        return result('CONFIG_REQUIRED', '请在原来登录翱象的 Edge 打开 edge://inspect/#remote-debugging，'
                      '允许当前实例连接后点“重新检查”。无需重绑门店。', code)
    if code in {'CONNECTION_NOT_ESTABLISHED','EDGE_PERMISSION_REQUIRED'}:
        return result('CONFIG_REQUIRED','请在原 Edge 浏览器核对连接许可，再点“重新检查”。原业务任务保留。'+message, code)
    if code in {'LOGIN_REQUIRED', 'LOGIN_TIMEOUT', 'NOT_LOGGED_IN', 'WAIT_LOGIN'}:
        return result('LOGIN_REQUIRED', '请在对应浏览器完成登录；程序会自动复核。' + message, code)
    if code == 'WRONG_ACCOUNT':
        return result('WRONG_ACCOUNT', message or '本仓登录身份与保存的绑定不一致，请重新检查本仓登录。', code)
    if code == 'WRONG_IDENTITY':
        return result('WRONG_ACCOUNT', '核验期间Edge登录发生变化，请重新检查当前登录；无需手动填写账号ID。' + message, code)
    if code in {'NOT_CONFIGURED', 'SETUP_REQUIRED', 'MACHINE_REBIND_REQUIRED', 'COMPANY_REQUIRED', REBIND_REQUIRED}:
        return result('CONFIG_REQUIRED', message, code)
    return result('FAILED', message or '连接检查未完成，请查看详情后重试。', code)


def ax_health(previous, data, client):
    """An indeterminate heartbeat cannot mask an actionable login failure."""
    if data.get('state')=='DISCONNECTED':
        from ax_connection import REASONS
        if previous and previous.get('client') is client and previous.get('state') in ('WRONG_ACCOUNT','CONFIG_REQUIRED','LOGIN_REQUIRED'):
            return previous
        code=data.get('reason') or 'BROWSER_DISCONNECTED'
        value=result('DISCONNECTED',REASONS.get(code,'原连接已断开')+'，请核对原任务。',code)
    elif data.get('login_error'):
        value = error_result(data['login_error'])
    elif data.get('login_state') == 'VERIFIED' and data.get('state') == 'CONNECTED':
        value = result('READY','当前共享连接的商家身份已核验。')
    elif (previous and previous.get('client') is client
          and previous.get('state') in ('FAILED','CONFIG_REQUIRED','LOGIN_REQUIRED','WRONG_ACCOUNT','CHECKING')):
        return previous
    else:
        value = result('WAITING','当前连接尚未完成身份核验，请点“重新检查”核实登录。')
    return {**value,'client':client}


def check_ax(client, cancel, report, *, restore=False):
    name = '翱象'
    report(name, result('CHECKING', '正在复用原浏览器配置，连接并核验商家登录…'))
    client.start()
    if cancel.is_set():
        return
    config = client.request('configuration')
    if not config.get('configured') or (not config.get('enabled', True) and config.get('login_policy')!='current_edge'):
        report(name, result('CONFIG_REQUIRED', '尚未保存翱象商家与门店绑定。请在“翱象配置”完成首次业务绑定；已保存后每次启动自动连接。', 'NOT_CONFIGURED'))
        return
    job = client.request('setup.restore_login' if restore else 'setup.check_login')
    ident = job['id']; stopped = False; deadline = time.monotonic() + 180
    while job['state'] == 'RUNNING' or job.get('cleanup_pending'):
        if ((cancel.is_set() and not getattr(cancel, 'handoff', False)) or time.monotonic() > deadline) and not stopped:
            client.request('setup.cancel', setup_id=ident); stopped = True
        if cancel.is_set() and getattr(cancel, 'handoff', False):
            report(name, result('CHECKING', '正在完成当前只读登录检查并交接原连接；不会另开浏览器连接。'))
        report(name, result('CHECKING', '正在核验登录：' + job.get('stage', '连接浏览器')))
        time.sleep(.15)
        job = client.request('setup.status', setup_id=ident, timeout=5)
    if cancel.is_set():
        return
    if job['state'] == 'VERIFIED' and not stopped:
        account = (job.get('identity') or {}).get('display_name', '')
        suffix='；请核验当前商家的门店。' if job.get('merchant_changed') else '；共享连接可供原业务复用。'
        report(name, result('READY', '当前Edge商家登录已核验' + ('：' + account if account else '') + suffix))
    else:
        report(name, error_result(job.get('error') or {'code': 'CHECK_TIMEOUT', 'message': '连接检查已停止或超时，请检查浏览器授权和网络。'}))


def check_jst(client, names, cancel, report):
    client.start()
    for name in names:
        if cancel.is_set():
            return
        state = client.request('sync.status', include_batches=False)
        if state.get('running'):
            raise RuntimeError('原聚水潭操作尚未结束，稍后重新检查连接；未启动采集。')
        account = next((a for a in state.get('accounts', []) if a['warehouse'] == name), None)
        if state.get('rebind_required',{}).get(name):
            report(name, result('CONFIG_REQUIRED', '本仓待重新绑定。请核验专用浏览器登录，确认公司与仓库对应后保存。', REBIND_REQUIRED))
            continue
        if account and not account.get('enabled'):
            report(name, result('DISABLED', '本仓自动同步已停用，保留原设置；需要时在仓配置中启用。'))
            continue
        report(name, result('CHECKING', '正在复用本仓专用浏览器并核验账号…' if account else '正在自动准备本仓独立浏览器，登录后自动核验保存…'))
        expected = account['bindingVersion'] if account else state.get('binding_epochs',{}).get(name,0)
        ack = client.request('accounts.ensure', warehouse=name, expected_version=expected)
        retried = False
        ident = ack['operation_id']; stopped = False; deadline = time.monotonic() + 150
        while True:
            state = client.request('sync.status', include_batches=False, operation_id=ident)
            op = state.get('operations', {}).get(ident)
            if not op:
                raise RuntimeError('账号核验记录缺失，请检查原连接；未重新提交。')
            if op['state'] != 'RUNNING' and (state.get('active') or {}).get('id') != ident:
                # Re-open the read-only identity check only on a known binding and
                # after the previous check has definitively stopped. Never retry setup.
                if (not retried and account and not stopped and not cancel.is_set()
                        and time.monotonic() < deadline and op['state'] == 'FAILED'
                        and (op.get('error') or {}).get('code') in ('CONTROL_NOT_READY','JST_PAGE_LOCATION')):
                    retried = True
                    report(name, result('CHECKING', '登录页控件未就绪，正在重新进入本仓页面核验一次…'))
                    if cancel.wait(.5):
                        return
                    current = client.request('sync.status', include_batches=False)
                    binding = next((a for a in current.get('accounts', []) if a['warehouse']==name), None)
                    if (not current.get('running') and binding and binding.get('enabled')
                            and not current.get('rebind_required',{}).get(name)
                            and binding.get('bindingVersion') == expected and not cancel.is_set()):
                        ident = client.request('accounts.ensure', warehouse=name, expected_version=expected)['operation_id']
                        continue
                break
            if (cancel.is_set() or time.monotonic() > deadline) and not stopped:
                # Only cancel the read-only account operation that this check started.
                if (state.get('active') or {}).get('id') == ident:
                    client.request('sync.stop', batch_id=ident)
                stopped = True
            phase = (state.get('active') or {}).get('phase', {}).get('message')
            if phase:
                report(name, result('CHECKING', phase))
            time.sleep(.15)
        if cancel.is_set():
            return
        if op['state'] == 'SUCCEEDED' and not stopped:
            company = op.get('result', {}).get('scope', {}).get('company', '')
            report(name, result('READY', '本仓账号登录已核验' + ('：' + company if company else '') + '；未刷新仓资料。'))
        else:
            report(name, error_result(op.get('error') or {'code': 'CHECK_TIMEOUT', 'message': '本仓连接检查已停止或超时。'}))
