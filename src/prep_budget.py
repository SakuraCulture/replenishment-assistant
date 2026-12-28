"""One admission for preparation, expansion, core and durable owner receipt."""
from host_admission import Lease, MIB


SOURCE_ROW = 24*1024
CALC_ROW = 96*1024


def scheduled_limit(requested, jobs, inputs, *, automatic=False):
    """Bound simultaneous workers when all fresh inputs shrink on grouping.

    Preparation reserves 24 KiB per source row vs 96 KiB per calculated
    item. When even the row-only read budget covers expansion on every
    store, dispatch a read pair in the same pool instead of retaining two
    more mostly idle interpreters. Never infer size for an unknown source.
    This cap is additional to (not a replacement for) per-store leases.
    """
    if requested <= 2 or not jobs or inputs.dispatch_mode != 'dual':
        return requested
    # Automatic schedules may include valid older operating versions without
    # a verified post-merge count. Keep the two read slots productive without
    # spawning extra long-lived workers to absorb a short admission burst.
    # An unknown cardinality NEVER reduces a store's raw expansion lease.
    if (automatic is True and all(type(inputs.fast.get(s)) is int and
                                  0 < inputs.fast[s] <= 20000 for s in jobs) and
            any(s not in inputs.effective_sizes for s in jobs)):
        return 2
    for store in jobs:
        raw = inputs.fast.get(store)
        unique = inputs.effective_sizes.get(store)
        if not (type(raw) is int and type(unique) is int and 0 < unique <= raw <= 20000
                and unique*CALC_ROW <= raw*SOURCE_ROW):
            return requested
    return 2


class DispatchWindow:
    """Avoid retaining idle processes after *observing* a small prepared store.

    Only restrict the number in flight, never infer a count or discount a
    still-unknown lease for another store. As soon as any fully prepared
    input needs more space for calculation than for reading, allow the
    original lanes for this and all following stores. No extra process pool.
    """
    def __init__(self, ceiling, inputs, jobs):
        self.ceiling=self.lanes=ceiling
        self.raw={}
        if (ceiling>2 and getattr(inputs,'dispatch_mode',None)=='dual'
                and hasattr(inputs,'scheduled_focus') and jobs):
            sizes={s:inputs.fast.get(s) for s in jobs}
            if all(type(v) is int and 0<v<=20000 for v in sizes.values()):
                self.raw=sizes

    def observed(self, store, one):
        if not self.raw:
            return
        from prep_payload import Pinned
        pin=one.get('_pinned_input')
        raw=self.raw.get(store)
        if (not raw or not isinstance(pin,Pinned) or pin.code!=store or pin.manual is not None
                or type(pin.rows) is not int or pin.rows<=0 or pin.rows*CALC_ROW>raw*SOURCE_ROW):
            self.raw={}
            self.lanes=self.ceiling
        else:
            self.lanes=2


class Capacity:
    def __init__(self, system, inputs, active, trace):
        self.system = system
        self.inputs = inputs
        self.active = active
        self.trace = trace
        self.tickets = {}

    def __enter__(self):
        return self

    def __exit__(self,*args):
        for lease in self.tickets.values():
            lease.close()

    def done(self, store):
        if ticket:=self.tickets.pop(store,None):
            ticket.close()

    def estimate(self, store):
        source = self.inputs
        n = getattr(source,'sizes',{}).get(store,0)
        k = getattr(source,'effective_sizes',{}).get(store,n)
        expansion = 128*MIB+max(k,0)*CALC_ROW
        prep = (128*MIB+max(n,0)*SOURCE_ROW)*6//5
        return max(expansion,prep)+256*MIB

    def admit(self, store, required=None, *, ahead=False):
        # Reserve both phases in advance so a pair of ready results cannot
        # keep each other waiting for expansion. A transition never drops a lease.
        ticket=self.tickets.setdefault(store,Lease('store'))
        amount=self.estimate(store) if required is None else required+256*MIB
        why=ticket.reserve(amount,self.system,speculative=ahead)
        sample=ticket.sample
        if self.trace:
            self.trace.event(store,'grant' if not why else 'wait_reason',code='memory' if why else 'slot',
                             bytes=amount,active=sample.get('active',0),
                             physical=sample.get('physical') or 0,commit=sample.get('commit') or 0,
                             pending=sample.get('pending',0),oldest_ns=int(sample.get('oldest',0)*1e9),
                             reserved=sample.get('before',0))
        return why

    def allow_read(self,store,head):
        if store!=head and self.admit(store,ahead=True):
            return False
        sample=self.tickets[store].sample
        return sample.get('physical') is not None and sample.get('commit') is not None
