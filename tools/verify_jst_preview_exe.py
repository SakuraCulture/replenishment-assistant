"""Run an immutable one-click sample through isolated Windows workbench sessions."""
from argparse import ArgumentParser
import os
from pathlib import Path
import shutil
import sys

from verify_jst_one_click_exe import ROOT, read, run_exe, sha, write


def replay(folder, sample, phases, exe=None):
    command = [sys.executable,str(ROOT/'src/app.py')]
    meta = None
    if exe:
        assert exe.name=='补货助手.exe'
        meta = read(exe.parent/'_internal/build_info.json')
        command = [str(exe)]
    if sample:
        assert not folder.exists(),folder
        spec = read(sample/'synthetic.json')
        assert spec['case']=='jst-review' and spec['synthetic'] and not spec['live_platform']
        shutil.copytree(sample,folder)
    else:
        from jst_preview_sample import make
        make(folder)
    records=[]
    for phase in phases:
        print('START',folder,phase,flush=True)
        report,record = run_exe(command,folder,phase,meta)
        record.update(phase=phase,version=meta,exe_sha256=sha(exe) if exe else None)
        records.append(record)
        print(phase,record['seconds'],report['checks'],flush=True)
        db=folder/'settings/workbench.sqlite3'
        assert not (db.parent/'workbench.sqlite3-wal').exists()
        shutil.copyfile(db,folder/(phase+'-snapshot.sqlite3'))
    write(folder/'runs.json',records)


if __name__=='__main__':
    parser=ArgumentParser()
    parser.add_argument('--sample',type=Path)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--exe',type=Path)
    parser.add_argument('phases',nargs='+')
    args=parser.parse_args()
    replay(args.out.resolve(),args.sample,args.phases,args.exe)
