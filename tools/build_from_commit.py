"""Build an immutable Git archive without touching unrelated working-tree files.

New build/delivery directories only. Both Windows entry points verify native JST XLS support.
"""
import argparse,hashlib,json,os,re,subprocess,sys,zipfile,shutil
from datetime import datetime
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--commit',default='HEAD')
    parser.add_argument('--build-id',required=True)
    parser.add_argument('--output-root',type=Path,default=ROOT)
    parser.add_argument('--aoxiang-dependencies',type=Path,default=ROOT/'components/aoxiang')
    parser.add_argument('--package-label',help='简短改动名称，生成补货助手_<版本>_<构建>_<改动>.zip')
    a=parser.parse_args()
    if not re.fullmatch('[a-zA-Z0-9_-]+',a.build_id):raise ValueError('Invalid build id')
    if a.package_label is not None and not re.fullmatch(r'[\w-]{1,40}',a.package_label):
        raise ValueError('交付包改动名称须为1至40个文字、数字、横线或下划线')
    commit=subprocess.check_output(['git','rev-parse','--verify',a.commit+'^{commit}'],cwd=ROOT,text=True).strip()
    raw=subprocess.check_output(['git','show',commit+':src/version.json'],cwd=ROOT)
    version=json.loads(raw)['version']
    output=a.output_root.resolve()
    build=output/f'build_{version}_{a.build_id}';dist=output/f'交付_{version}_{a.build_id}'
    package=output/f'补货助手_{version}_{a.build_id}_{a.package_label}.zip' if a.package_label else None
    if build.exists() or dist.exists() or package and package.exists():raise FileExistsError('Build id exists; choose another id')
    build.mkdir();archive=build/'source.zip';source=build/'source'
    subprocess.run(['git','archive','--format=zip','-o',str(archive),commit],cwd=ROOT,check=True)
    with zipfile.ZipFile(archive) as z:z.extractall(source)
    info={'source_commit':commit,'build_id':a.build_id,'version':version,'built_at':datetime.now().astimezone().isoformat(),'source_archive_sha256':hashlib.sha256(archive.read_bytes()).hexdigest(),'source_mode':'immutable git archive; no working-tree overlay'}
    env=os.environ.copy();env['PATH']=os.environ['WINDIR']+';'+str(Path(os.environ['WINDIR'])/'System32')+';'+str(Path(sys.executable).parent)
    checker=[sys.executable,str(ROOT/'tools/jst_xls_build_check.py')]
    environment_report=build/'jst-xls-environment.json'
    subprocess.run([*checker,'environment',str(source/'requirements-win-amd64.lock'),'--report',str(environment_report)],
                   cwd=source,env=env,check=True)
    component=source/'components/aoxiang'
    if component.exists():
        # Execute the bundler from the same immutable archive as the application.
        sys.path.insert(0,str(source/'tools'))
        import aoxiang_bundle
        staged=build/'aoxiang-component'
        info['aoxiang']=aoxiang_bundle.stage(component,a.aoxiang_dependencies,staged,source_commit=commit,app_version=version)
    jst_source=source/'components/jst_catalog'
    if jst_source.exists():
        import jst_catalog_bundle
        jst_staged=build/'jst-catalog-component'
        info['jst_catalog']=jst_catalog_bundle.stage(jst_source,staged,jst_staged,source_commit=commit,app_version=version)
    (build/'build_info.json').write_text(json.dumps(info,ensure_ascii=False,indent=2),encoding='utf-8')
    cmd=[sys.executable,'-m','PyInstaller','--clean','--windowed','--onedir','--noupx','--name','补货助手','--icon',str(source/'src/app.ico')]
    for module in ('xlrd','xlwt','xlutils.copy'):cmd+=['--hidden-import',module]
    smoke_hooks=source/'tools/pyinstaller_hooks'
    if smoke_hooks.is_dir():cmd+=['--additional-hooks-dir',str(smoke_hooks)]
    if jst_source.exists():cmd+=['--runtime-hook',str(source/'tools/catalog_validate_rthook.py')]
    for path in [source/'src/default_config.json',source/'src/default_must_sell.json',source/'src/version.json',build/'build_info.json',source/'src/app.ico']:cmd+=['--add-data',str(path)+';.']
    for name in ('jst-delivery-profile-template.xlsx','jst-order-template.xls'):
        template=source/'src'/name
        if template.is_file():cmd+=['--add-data',str(template)+';.']
    for name in ['numpy','pandas','matplotlib','scipy','IPython','lxml','tkinter']:cmd+=['--exclude-module',name]
    cmd+=['--distpath',str(dist),'--workpath',str(build/'work'),'--specpath',str(build),str(source/'src/app.py')]
    (build/'command.json').write_text(json.dumps(cmd,ensure_ascii=False,indent=2),encoding='utf-8')
    with (build/'build.log').open('w',encoding='utf-8') as log:
        subprocess.run(cmd,cwd=source,env=env,stdout=log,stderr=log,check=True)
        app_dir=dist/'补货助手'
        xls_report=app_dir/'聚水潭制表打包校验.json'
        subprocess.run([*checker,'executable',str(app_dir/'补货助手.exe'),'--environment-report',str(environment_report),
                        '--report',str(xls_report)],cwd=source,env=env,check=True)
        if (source/'src/automation_bridge.py').exists():
            bridge=[sys.executable,'-m','PyInstaller','--clean','--console','--onedir','--noupx','--name','补货助手AI接口',
                    '--add-data',str(source/'src/version.json')+';.', '--add-data',str(build/'build_info.json')+';.',
                    '--distpath',str(build/'bridge-dist'),'--workpath',str(build/'bridge-work'),'--specpath',str(build),str(source/'src/automation_bridge.py')]
            subprocess.run(bridge,cwd=source,env=env,stdout=log,stderr=log,check=True)
            shutil.copytree(build/'bridge-dist/补货助手AI接口',dist/'补货助手/AI接口')
        if (source/'src/automation_launcher.py').exists():
            launcher=[sys.executable,'-m','PyInstaller','--clean','--console','--onefile','--noupx','--name','补货助手AI启动器',
                '--distpath',str(build/'launcher-dist'),'--workpath',str(build/'launcher-work'),'--specpath',str(build),str(source/'src/automation_launcher.py')]
            subprocess.run(launcher,cwd=source,env=env,stdout=log,stderr=log,check=True)
            (dist/'补货助手/AI入口').mkdir()
            shutil.copy2(build/'launcher-dist/补货助手AI启动器.exe',dist/'补货助手/AI入口/补货助手AI启动器.exe')
        if component.exists():
            target=dist/'补货助手/_internal/components/aoxiang'
            shutil.copytree(staged,target)
            aoxiang_bundle.verify(target)
        if jst_source.exists():
            shutil.copytree(jst_staged,dist/'补货助手/_internal/components/jst_catalog')
        subprocess.run([sys.executable,str(source/'prepare_delivery.py'),'--delivery',str(dist/'补货助手')],cwd=source,env=env,stdout=log,stderr=log,check=True)
    if package:
        partial=build/'delivery.zip.partial'
        with zipfile.ZipFile(partial,'x',compression=zipfile.ZIP_DEFLATED) as z:
            for path in sorted(dist.rglob('*')):
                if path.is_file():z.write(path,path.relative_to(dist).as_posix())
        with zipfile.ZipFile(partial) as z, z.open('补货助手/补货助手.exe') as stream:
            approved=json.loads(xls_report.read_text(encoding='utf-8'))['main_exe']['sha256']
            if hashlib.file_digest(stream,'sha256').hexdigest()!=approved:
                raise ValueError('ZIP 内的补货助手.exe 与通过聚水潭 XLS 检查的文件不同')
        partial.rename(package)
    print(json.dumps({'delivery':str(dist),'package':str(package) if package else None,
                      'source_commit':commit,'log':str(build/'build.log'),'jst_xls_check':str(xls_report)},ensure_ascii=False))


if __name__=='__main__':main()
