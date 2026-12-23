"""Keep the distinction between a frozen empty rule set and preparation not yet begun."""
from __future__ import annotations

from copy import deepcopy

OPTIONAL = ('holiday_scenes', 'daily_policies', 'product_holding')


def pack(settings, profile, prepared, uncertain):
    status = {s: ('frozen' if s in prepared else 'legacy' if s in uncertain else 'pending')
              for s in settings}
    return {'settings': settings, 'profile': profile, 'preparation': status}


def restore(resume, states):
    settings = resume['settings']
    if 'preparation' not in resume:
        # Older drafts saved the settings but no completion flag. A calculation
        # start or a captured rule proves that all optional sources were read.
        frozen = {s for s, cfg in settings.items()
                  if states[s].get('started_at') or 'supply_exceptions' in cfg or any(key in cfg for key in OPTIONAL)}
        return frozen, settings.keys() - frozen
    flags = resume['preparation']
    if (not isinstance(flags, dict) or any(flags.get(s) not in ('frozen', 'legacy', 'pending')
                                           for s in settings)):
        raise ValueError('原作业的规则冻结信息不完整，请恢复原草稿后继续')
    return ({s for s in settings if flags[s] == 'frozen'},
            {s for s in settings if flags[s] == 'legacy'})


def prepare(path, batch, fresh, uncertain, day):
    from policy_progress import attach
    # Never mutate an unproven historical basis while checking it.
    jobs = {s: deepcopy(batch[s]) if s in uncertain else batch[s] for s in fresh}
    attach(path, jobs, day)
    for s in jobs.keys() & set(uncertain):
        if 'supply_exceptions' not in batch[s]:
            jobs[s].pop('supply_exceptions', None)
    changed = [s for s in fresh if s in uncertain and jobs[s] != batch[s]]
    if changed:
        raise ValueError('旧草稿缺少规则冻结记录，现有活动、政策或经营策略与原快照不一致。'
                         '请核实原依据或明确重算相关门店 · ' + '、'.join(changed[:8]))
