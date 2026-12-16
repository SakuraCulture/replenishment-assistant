"""A read-only clock for the existing workers. It never schedules or resumes work."""
from __future__ import annotations

from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
import math
from statistics import median
import threading
import time

_CALLBACK = ContextVar('progress_observer',default=None)
STAGES = ('calc','export','return','issue','stock','allocate','sheet','preview','import','query',
          'finance','pay','prepare','upload','receipt')
POOLS = ('SD','HB','mixed','stores','local')
MIN_SAMPLES = 10


@contextmanager
def listening(callback):
    """Attach to the current worker only. No changes to its actual API results."""
    token = _CALLBACK.set(callback)
    try:
        yield
    finally:
        _CALLBACK.reset(token)


def report(kind, **fields):
    callback = _CALLBACK.get()
    if callback is not None:
        try:
            callback({'kind':kind, **fields})
        except Exception:
            # No instrumentation error can turn a committed result into a retry.
            logging.exception('作业进度通知失败，业务结果保持不变')


def committed_job(job):
    if _CALLBACK.get() is not None:
        try:
            from work_feedback import ax_facts
            from upload_presentation import capture
            report('job',facts=ax_facts(job),upload=capture(job))
        except Exception:
            logging.exception('无法汇总作业进度，请查看原批明细')


def duration(value):
    value=max(0,int(value))
    if value<60:
        return f'{value} 秒'
    mins,s=divmod(value,60)
    return f'{mins} 分 {s:02d} 秒'


def clock_text(timestamp):
    return time.strftime('%H:%M:%S',time.localtime(timestamp))


def close_size(left,right):
    return (left==right or min(left,right)>0 and max(left,right)<=min(left,right)*1.6)


class Rates:
    """Bounded machine-local sample store. No order or store identifiers."""
    def __init__(self):
        self._samples=deque(maxlen=2048)
        self._lock=threading.Lock()

    def remember(self,stage,pool,total,rows,seconds):
        if (stage not in STAGES or pool not in POOLS or type(total) is not int or not 1<=total<=10000000
                or type(rows) is not int or not 0<=rows<=100000000
                or type(seconds) not in (int,float) or not .01<=seconds<=86400):
            return
        with self._lock:
            self._samples.append((stage,pool,total,rows,seconds/total))

    def similar(self,stage,pool,total,rows):
        with self._lock:
            candidates=[s for st,w,n,r,s in self._samples
                        if st==stage and pool==w and close_size(total,n) and close_size(rows,r)]
        return candidates[-32:]


LOCAL_RATES=Rates()


def interval(rates, recent, remaining):
    """A range for a single homogeneous automatic stage, never for an entire order."""
    if len(rates)<MIN_SAMPLES or len(recent)<2 or remaining<=0:
        return None
    h = sorted(rates)
    middle = median(h)
    run = median(recent[-5:])
    if (min(middle,run)<=0 or max(middle,run)>2*min(middle,run)
            or any(not .4*middle<=t<=2.2*middle for t in recent[-2:])
            or h[len(h)*9//10]>3*h[len(h)//10]):
        return None
    # An upload batch can finish dispatch before its cheaper lookups. Never
    # use that fixed setup cost to raise a faster observed lower bound.
    lo = .9*min(run,recent[-1],h[len(h)//10])
    hi = 1.2*(.6*max(run,recent[-1])+.4*h[len(h)*9//10])
    return remaining*lo,remaining*hi


def combined(waves):
    """Serial waves of parallel pools. An unknown pool makes the total unknown."""
    if not waves or any(not wave or any(r is None for r in wave) for wave in waves):
        return None
    return tuple(sum(max(r[k] for r in wave) for wave in waves) for k in (0,1))


def emit_record(**row):
    try:
        import performance_log
        if performance_log._current is not None:
            performance_log._current.emit('work.timing',**row)
    except Exception:
        logging.exception('未能记录作业用时')


@dataclass
class Pulse:
    """Mutation is confined to the GUI thread. Read-only rendering is idempotent."""
    created: float
    stage: str=''
    pool: str=''
    rows: int=0
    rates: Rates=field(default_factory=lambda: LOCAL_RATES,repr=False)
    mode: str='queue'
    reason: str=''
    unit: str='张'
    label: str='已处理'
    started: float|None=None
    ended: float|None=None
    response_at: float|None=None
    queried_at: float|None=None
    next_check: float|None=None  # actual wall clock timestamp from the scheduler
    advanced_at: float|None=None
    current: int=0
    total: int=0
    summary: str=''
    detail: tuple=()
    waiting: str=''
    seen: set=field(default_factory=set,repr=False)
    seconds: Counter=field(default_factory=Counter)
    costs: list=field(default_factory=list,repr=False)
    forecasts: list=field(default_factory=list)
    prediction: tuple|None=None
    comparable: bool=True
    serial: int=0

    def __post_init__(self):
        self.changed_at=self.created
        self.count_at=self.created
        self.origins={}

    def times(self,now):
        elapsed=self.seconds.copy()
        elapsed[self.mode]+=max(0,(now if self.ended is None else self.ended)-self.changed_at)
        return elapsed

    def beat(self,now,*,query=False):
        if self.ended is not None:
            return
        self.response_at=now
        if query:
            self.queried_at=now

    def enter(self,mode,now,reason='',*,next_check=None):
        if self.ended is not None:
            return
        if mode!=self.mode:
            self.seconds[self.mode]+=max(0,now-self.changed_at)
            self.mode=mode
            self.changed_at=now
        if self.started is None and mode in ('run','platform'):
            self.started=self.count_at=now
        if mode in ('recover','resource','platform','manual','arrival','stop'):
            self.prediction=None
            self.costs.clear()
            self.count_at=now
            if mode in ('recover','stop','manual','arrival'):
                self.comparable=False
        self.reason=reason
        self.next_check=next_check

    def advance(self,key,now):
        """Only called with a committed fact, a new platform milestone or a measured count."""
        if self.ended is not None or key in self.seen:
            return False
        self.seen.add(key)
        self.advanced_at=now
        self.serial+=1
        return True

    def measure(self,current,total,now,*,label=None,unit=None):
        self.beat(now)
        if self.ended is not None or not total or not 0<=current<=total:
            return
        if self.total and self.total!=total:
            # A later phase has different units. Never combine both denominators.
            self.current=0
            self.count_at=now
            self.comparable=False
            self.costs.clear()
            self.prediction=None
        self.total=total
        if label:
            self.label=label
        if unit:
            self.unit=unit
        if current<=self.current:
            return
        self.advance(('count',total,current),now)
        took=(now-self.count_at)/(current-self.current)
        self.current,self.count_at=current,now
        self.prediction=None
        if self.mode!='run' or not self.comparable or not self.pool or not self.stage:
            return
        self.costs.append(took)
        estimate=interval(self.rates.similar(self.stage,self.pool,total,self.rows),self.costs,total-current)
        if estimate and estimate[1]>=1:
            self.prediction=(now,*estimate)
            self.forecasts.append((current,now,*estimate))

    def finish(self,now,*,success):
        if self.ended is not None:
            return
        self.ended=now
        for sub in self.origins.get('pools',{}).values():
            sub.finish(now,success=False)
        self.next_check=None
        self.prediction=None
        if not self.stage or not self.pool:
            return
        completed=success and self.total and self.current==self.total
        run=self.times(now)['run']
        if completed and self.comparable and self.mode=='run':
            self.rates.remember(self.stage,self.pool,self.total,self.rows,run)
            emit_record(stage=self.stage,pool=self.pool,total=self.total,rows=self.rows,seconds=round(run,3))
        if completed and self.forecasts:
            # Keep a bounded set of checkpoints even for a very large calculation.
            for current,at,lo,hi in self.forecasts[::max(1,math.ceil(len(self.forecasts)/6))]:
                emit_record(stage=self.stage,pool=self.pool,total=self.total,rows=self.rows,current=current,
                            min_seconds=round(lo,3),max_seconds=round(hi,3),actual_seconds=round(now-at,3))

    def quiet(self,now):
        return max(0,(now if self.ended is None else self.ended)-
                   (self.advanced_at if self.advanced_at is not None else self.created))

    def estimate(self,now):
        if self.mode!='run' or self.ended is not None:
            return None
        if self.origins.get('pools'):
            wave=[sub.estimate(now) for sub in self.origins['pools'].values() if sub.ended is None]
            return combined([wave])
        if not self.prediction:
            return None
        at,lo,hi=self.prediction
        passed=now-at
        if passed>=hi or self.quiet(now)>=15:
            return None
        return max(0,lo-passed),hi-passed

    def count_text(self):
        if self.summary:
            return self.summary
        if self.total:
            return f'{self.label} {self.current}/{self.total} {self.unit} · 剩余 {self.total-self.current} {self.unit}'
        return ''

    def timing(self,now,*,alive=None,wall=None):
        elapsed=duration((self.ended if self.ended is not None else now)-self.created)
        text='已用 '+elapsed
        if self.ended is not None or self.mode in ('manual','arrival'):
            return text
        quiet=self.quiet(now)
        result=self.estimate(now)
        if result:
            text+=f' · 本阶段约剩 {math.floor(result[0])}–{math.ceil(result[1])} 秒'
        elif self.next_check is not None:
            due=(time.time() if wall is None else wall)>=self.next_check
            text+=' · '+('已到检查时间，等待结果' if due else '下次检查 '+clock_text(self.next_check))
        elif self.mode=='queue':
            text+=' · 排队 '+duration(now-self.changed_at)
        elif self.mode=='resource':
            text+=' · 等待资源 '+duration(now-self.changed_at)
        elif self.mode=='platform':
            text+=' · 平台未给出完成时间'
        elif self.mode=='stop':
            text+=' · 正在安全停止'
        else:
            text+=' · 暂无法估时'
        if quiet>=15:
            text+=' · '+duration(quiet)+' 无新结果'
        if quiet>=30:
            last='尚未返回' if self.queried_at is None else clock_text(
                (time.time() if wall is None else wall)-(now-self.queried_at))
            text+=' · 最近查回 '+last
        if quiet>=60:
            text+=' · '+('作业线程在运行' if alive else '运行状态待核')
        if quiet>=120:
            text+=' · 耗时较长，可查看已办明细'
        return text
