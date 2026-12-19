"""Show business decisions with routes back to their original scope."""
from functools import partial

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QButtonGroup, QFrame, QHBoxLayout, QLineEdit, QVBoxLayout

from business_decisions import CATEGORIES, Decision, ax_decisions, ax_ref, jst_decisions, primary_jst, order_refs, needs_person
from console_layout import ResponsiveGrid
from ui_controls import button, label


def can_review_run(host, key):
    """The fast entrance must be the exact current, unedited run."""
    if not key or key[0] != 'restock-review':
        return False
    from business_flow import review_state
    from daily_signing_state import writable
    from scheduled_snapshots import fields_for, identity_for

    day, versions = key[1]
    codes = tuple(host.run_codes)
    if (not codes or host.worker or day != host.job_day or not writable(host)
            or len(versions) != len(codes) or {s for s, _ in versions} != set(codes)):
        return False
    for s, version in versions:
        result = identity_for(host.results, s)
        if (result is None or id(result) != version or s in host.preissue_drafts
                or host.production.reviewed.get(s) is result
                or host.production.signed.get(s, (None,))[0] is result
                or review_state(host.states.get(s, {}).get('state'), fields_for(host.results, s)) != 'ready'):
            return False
    return True


class Notice(QFrame):
    def __init__(self, host, open_item):
        super().__init__(host, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
                         Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setObjectName('consolePanel')
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAccessibleName('业务待办通知')
        self.host, self.open_item = host, open_item
        self.key = None
        self.run_scope = ()
        self.setFixedWidth(345)
        box = QVBoxLayout(self)
        box.setContentsMargins(14, 11, 14, 11)
        self.title = label('', 'consoleHeading')
        self.scope = label('', 'consoleNote')
        self.scope.setWordWrap(True)
        box.addWidget(self.title)
        box.addWidget(self.scope)
        actions = QHBoxLayout()
        later = button('稍后处理', self.dismiss)
        self.detail = button('逐款审核', lambda: self.open_item(self.key))
        self.detail.hide()
        self.action = button('', self.proceed, True)
        for control in (later, self.detail, self.action):
            control.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            actions.addWidget(control)
        box.addLayout(actions)
        host.installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self.host and self.isVisible() and event.type() in (QEvent.Type.Move, QEvent.Type.Resize):
            self.place()
        return super().eventFilter(watched, event)

    def place(self):
        corner = self.host.geometry().topRight()
        self.move(corner.x() - self.width() - 24, corner.y() + 84)

    def show_decision(self, decision):
        self.key = decision.key
        self.title.setText(decision.title)
        self.scope.setText(decision.scope)
        quick = can_review_run(self.host, self.key)
        self.run_scope = tuple(self.host.run_codes) if quick else ()
        self.detail.setVisible(quick)
        self.action.setText('审核本轮并签发' if quick else decision.action)
        self.setFixedWidth(max(345, self.layout().minimumSize().width()))
        self.adjustSize()
        self.place()
        self.show()

    def proceed(self):
        if not self.key:
            return
        if not self.run_scope:
            self.open_item(self.key)
            return
        # A calculation, draft or selection may have changed since the notice.
        host, key, original = self.host, self.key, self.run_scope
        self.dismiss()
        if not can_review_run(host, key) or original != tuple(host.run_codes):
            host.statusBar().showMessage('本轮范围或待核内容已变化，请按最新待办核对。', 8000)
            host.home_console.refresh_decisions()
            return
        host.show_section(1)
        host.daily_desk.execution.review_run()

    def dismiss(self):
        self.key = None
        self.run_scope = ()
        self.hide()


class Board(QFrame):
    def __init__(self, host, refresh):
        super().__init__(host)
        self.host = host
        self.refresh_decisions = refresh
        self.category = CATEGORIES[0]
        self.decisions = {}
        self.visible_rows = None
        self.seen = set()
        self.initialized = False
        self.limit = 5
        self.notice = Notice(host, self.open)
        self.setObjectName('consolePanel')
        self.setAccessibleName('人工业务待办')
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 10, 12, 10)
        box.setSpacing(6)
        title = QHBoxLayout()
        title.addWidget(label('业务待办', 'consoleHeading'), 1)
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索门店、仓单或待办')
        self.search.setAccessibleName('搜索业务待办')
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(340)
        self.search.textChanged.connect(self.filter)
        title.addWidget(self.search, 2)
        title.addWidget(button('刷新待办', refresh))
        box.addLayout(title)
        guide = label('日常补货   准备数据 → 计算与签发 → 门店回传 → 运营签发 → 库存分配 → 聚水潭下单 → 付款核对 → 翱象采购 → 收货核对', 'consoleNote')
        guide.setObjectName('dailyFlowGuide')
        guide.setWordWrap(True)
        guide.setAccessibleName(guide.text())
        box.addWidget(guide)
        group = QButtonGroup(self)
        self.filters = {}
        for name in CATEGORIES:
            control = button(name, partial(self.choose, name))
            control.setObjectName('businessDecisionFilter')
            control.setCheckable(True)
            control.setChecked(name == self.category)
            group.addButton(control)
            self.filters[name] = control
        box.addWidget(ResponsiveGrid(list(self.filters.values()), 5, 116))
        from joined_filter_ui import FilterBar, Field
        self.joined = FilterBar('home.todos',(
            Field('title','待办'), Field('scope','门店和仓单'), Field('action','下一步'),
            Field('category','待办分类','enum',choices=tuple(CATEGORIES)),
            Field('risk','风险阻断','flag'), Field('keys','检索词'),
            Field('day','业务日','date'), Field('warehouse','供货仓','enum',choices=('山东仓','河北仓')),
            Field('code','门店编码','code'),Field('shop','门店名称'),Field('number','补货单号','code')),
            self,compact=True,scope_note='按同一仓单查待办 · 接手仍为原批 · 首页指标按原口径')
        self.joined.changed.connect(self.filter)
        box.addWidget(self.joined)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(4)
        box.addLayout(self.rows)
        self.more = button('展开', self.expand)
        box.addWidget(self.more, alignment=Qt.AlignmentFlag.AlignRight)
        self.render()

    def set_decisions(self, rows, *, ready):
        self.decisions = {row.key: row for row in rows}
        if strip:=getattr(self.host,'work_strip',None):
            strip.decisions(self.decisions.values())
        for page in getattr(getattr(self.host, 'fulfillment', None), 'pages', {}).values():
            bridge = getattr(page, 'layout_bridge', None)
            if hasattr(bridge, 'update_continuation'):
                bridge.update_continuation(self.decisions)
        popup = self.notice
        if popup.key and popup.key not in self.decisions:
            popup.dismiss()
        candidates = [row for row in rows if row.notice and row.key not in self.seen]
        if self.initialized and not popup.isVisible() and QApplication.activeWindow() is not None and candidates:
            focus = QApplication.focusWidget()
            if QApplication.activeModalWidget() or (focus and (isinstance(focus,QLineEdit)
                    or focus.inherits('QAbstractSpinBox') or focus.inherits('QTextEdit'))):
                self.render(ready=ready)
                return
            decision = candidates[0]
            popup.show_decision(decision)
            self.seen.add(decision.key)
        elif not self.initialized and ready:
            # Historical results remain in the inbox when starting the application.
            self.initialized = True
            self.seen.update(row.key for row in candidates)
        self.render(ready=ready)

    def choose(self, category, _checked=False):
        if self.category != category:
            self.limit = 5
        self.category = category
        self.render(ready=self.initialized)

    def filter(self):
        self.limit = 5
        self.render(ready=self.initialized)

    def expand(self):
        self.limit += 20
        self.render(ready=self.initialized)

    def render(self, *, ready=True):
        counts = dict.fromkeys(CATEGORIES, 0)
        visible = []
        query = self.search.text().casefold().split()
        found = []
        for row in self.decisions.values():
            if query:
                text = ' '.join(str(x) for x in (row.title, row.scope, row.action, *row.search_values)).casefold()
                if not all(term in text for term in query):
                    continue
            found.append(row)
        self.filtered=self.joined.match(found,decision_facts,related=True)
        for row in self.filtered:
            counts[row.category] += 1
            if row.risk:
                counts['风险阻断'] += 1
            if row.category == self.category or (self.category=='风险阻断' and row.risk):
                visible.append(row)
        for name, control in self.filters.items():
            control.setText(f'{name} {counts[name]}' if ready or counts[name] else name)
        self.more.setText(f'展开其余 {len(visible) - self.limit} 项')
        self.more.setVisible(len(visible) > self.limit)
        state = (self.category, ready, bool(query), self.joined.plan.tree,
                 [(d.key, d.title, d.scope, d.action, d.filter_members) for d in visible[:self.limit]])
        if self.visible_rows == state:
            return
        self.visible_rows = state
        while self.rows.count():
            old = self.rows.takeAt(0).widget()
            old.hide()
            old.deleteLater()
        if not visible:
            text = {'需要我办': '当前没有需要决定的业务事项。',
                    '机器执行中': '当前没有处理中的作业。', '等外部': '当前没有等待外部的事项。',
                    '已完成': '今日暂无已完成仓单。','风险阻断':'当前没有重复执行或关联冲突风险。'}[self.category]
            if (query or self.joined.plan) and ready:
                text = '当前分类没有匹配的待办。可以更换条件或分类。'
            self.rows.addWidget(label(text if ready else '正在读取业务记录…', 'consoleNote'))
        for decision in visible[:self.limit]:
            content = QFrame(self)
            content.setObjectName('consoleTaskCard')
            line = QHBoxLayout(content)
            line.setContentsMargins(10, 4, 8, 4)
            words = QVBoxLayout()
            words.setSpacing(1)
            words.addWidget(label(decision.title, 'consoleRowTitle'))
            caption=decision.scope
            if self.joined.plan and decision.filter_members:
                matched=sum(self.joined.plan.test(r) is True for r in decision_facts(decision))
                caption+=f' · 符合 {matched}/{len(decision.filter_members)}，接手范围仍为原批'
            scope = label(caption, 'consoleNote')
            scope.setWordWrap(True)
            scope.setTextFormat(Qt.TextFormat.PlainText)
            words.addWidget(scope)
            line.addLayout(words, 1)
            if decision.route:
                line.addWidget(button(decision.action, partial(self.open, decision.key),
                                      decision.category == CATEGORIES[0]))
            self.rows.addWidget(content)

    def open(self, key):
        decision = self.decisions.get(key)
        self.notice.dismiss()
        if decision and decision.route:
            decision.route()
        else:
            self.host.statusBar().showMessage('这项待办已更新，请从当前有效范围继续。', 8000)
            self.refresh_decisions()


def order_members(heads):
    return tuple((r.get('day'),r.get('store'),r.get('name'),r.get('warehouse'),r.get('number')) for r in heads)


def decision_facts(decision):
    values=dict(title=decision.title,scope=decision.scope,action=decision.action,category=decision.category,
                risk=bool(decision.risk),keys=' '.join(map(str,decision.search_values)))
    if not decision.filter_members:return (values,)
    # Date, store and warehouse have to agree on one warehouse order.
    return tuple(dict(values,day=day,code=code,shop=shop,warehouse=warehouse,number=number)
                 for day,code,shop,warehouse,number in decision.filter_members)


def search_orders(heads):
    return tuple({value for row in heads for key in ('store', 'name', 'warehouse', 'number')
                  if (value := row.get(key))})


def project(console):
    from scheduled_snapshots import identity_for, fields_for
    from business_decisions import allocation_groups
    from business_flow import review_state
    from production_tasks import ACTIVE
    from work_repository import today

    host = console.host
    evidence = console.tasks.data or {}
    working, outside, finished = CATEGORIES[1:4]
    rows = []
    groups = evidence.get('groups', {})
    owners = evidence.get('heads', ())
    jst, ax = console.metadata.get('platform', ((), ()))

    def add_orders(kind, heads, title, action, stage, *, description='', category=CATEGORIES[0], route=None):
        if not heads:
            return
        count = len({row['store'] for row in heads})
        route = route or partial(host.fulfillment.open_handoff, stage, heads)
        reference = order_refs(heads)
        rows.append(Decision((kind, reference), title, f'{len(heads)} 张仓单 · {count} 家门店' + description,
                             action, route, category, filter_members=order_members(heads),search_values=search_orders(heads),risk=kind in ('held','conflict','payment-correction')))

    ready, signing = [], []
    when = host.job_day
    review_blocked = None
    for run in getattr(getattr(host, 'scheduled', None), 'recent', ()):
        if (run['state'] != 'COMPLETE' or run['day'] != today() or not run.get('stores')
                or run.get('signed_epoch') == run.get('epoch') or not all(s['state']=='READY' for s in run['stores'])):
            continue
        count = len(run['stores'])
        name = run.get('name') or (run.get('schedule') or {}).get('name') or '定时补货'
        if review_blocked is None:
            review_blocked = host.scheduled.review_blocked()
        rows.append(Decision(('scheduled-wait' if review_blocked else 'scheduled-review', run['id'], run['epoch']),
                             '本批已算完，当前作业结束后可审核' if review_blocked else '本批补货计算已完成，等待审核签发',
                             f"{name} · {run['day']} · {count} 家门店", '' if review_blocked else '审核本批',
                             None if review_blocked else partial(host.scheduled.load_ready, run['id'], run['epoch']),
                             notice=not review_blocked,
                             filter_members=tuple((run['day'],s['code'],s.get('name'),None,None) for s in run['stores']),
                             search_values=tuple(s['code'] for s in run['stores'])))
    if not host.input_dirty and not host.readonly:
        for store in host.results:
            result = identity_for(host.results,store)
            if host.states.get(store, {}).get('state') != '已完成':
                continue
            if host.production.fully_signed(store):
                continue
            if host.production.reviewed.get(store) is result:
                signing.append(store)
            else:
                ready.append(store)
        if ready and not host.worker and when == today():
            token = (when, tuple(sorted((s, id(identity_for(host.results,s))) for s in ready)))
            review = sum(review_state('已完成', fields_for(host.results,s)) == 'review' or s in host.preissue_drafts for s in ready)
            rows.append(Decision(('restock-review', token), '补货结果待审核',
                                 f'{len(ready)} 家已计算 · {review} 家有经营事项待核', '审核补货结果',
                                 partial(open_daily_review, host, ready, token), notice=True,
                                 filter_members=tuple((when,s,host.states[s].get('name'),None,None) for s in ready)))
        if signing and not host.worker and when == today():
            token = (when, tuple(sorted((s, id(identity_for(host.results,s))) for s in signing)))
            rows.append(Decision(('restock-sign', token), '补货结果待签发', f'{len(signing)} 家门店已核对',
                                 '核对并签发', partial(open_daily_review, host, signing, token, sign=True),
                                 filter_members=tuple((when,s,host.states[s].get('name'),None,None) for s in signing)))
    if host.production.replacement_pending and not host.worker:
        rows.append(Decision(('restock-replace', when), '补货资料已替换', '重新核算资料已变更的门店',
                             '更新并重算', host.production.calculate))
    rows.extend(host.production_tasks.business_decisions())
    by_key = lambda h: (h['oid'], h['warehouse'])
    issues = {row.key[1:3] for row in rows if row.key[0] == 'payment-issue'}
    active_items = [item for item in host.production_tasks.items if item.state in ACTIVE]
    online_refs = {r['online']: r['ref'] for r in jst}
    active_refs = {ref for item in active_items for ref in item.order_refs}
    active_refs.update(online_refs[key] for item in active_items for key in item.jst_online if key in online_refs)
    unknown = {r['ref'] for r in jst if r['stage'] in ('IMPORT_UNKNOWN','AUDIT_UNKNOWN')}

    checking = set(getattr(getattr(host,'jst_fulfillment_runner',None),'active_online',()))
    platform = [('checking' if r['online'] in checking else slot,r) for slot,r in jst_decisions(jst, owners)]
    seen = {r['online'] for _,r in platform}
    active_heads={(h['oid'],h['warehouse']):h for h in owners}
    ready_payment = set()
    for rec in jst:
        owner=active_heads.get(rec['ref'])
        if not owner or rec['online'] in seen or rec.get('gid')!=owner.get('gid'):
            continue
        if rec['online'] in checking:
            platform.append(('checking',rec))
        elif rec.get('payment_state') in ('READY','NEEDS_REVIEW','SOURCE_UNVERIFIED'):
            ready_payment.add(rec['ref'])
    platform = primary_jst(platform, active_refs | issues)
    active_gids = {(head['oid'], head['warehouse']): head.get('gid') for head in owners}
    sessions = {record['ref'] for record in jst if record['gid'] == active_gids.get(record['ref']) or record['internal']}
    for slot, title, action in (('checking','正在核对平台原单','查看任务'),
                                ('preview','已制表待平台预览','核对原任务'),
                                ('original', '聚水潭原单结果待核', '核对原平台订单'),
                                ('submit', '聚水潭预览待提交', '核对并下单'),
                                ('review', '聚水潭订单需核对', '处理原仓单')):
        for scoped in allocation_groups(r for outcome, r in platform if outcome == slot):
            keys = tuple(r['online'] for r in scoped)
            refs = {r['ref'] for r in scoped}
            reference = tuple(sorted((r['online'], r['gid']) for r in scoped))
            rows.append(Decision((f'jst-{slot}', reference), title, f'{len(keys)} 张仓单 · 聚水潭原作业范围',
                                 action, partial(open_jst, host, keys, slot), category=working if slot=='checking' else CATEGORIES[0],
                                 notice=slot in ('original', 'submit'),risk=bool(refs & unknown), warehouse_refs=tuple(refs),
                                 filter_members=order_members(active_heads.get(r['ref'],{}) for r in scoped),
                                 search_values=(*keys, *search_orders(h for h in owners if (h['oid'], h['warehouse']) in refs))))

    occupied = active_refs | issues | {r['ref'] for _,r in platform}
    from upload_presentation import active,summary
    uploads = active(host)
    for job in reversed(tuple(uploads.values())):
        members = [h for ref,line in job.lines.items() if ref not in occupied
                   and (h:=active_heads.get(ref)) and line.matches(h)]
        if members:
            refs=tuple(by_key(h) for h in members)
            occupied.update(refs)
            # Matching refs route this screen only. The queue opens the original
            # batch, so never report a matching subset as the whole upload.
            scope = (summary(tuple(job.lines.values())) if len(refs) == len(job.lines)
                     else f'当前匹配 {len(refs)} 张 · 查看原批次的完整进度')
            rows.append(Decision(('upload-progress',job.ident),'翱象采购已授权',
                                 scope,'查看采购进度',
                                 partial(host.aoxiang_workflows.open_queue,job.ident),working,
                                 warehouse_refs=refs,filter_members=order_members(members),
                                 search_values=search_orders(members)))
    registering=getattr(getattr(host,'aoxiang_workflows',None),'authorized_previews',{})
    just_authorized={k for keys in registering.values() for k in keys}
    for job, scopes in ax_decisions(ax, owners, occupied, just_authorized=just_authorized):
        for state, items in scopes.items():
            if state == 'ready_amount' or not items:
                continue
            occupied.update(ax_ref(i) for i in items)
            kind = {'prepare': '翱象采购预览', 'upload': '翱象原采购单', 'receipt': '翱象实收'}[job['kind']]
            identity = tuple(i.get('item_id') or i['key'] for i in items)
            title, action, category = {'ready': (kind + '已完成', '查看采购预览', CATEGORIES[0]),
                                       'review': (kind + '需核对', '处理原单', CATEGORIES[0]),
                                       'waiting': (kind + '等待平台', '查看原作业', outside),
                                       'active': (kind + '正在处理', '查看原作业', working)}[state]
            scope = f'{len(items)} 张仓单'
            if state == 'ready':
                scope += f" · 采购金额 ¥{scopes['ready_amount']:,.2f}"
            rows.append(Decision(('ax', job['id'], state, identity), title, scope, action,
                                 partial(host.aoxiang_workflows.open_queue, job['id'],
                                         guided=state == 'ready' and len(items) == len(job['items'])),
                                 category, notice=state == 'ready',risk=state=='review',
                                 warehouse_refs=tuple(ax_ref(i) for i in items),
                                 filter_members=order_members(i.get('head') or i.get('basis') or {} for i in items),
                                 search_values=search_orders((i.get('head') or i.get('basis') or {} for i in items))))

    returning = [h for h in groups.get('return', ()) if by_key(h) not in occupied]
    add_orders('return', [h for h in returning if needs_person(h,'return')], '门店回传待核对', '核对门店回传', 'return')
    add_orders('return-wait', [h for h in returning if not needs_person(h,'return')],
               '等待门店回传', '查看或导入回传', 'return',category=outside)
    busy = host.production_tasks.allocation_pending
    held = [h for h in owners if h.get('stock_hold') and h.get('next')=='jst_generate'
            and by_key(h) not in busy and by_key(h) not in occupied]
    add_orders('held',held,'原库存待交接','核实占用与重新分配','jst',
               description=' · '+held[0]['note'] if len(held)==1 else ' · 终止操作须逐仓核实')
    conflict = [h for h in owners if h.get('execution_conflict') and by_key(h) not in occupied and h not in held]
    add_orders('conflict',conflict,'原任务回执冲突','核实原订单','jst')
    exclude = occupied | {by_key(h) for h in held+conflict}
    operations = [h for h in groups.get('operations', ()) if by_key(h) not in exclude]
    add_orders('operations', operations, '运营需求待确认', '核对运营需求', 'operations')
    allocation = [h for h in evidence.get('production', {}).get('allocation', ())
                  if by_key(h) not in busy and by_key(h) not in exclude]
    add_orders('allocation', allocation, '库存待分配', '准备分配预览', 'jst',
               route=partial(start_allocation, host, allocation))
    platform_ready = [h for h in evidence.get('production', {}).get('platform', ()) if by_key(h) not in sessions and by_key(h) not in exclude]
    add_orders('platform', platform_ready, '仓单分配已确认', '准备平台预览', 'jst')
    purchase = [h for h in evidence.get('production', {}).get('purchase', ()) if by_key(h) not in occupied]
    payment_issues = [h for h in purchase if (h.get('platform_tracking') or {}).get('purchase_issue_code') == 'PAYMENT_PENDING']
    if payment_issues:
        add_orders('payment-correction', payment_issues, '付款资料需核对', '处理原付款仓单', 'payment',
                   description=' · 实付数量、金额或币种需核对')
    purchase = [h for h in purchase if h not in payment_issues]
    prior = [h for h in purchase if h.get('purchase_history')]
    add_orders('purchase-history', prior, '原采购关联依据待核', '核对原采购记录', 'payment')
    add_orders('purchase', [h for h in purchase if not h.get('purchase_history')], '采购资料待核对', '核对已付款范围', 'payment')
    claimed = exclude | occupied | {by_key(h) for h in allocation + platform_ready + purchase + payment_issues}
    rechecks = [h for h in groups.get('payment', ()) if h.get('next') == 'payment'
                and h.get('cancelled_payment_hold') and by_key(h) not in claimed]
    add_orders('cancelled-payment', rechecks, '原单取消 · 付款重核', '核对原单与本轮付款', 'payment')
    claimed.update(by_key(h) for h in rechecks)
    payment = [h for h in groups.get('payment', ()) if h.get('next') in ('payment','jst_payment')
               and by_key(h) not in claimed and not (h.get('health') or {}).get('payment')]
    payable = {by_key(h):h for h in payment}
    quick = set()
    # A finance file is independent of the JST line-read. Its own approval
    # checks the identity and version again, including when readback is delayed.
    for group in allocation_groups(r for r in jst if r['ref'] in payable and r.get('internal')
                                   and not payable[r['ref']].get('present',{}).get('payment')
                                   and not payable[r['ref']].get('platform_tracking',{}).get('native_cancelled')
                                   and r['stage'] in ('IMPORTED','AUDITED') and r['gid'] == payable[r['ref']].get('gid')
                                   and r.get('batch') and payable[r['ref']].get('kind','normal_model') == 'normal_model'):
        refs = tuple(r['ref'] for r in group)
        if len(set(refs)) != len(group):
            continue
        quick.update(refs)
        keys = tuple(r['online'] for r in group)
        first = payable[refs[0]]
        scope = f"{len(group)} 张仓单 · {first.get('name') or first.get('store')} · {first.get('day','')}"
        targets = tuple(payable[ref] for ref in refs)
        retained = all(h.get('finance_review') and not h['finance_review'].get('issue') for h in targets)
        rows.append(Decision(('pay-batch', keys), '财务付款单待确认' if retained else '等待财务付款单', scope,
                             '核对并确认付款' if retained else '批量导入财务付款单',
                             partial(open_finance, host, targets, retained), notice=True, warehouse_refs=refs,
                             filter_members=order_members(payable[ref] for ref in refs),
                             search_values=(*keys, *search_orders(payable[ref] for ref in refs))))
    add_orders('payment', [h for h in payment if by_key(h) not in quick and (by_key(h) in ready_payment or needs_person(h,'payment'))], '实际付款待确认', '核对付款', 'payment')
    add_orders('payment-wait',[h for h in payment if by_key(h) not in quick and by_key(h) not in ready_payment and not needs_person(h,'payment')],
               '等待实际付款依据','查看付款资料','payment',category=outside)
    add_orders('receipts', [h for h in groups.get('receipt', ()) if by_key(h) not in occupied and needs_person(h,'receipt')],
               '实收差异待核', '核对实收', 'receipt')
    add_orders('receipt-wait', [h for h in groups.get('receipt', ()) if by_key(h) not in occupied and not needs_person(h,'receipt')],
               '已关联采购 · 等待收货', '查看采购与实收', 'receipt', category=outside)
    add_orders('finished', [h for h in owners if h.get('day') == today() and not h.get('next')],
               '今日完成仓单', '查看已完成订单', 'history', category=finished,
               route=partial(host.fulfillment.open_home, 'history', [h for h in owners if h.get('day') == today() and not h.get('next')]))
    for plan, title, version, digest, _ in console.metadata.get('policy_drafts', ()):
        rows.append(Decision(('policy-edit', plan, version, digest), '政策修订待核对', f'{title} · V{version:03d}',
                             '继续修订', partial(open_policy, host, plan)))
    for item in console.metadata.get('fetch', ()):
        if item['status'] in ('NEEDS_REVIEW', 'INTERRUPTED', 'COMPLETED_WITH_ERRORS', 'FAILED'):
            rows.append(Decision(('fetch', item['key']), '原门店采集需核对', item['scope']+' · '+item['note'],
                                 '处理原门店采集', partial(console.open_row, item)))
    for item in host.production_tasks.items:
        if item.state in ACTIVE:
            refs = set(item.order_refs)
            refs.update(online_refs[key] for key in item.jst_online if key in online_refs)
            rows.append(Decision(('work', item.id), item.title, ' · '.join(filter(None, (item.scope, item.message))),
                                 '查看原作业', item.route, working,
                                 search_values=(*item.jst_online, *search_orders(h for h in owners if by_key(h) in refs)),
                                 risk=bool(unknown & refs)))
        elif item.state in ('FAILED','PARTIAL') and item.recover:
            if isinstance(item.key, tuple) and item.key and item.key[0] == 'paid-preview':
                if item.state == 'FAILED':
                    rows.append(Decision(('retry', item.key), '实付已保存 · 采购预览未就绪',
                                         item.scope + ' · ' + item.message[:100], '原批重试预览', item.recover,
                                         notice=True, warehouse_refs=tuple(item.order_refs)))
                continue
            rows.append(Decision(('retry', item.key or item.id), item.title + '需处理', item.message,
                                 '处理原作业', item.recover))
    return rows


def open_daily_review(host, codes, token, *, sign=False):
    from scheduled_snapshots import identity_for
    from daily_signing_state import writable
    valid = [s for s, version in token[1] if id(identity_for(host.results,s)) == version
             and not host.production.fully_signed(s)]
    if host.job_day != token[0] or set(valid) != set(codes) or host.worker or not writable(host):
        host.home_console.refresh_decisions()
        return
    host.show_section(1)
    host.navigate(3)
    if sign:
        from signing_review_ui import open_review
        open_review(host, codes)
    else:
        host.open_final_list(codes=codes)


def open_policy(host, plan):
    from special_ui import open_desk

    view = open_desk(host, 'policy')
    view.select_policy(plan)
    if view.key() == plan:
        view.edit(True)


def start_allocation(host, heads):
    scope = [h for h in heads if (h['oid'], h['warehouse']) not in host.production_tasks.allocation_pending]
    host.fulfillment.open_handoff('jst', scope, allocate=True)


def open_jst(host, keys, slot):
    from jst_auto_order_ui import open_background_orders
    return open_background_orders(host, host, keys, guided=slot == 'preview', confirmation=slot == 'submit')


def open_finance(host, heads, retained):
    from finance_payments_ui import intake
    return intake(host.fulfillment.get_page('payment'), requested=heads, retained=retained)
