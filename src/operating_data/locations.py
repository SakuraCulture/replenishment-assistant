"""Resolve prior business paths inside a verified copy, even with the old drive online."""
from __future__ import annotations
import json
from pathlib import Path

from .audit import ReviewRequired,checked_file,file_digest,token

MARKER='.restore-verified.json'


def seal(report):
    return token('closed-restore/1',report['id'],report['origins'],report['external'],report['external_sha'])


def valid_absolute(value):
    return (isinstance(value,str) and Path(value).is_absolute() and '..' not in Path(value).parts
            and not value.startswith(('\\\\','//')) and ':' not in value[len(Path(value).anchor):])


def metadata(root):
    marker=Path(root).parent/MARKER
    if not marker.exists() and not marker.is_symlink():
        return None
    try:
        if checked_file(marker).stat().st_size>128*1024**2:
            raise ReviewRequired('恢复位置清单过大')
        report=json.loads(marker.read_text('utf8'))
        if (not isinstance(report['origins'],list) or not report['origins']
                or not all(valid_absolute(p) for p in report['origins'])
                or not isinstance(report['external'],dict)):
            raise ReviewRequired('原资料位置或目录外依赖清单不符')
        if 'location_sha' in report or 'external_sha' in report:
            if (report['location_sha']!=seal(report)
                    or set(report['external_sha'])!=set(report['external'])):
                raise ReviewRequired('恢复位置清单校验未通过，请恢复原批次')
        seen=set()
        for key,relative in report['external'].items():
            p=Path(key)
            if (not valid_absolute(key) or not p.name or p in seen
                    or relative!='external/'+token(key)+'/'+p.name):
                raise ReviewRequired('目录外文件映射不完整或位置重复')
            seen.add(p)
        return report
    except (KeyError,TypeError,UnicodeError,json.JSONDecodeError) as exc:
        raise ReviewRequired('恢复位置清单不完整，未使用旧目录') from exc


def external_copy(root,report,key):
    target=Path(root).parent/report['external'][key]
    checked_file(target)
    if 'external_sha' in report and file_digest(target)!=report['external_sha'][key]:
        raise ReviewRequired('恢复副本中的目录外文件摘要有变化，请按原批次核对')
    return target


def restored_path(root,path):
    """Return None only for paths outside both the recorded roots and dependency list."""
    report=metadata(root)
    if not report or not path.is_absolute():
        return None
    for key in report['external']:
        if Path(key)==path:
            return external_copy(root,report,key)
    aliases=[root,*map(Path,report['origins'])]
    if any(path.is_relative_to(k) for k in aliases):
        from .catalog import mapped
        return mapped(root,path,aliases=aliases)
    return None
