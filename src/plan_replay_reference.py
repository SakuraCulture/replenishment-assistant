"""Shared frozen-input check. Portable to the r107 reference environment."""
from copy import deepcopy
from pathlib import Path

def compare(folder):
    from scheduled_smoke import fixture
    import parameter_schema as schema
    import replenishment_plans as plans
    import parameter_presets as pp
    import parameter_maintenance as pm
    import batch_service as bs
    import priority_list as pr
    import admission
    import work_repository as wr
    from workbench_actions import record_settings,plan_record
    root=Path(folder)
    legacy,catalogs,manifest=fixture(root,('A','B','C'))
    work=wr.Repository(root)
    stores=work.stores()
    custom=schema.standard()
    custom['warehouses']['山东仓']=[13,3]
    common=pp.save(work,'方案',custom)
    notes=deepcopy(legacy['stores'])
    for row in notes:row['preset_id']=None
    r=plans.Repository(work.path)
    plain=r.save(dict(name='跟随',config=schema.standard(),parameter_mode=pp.MODE,stores=notes))
    public=r.save(dict(name='公共',config=schema.standard(),parameter_mode=pp.MODE,
                       stores=[dict(x,preset_id=common['id']) for x in notes]))
    paths=[f['file'] for f in manifest['files']]
    frozen=root.parent/'reference'
    if (frozen/'A.xlsx').exists():
        from warehouse_catalog import import_catalog
        paths=[frozen/(s+'.xlsx') for s in stores]
        catalogs={wh:import_catalog(frozen/(wh+'.xlsx'),wh) for wh in catalogs}
    loaded=bs.load(paths,catalogs)
    profile=pr.catalog_profile(catalogs)
    response={}
    for label,plan in [('无计划',None),('原模式',legacy),('无调整',plain),('公共方案',public)]:
        items={}
        if plan:plan=pp.freeze(plan,work)
        for s in ('A','B','C'):
            rec=plan_record(plan,stores[s],pm.mapping_snapshot(work.path),s) if plan else stores[s]
            job=record_settings(rec,profile,catalogs,admission.snapshot(work.path,s))
            data=bs.calculate_store(loaded,s,job,profile)
            items[s]=dict(warehouses=job['warehouses'],config=job['parameter_config'],route=job['supply_route'],
                          budget=job['budget'],rows=data['rows'])
        response[label]=items
    return response
