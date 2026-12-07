"""Verify the build interpreter and the main EXE used for native JST order sheets."""
import argparse
import hashlib
from importlib import import_module, metadata
import json
from pathlib import Path
import re
import sys


PACKAGES = ('xlrd', 'xlwt', 'xlutils')


def check_environment(lock):
    pins = {}
    for line in lock.read_text(encoding='utf-8-sig').splitlines():
        match = re.fullmatch(r'(xlrd|xlwt|xlutils)==([^\s*;#]+)(?:\s+.*)?', line.strip(), re.IGNORECASE)
        if match:
            name, version = match.groups()
            name = name.lower()
            if name in pins:
                raise ValueError(f'锁文件重复指定 {name}')
            pins[name] = version
    errors = []
    installed = {}
    for name in PACKAGES:
        if name not in pins:
            errors.append(f'锁文件缺少 {name} 的精确版本')
            continue
        try:
            installed[name] = metadata.version(name)
            if installed[name] != pins[name]:
                errors.append(f'{name} 版本不符，要求 {pins[name]}，实际 {installed[name]}')
            import_module(name)
        except metadata.PackageNotFoundError:
            errors.append(f'构建环境缺少 {name}，锁定版本 {pins[name]}')
        except Exception as exc:
            errors.append(f'{name} 导入失败：{exc}')
    try:
        from xlutils.copy import copy
        if not callable(copy):
            errors.append('xlutils.copy.copy 无法调用')
    except Exception as exc:
        errors.append(f'from xlutils.copy import copy 导入失败：{exc}')
    if errors:
        raise ValueError('；'.join(errors))
    return {'interpreter': sys.executable, 'locked_versions': pins, 'installed_versions': installed,
            'copy_import': 'from xlutils.copy import copy'}


def check_executable(exe):
    from PyInstaller.archive.readers import CArchiveReader, PKG_ITEM_PYZ
    from PyInstaller.loader.pyimod01_archive import PYZ_ITEM_MODULE, PYZ_ITEM_PKG

    outer = CArchiveReader(str(exe))
    required = {**dict.fromkeys(PACKAGES, PYZ_ITEM_PKG), 'xlutils.copy': PYZ_ITEM_MODULE}
    found = {}
    archives = {}
    for member, entry in outer.toc.items():
        if entry[-1] != PKG_ITEM_PYZ:
            continue
        inner = outer.open_embedded_archive(member)
        archives[member] = sorted(n for n in inner.toc if n.split('.', 1)[0] in PACKAGES)
        for name, kind in required.items():
            if name in inner.toc and inner.toc[name][0] == kind and inner.extract(name, raw=True):
                found[name] = member
    missing = [name for name in required if name not in found]
    if missing:
        raise ValueError(f'{exe.name} 内嵌模块缺少或不可读：' + '、'.join(missing))
    with exe.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return {'file': exe.name, 'sha256': digest, 'required_entries': found, 'embedded_modules': archives}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='mode', required=True)
    pre = modes.add_parser('environment')
    pre.add_argument('lock', type=Path)
    post = modes.add_parser('executable')
    post.add_argument('exe', type=Path)
    post.add_argument('--environment-report', type=Path)
    for mode in (pre, post):
        mode.add_argument('--report', type=Path)
    args = parser.parse_args()
    try:
        if args.mode == 'environment':
            result = check_environment(args.lock)
        else:
            result = {'main_exe': check_executable(args.exe)}
            if args.environment_report:
                result['build_environment'] = json.loads(args.environment_report.read_text(encoding='utf-8'))
        rendered = json.dumps(result, ensure_ascii=False, indent=2)
        if args.report:
            args.report.write_text(rendered + '\n', encoding='utf-8')
        else:
            print(rendered)
    except Exception as exc:
        parser.exit(1, f'聚水潭 XLS 打包检查失败（{args.mode}）：{exc}\n')


if __name__ == '__main__':
    main()
