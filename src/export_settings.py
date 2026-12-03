"""Local UI preference only; never part of model/job/order fingerprints."""
import json
import os
import tempfile
from pathlib import Path
from typing import NamedTuple

FILENAME = 'export_settings.json'
READ_ONLY = 'read_only'
QUANTITY_ONLY = 'quantity_only'
UNPROTECTED = 'unprotected'
ISSUED_SHEETS = {
    '本月新品': READ_ONLY,
    '往期新品': QUANTITY_ONLY,
    '中心仓动销补货清单': UNPROTECTED,
}
DEFAULT_ISSUED_PROTECTION = {'lock_structure': True, **ISSUED_SHEETS}
LEGACY_ISSUED_PROTECTION = {**DEFAULT_ISSUED_PROTECTION, '中心仓动销补货清单': QUANTITY_ONLY}


def validate_issued_protection(protection):
    modes = (READ_ONLY, QUANTITY_ONLY, UNPROTECTED)
    if (not isinstance(protection, dict) or protection.keys() != DEFAULT_ISSUED_PROTECTION.keys()
            or type(protection['lock_structure']) is not bool
            or any(protection[sheet] not in modes for sheet in ISSUED_SHEETS)):
        raise ValueError('签发单保护设置格式不正确，请在导出设置重新保存')
    return protection.copy()

class Preferences(NamedTuple):
    directory: str = ''
    monthly_new_sheet_editable: bool = False
    issued_protection: dict | None = None


def load_preferences(path):
    try: value = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except FileNotFoundError: return Preferences()
    except (OSError, ValueError) as exc: raise ValueError('默认导出位置配置无法读取：' + str(exc)) from exc
    if not isinstance(value, dict) or type(value.get('schema')) is not int or value['schema'] != 1 or not isinstance(value.get('default_export_directory'), str):
        raise ValueError('默认导出位置配置格式不正确')
    directory = value['default_export_directory']
    if directory and not Path(directory).is_absolute(): raise ValueError('默认导出位置必须是绝对路径')
    protection = validate_issued_protection(value['issued_protection']) if 'issued_protection' in value else None
    return Preferences(directory, value.get('monthly_new_sheet_editable') is True, protection)


def load(path):
    return load_preferences(path).directory


def monthly_new_sheet_editable(database):
    try:
        return load_preferences(Path(database).parent / FILENAME).monthly_new_sheet_editable
    except ValueError:
        return False

def issued_protection_for(database):
    return load_preferences(Path(database).parent / FILENAME).issued_protection or DEFAULT_ISSUED_PROTECTION.copy()


def validate(directory, writable=False):
    if not directory: return ''
    p = Path(directory)
    if not p.is_absolute(): raise ValueError('请选择或填写完整的文件夹路径')
    if not p.is_dir(): raise ValueError('导出文件夹不存在或不可访问，请重新选择：' + str(p))
    if writable:
        try:
            with tempfile.TemporaryFile(prefix='.replenishment-write-check-', dir=p): pass
        except OSError as exc: raise ValueError('导出文件夹不可写，请选择其它位置：' + str(p)) from exc
    return str(p.resolve())

def save(path, directory, *, monthly_new_sheet_editable=False, issued_protection=None):
    directory = validate(directory.strip(), writable=True)
    path = Path(path)
    if issued_protection is None:
        issued_protection = load_preferences(path).issued_protection
    value = {'schema': 1, 'default_export_directory': directory,
             'monthly_new_sheet_editable': monthly_new_sheet_editable is True}
    if issued_protection is not None:
        value['issued_protection'] = validate_issued_protection(issued_protection)
        value['monthly_new_sheet_editable'] = issued_protection['本月新品'] != READ_ONLY
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.'+path.name+'-', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write('\n'); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally: Path(tmp).unlink(missing_ok=True)
    return directory
