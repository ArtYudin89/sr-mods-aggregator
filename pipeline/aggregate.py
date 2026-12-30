#!/usr/bin/env python3
"""Space Rangers HD — пайплайн агрегации модов (схема units/camps).

Полный цикл на один заход:
  скачать download-units (файлы/папки Google Drive) -> распаковать ->
  классифицировать файлы код/ассет -> .scr через декомпилятор -> RSON ->
  разложить в репозиторий по лагерям -> content-addressed манифест ассетов ->
  (опц.) git commit + GitHub Release с код-треком по лагерям.

Стратегия релизов (гибрид):
  * КОД-трек  — маленькие частые релизы: .scr + .rson + мелкие CFG (per camp).
  * АССЕТ-трек — большие редкие; манифест 'путь->sha256' пишется сразу
    (дедуп между лагерями, future-ready под лаунчер). Сами байты ассетов
    в этот заход НЕ заливаются — только учитываются в манифесте.

Идемпотентность: state/lock.json по sha256 архива/папки. Не изменился — пропуск.

Примеры:
  python pipeline/aggregate.py --only drkles_mod          # один юнит
  python pipeline/aggregate.py --camp redux --no-download  # лагерь из cache/
  python pipeline/aggregate.py --commit                    # + git commit
  python pipeline/aggregate.py --release                   # + GitHub Release (код-трек)
"""
import argparse
import fnmatch
import hashlib
import ntpath
import posixpath
import re
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

REPO = Path(__file__).resolve().parent.parent
CONFIG = REPO / 'mods.config.json'
LOCK = REPO / 'state' / 'lock.json'
CACHE = REPO / 'cache'
EXTRACT = REPO / '_extract'
RSON_TMP = REPO / '_rson_tmp'
DIST = REPO / 'dist'
MODS = REPO / 'mods'
# Сбои юнитов за прогон (не коммитится: /state/*.log). Шаги workflow — отдельные запуски
# aggregate.py, каждый дописывает сюда; notify.py summary шлёт итог в Telegram. Раньше сбой
# только печатался, прогон оставался зелёным и до Артёма не доходил (аудит F1015-A2-2).
FAILURES = REPO / 'state' / 'failures.log'
# Находки проверки содержимого по юнитам (check_content) — последняя проверка каждого.
CONTENT_REPORT = REPO / 'state' / 'content_check.json'

SEVENZIP = r'C:\Program Files\7-Zip\7z.exe'

# «Дата разработчика» (mtime в манифестах/каталоге) ВРЕМЕННО ОТКЛЮЧЕНА.
# Причина: _extract_zip_cp866 не восстанавливает mtime из архива (info.date_time),
# поэтому распакованные файлы получают время РАСПАКОВКИ, и почти все моды
# застампливались датой прогона вместо реальной даты автора → игроки видели у всех
# модов одинаковую свежую дату. Пока False — манифесты пишутся без mtime, лаунчер
# грациозно откатывается на дату файлов на диске (_dev_date=None).
# ПЛАН B ВЫПОЛНЕН: _extract_zip_cp866 восстанавливает mtime из info.date_time,
# 7z/innounp/rclone-copy дату держат сами → dev-mtime снова достоверна.
EMIT_DEV_MTIME = True

# Фикс-юнит -> родительский юнит, поверх которого он накладывается (нерегулярные
# имена; можно переопределить в config через unit['fix_parent']). Используется и при
# сборке packs.json (тиры), и при сворачивании фикс-оверлеев в дескрипторы родителя.
FIX_PARENT = {
    'redux_fixes': 'redux_base_installer',
    'original_fixes': 'original_installer',
    'reflection_fixes': 'reflection_installer',
    'community_fixes': 'community_mods',
    'universe_fixes_130325': 'universe_community',
    'denmods_fix': 'denmods',
}


# ---------------------------------------------------------------------------
# Утилиты
# ---------------------------------------------------------------------------

def now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def stamp():
    return datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def load_json(path, default):
    if Path(path).exists():
        return json.loads(Path(path).read_text(encoding='utf-8'))
    return default


def save_json(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


_failure_count = 0


def record_failure(name, stage, err):
    """Напечатать «FAIL» юнита (как раньше) и дописать его в state/failures.log."""
    global _failure_count
    _failure_count += 1
    print(f'  {name}: FAIL {stage}: {err}')
    FAILURES.parent.mkdir(parents=True, exist_ok=True)
    with open(FAILURES, 'a', encoding='utf-8') as f:
        f.write(json.dumps({'name': name, 'stage': stage, 'error': str(err)[:400],
                            'at': now_iso()}, ensure_ascii=False) + '\n')


def human(n):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.1f}{unit}' if unit != 'B' else f'{n}B'
        n /= 1024


def gdrive_id(url):
    import re
    m = re.search(r'/d/([\w-]+)', url) or re.search(r'[?&]id=([\w-]+)', url) \
        or re.search(r'/folders/([\w-]+)', url)
    return m.group(1) if m else None


def unit_source(unit):
    """Ссылка на раздачу юнита: GDrive (`gdrive`), прямая (`url`, напр. последний релиз
    GitHub) или релиз GitHub по тегу (`github_release`). Пусто — разовая выкладка (архив
    кладут в cache/ руками)."""
    return unit.get('gdrive') or unit.get('url') or unit.get('github_release') or ''


# ---------------------------------------------------------------------------
# Релиз GitHub как раздача (`github_release`)
# ---------------------------------------------------------------------------
# С 27.11.2026 Redux, Reflection и Community Mods раздаются из GitHub Releases
# (cheniska/Space-Rangers-Mods) с постоянными тегами redux / reflection / community.
# Имена файлов меняются с версией, поэтому юнит берёт их по маскам `assets` (fnmatch
# без учёта регистра; `assets_exclude` сильнее). API отдаёт имя, размер и sha256 каждого
# файла — отпечаток без скачивания, как у папки GDrive, и проверка скачанного.
#   kind 'file'   — под маски должен подойти ровно один файл (архив или установщик);
#   kind 'folder' — все подошедшие файлы в cache/<имя>.folder (установщик Inno с томами .bin).
#   overlay      — по архиву на маску, первая обязательна, порядок масок задаёт слои
#                  (true — не более одного файла на слой; "latest" — последний по имени).

_GH_RELEASE_RE = re.compile(r'github\.com/([\w.-]+/[\w.-]+)/releases/tag/([^/?#\s]+)')
_GH_RELEASES = {}            # (repo, tag) -> JSON релиза, на один прогон
GH_API_TRIES = 3


def gh_release_ref(url):
    """'https://github.com/<owner>/<repo>/releases/tag/<tag>' -> ('<owner>/<repo>', '<tag>')."""
    m = _GH_RELEASE_RE.search(url or '')
    return (m.group(1), m.group(2)) if m else None


def _gh_release_json(repo, tag):
    """JSON релиза из API GitHub (кэш на прогон). Токен (GH_API_TOKEN) — только сюда, на
    api.github.com: без него 60 запросов в час на адрес, а адрес раннера общий."""
    key = (repo, tag)
    if key in _GH_RELEASES:
        return _GH_RELEASES[key]
    import requests
    headers = {'Accept': 'application/vnd.github+json',
               'User-Agent': 'sr-mods-aggregator'}
    tok = os.environ.get('GH_API_TOKEN')
    if tok:
        headers['Authorization'] = 'Bearer ' + tok
    url = f'https://api.github.com/repos/{repo}/releases/tags/{tag}'
    last = None
    for attempt in range(GH_API_TRIES):
        try:
            r = requests.get(url, headers=headers, timeout=LIST_TIMEOUT)
            if r.status_code == 404:
                raise RuntimeError(f'релиз {repo}@{tag} не найден (404)')
            r.raise_for_status()
            _GH_RELEASES[key] = r.json()
            return _GH_RELEASES[key]
        except RuntimeError:
            raise
        except Exception as e:           # сеть, DPI, 5xx — повторить
            last = e
    raise RuntimeError(f'API релиза {repo}@{tag} недоступен: {last}')


def _gh_match(name, pats):
    return any(fnmatch.fnmatch(name.lower(), p.lower()) for p in pats)


def _gh_natural_key(name):
    """Ключ естественной сортировки имён файлов (0.5.10 > 0.5.9)."""
    return [(1, int(p)) if p.isdigit() else (0, p) for p in re.split(r'(\d+)', name.lower())]


def _gh_latest_key(asset):
    """Ключ выбора самого свежего файла слоя: сначала дата выкладки из API, при равенстве — имя."""
    ts = asset.get('updated_at') or asset.get('created_at') or ''
    return (ts, _gh_natural_key(asset['name']))


_WIN_RESERVED = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)),
                 *(f'LPT{i}' for i in range(1, 10))}


def _gh_bad_name(name):
    """Имя файла релиза, которое нельзя класть в cache/ как есть (путь, устройство Windows)."""
    return (not name or name in ('.', '..') or '/' in name or '\\' in name or ':' in name
            or name.split('.')[0].upper() in _WIN_RESERVED or name.rstrip(' .') != name)


def gh_release_assets(unit, release=None, *, log_missing_layers=False):
    """Файлы релиза юнита под маски `assets` (нет масок — все) минус `assets_exclude`,
    по имени или в порядке слоёв для `overlay`. Файлы с незаконченной заливкой
    не берём. Имя с путём или имя устройства Windows, два имени, различающиеся
    только регистром, — ошибка."""
    ref = gh_release_ref(unit.get('github_release'))
    if not ref:
        raise ValueError(f'не распознан релиз: {unit.get("github_release")!r} '
                         f'(нужно https://github.com/<owner>/<repo>/releases/tag/<tag>)')
    rel = release if release is not None else _gh_release_json(*ref)
    overlay = unit.get('overlay')
    if overlay not in (None, False, True, 'latest'):
        raise ValueError(f'{unit.get("name")}: неизвестный режим overlay: {overlay!r}')
    inc = unit.get('assets')
    if overlay and (not isinstance(inc, list) or not inc):
        raise ValueError(f'{unit.get("name")}: overlay требует непустой список assets')
    inc = inc or ['*']
    exc = unit.get('assets_exclude') or []
    if not all(isinstance(p, str) for p in list(inc) + list(exc)):
        raise ValueError(f'{unit.get("name")}: маски assets / assets_exclude — строки')
    out, seen = [], set()
    for a in rel.get('assets', []):
        name = a.get('name') or ''
        if a.get('state', 'uploaded') != 'uploaded':
            continue                     # заливка ещё идёт
        if not _gh_match(name, inc) or _gh_match(name, exc):
            continue
        if _gh_bad_name(name) or name.lower() in seen:
            raise ValueError(f'имя файла релиза не годится для cache/: {name!r}')
        seen.add(name.lower())
        out.append(a)
    if not overlay:
        return sorted(out, key=lambda a: a['name'])
    layers = []
    for index, mask in enumerate(inc):
        matches = [a for a in out if _gh_match(a['name'], [mask])]
        if index == 0 and not matches:
            raise RuntimeError(f'{unit["name"]}: слой {mask!r}: нет файлов; нужен ровно один файл')
        if len(matches) > 1:
            if overlay == 'latest' and index > 0:
                matches = [max(matches, key=_gh_latest_key)]
            else:
                expected = 'ровно один файл' if index == 0 else 'не более одного файла'
                names = ', '.join(a['name'] for a in matches)
                raise RuntimeError(f'{unit["name"]}: слой {mask!r}: {names}; нужен {expected}')
        if not matches and log_missing_layers:
            print(f'    релиз: слой {mask!r} отсутствует, пропускаю')
        layers.extend(matches)
    return layers


def _gh_release_claimed(unit, release):
    """Имена файлов релиза, покрытых юнитом (для overlay='latest' — выбранная база + все версии
    дополнительных слоёв под маски inc[1:]; лишняя база первого слоя остаётся ошибкой)."""
    picked = gh_release_assets(unit, release)
    claimed = {a['name'] for a in picked}
    if unit.get('overlay') != 'latest':
        return claimed
    extra_masks = (unit.get('assets') or [])[1:]
    if not extra_masks:
        return claimed
    exc = unit.get('assets_exclude') or []
    return claimed | {a.get('name', '') for a in release.get('assets', [])
                      if a.get('state', 'uploaded') == 'uploaded'
                      and _gh_match(a.get('name', ''), extra_masks)
                      and not _gh_match(a.get('name', ''), exc)}


def _gh_asset_sig(assets):
    parts = [f"{a['name']}|{a.get('size')}|{a.get('digest') or a.get('updated_at') or ''}"
             for a in assets]
    return hashlib.sha256('\n'.join(parts).encode('utf-8')).hexdigest()


def _gh_cached_overlay(unit, folder, *, log_missing_layers=False):
    """Применить те же правила выбора к файлам кэша без запроса к GitHub."""
    cached = {'assets': [{'name': p.name} for p in folder.iterdir() if p.is_file()]}
    return gh_release_assets(unit, cached, log_missing_layers=log_missing_layers)


def _gh_overlay_digest(folder, assets):
    """Отпечаток байтов архивов в порядке наложения, в том числе при --no-download."""
    paths = (folder / a['name'] for a in assets)
    return _gh_asset_sig([{'name': p.name, 'size': p.stat().st_size,
                           'digest': 'sha256:' + sha256_file(p)}
                          for p in paths])


def _gh_asset_ok(path, asset, fresh=False):
    """Файл на диске — тот же, что в релизе: размер и sha256 из API. Без sha256 (digest)
    файл в cache/ не считаем тем же (fresh=False): того же размера бывают и старые байты;
    только что скачанный (fresh=True) проверяем по размеру."""
    p = Path(path)
    if not p.is_file() or p.stat().st_size != asset.get('size'):
        return False
    dg = asset.get('digest') or ''
    if not dg.startswith('sha256:'):
        return fresh
    return sha256_file(p) == dg.split(':', 1)[1]


def _gh_fetch_asset(asset, dest):
    """Скачать файл релиза в dest с повторами и сверить размер и sha256 с API."""
    last = None
    for attempt in range(GH_API_TRIES):
        try:
            download_url(asset['browser_download_url'], dest)
            if _gh_asset_ok(dest, asset, fresh=True):
                return dest
            last = RuntimeError(f'{asset["name"]}: размер или sha256 не совпали с релизом')
        except Exception as e:           # обрыв (DPI режет github по SNI) — повторить
            last = e
    Path(dest).unlink(missing_ok=True)
    raise RuntimeError(f'не скачан {asset["name"]}: {last}')


def download_gh_release(unit, no_download):
    """Скачать файлы релиза юнита в cache/. Возвращает (path, digest), как download()."""
    name = unit['name']
    overlay = unit.get('overlay')
    folder = overlay or unit.get('kind') == 'folder'
    if no_download:
        if not overlay:
            return _from_cache(unit)
        d = CACHE / f'{name}.folder'
        if not d.is_dir():
            raise FileNotFoundError(f'--no-download, нет cache/{name}.folder')
        assets = _gh_cached_overlay(unit, d, log_missing_layers=True)
        return d, _gh_overlay_digest(d, assets)
    assets = gh_release_assets(unit, log_missing_layers=True)
    masks = unit.get('assets') or ['*']
    if not assets:
        raise RuntimeError(f'в релизе {unit["github_release"]} нет файлов под маски {masks}')
    if not folder and len(assets) != 1:
        raise RuntimeError(f'юнит-файл: под маски {masks} подошло {len(assets)} файлов '
                           f'({", ".join(a["name"] for a in assets)}), нужен ровно один')
    CACHE.mkdir(parents=True, exist_ok=True)
    if not folder:
        a = assets[0]
        tmp = CACHE / f'{name}.part'
        tmp.unlink(missing_ok=True)
        print(f'    релиз: {a["name"]} ({human(a.get("size") or 0)})')
        try:
            _gh_fetch_asset(a, tmp)
            return _settle_download(name, tmp)
        finally:
            tmp.unlink(missing_ok=True)
    out = CACHE / f'{name}.folder'
    out.mkdir(parents=True, exist_ok=True)
    want = {a['name'] for a in assets}
    for p in list(out.iterdir()):        # файлы прошлой версии в распаковку не берём
        if p.name not in want:
            shutil.rmtree(p) if p.is_dir() else p.unlink()
    for a in assets:
        target = out / a['name']
        if _gh_asset_ok(target, a):
            print(f'    релиз: {a["name"]} — уже в cache/')
            continue
        print(f'    релиз: {a["name"]} ({human(a.get("size") or 0)})')
        _gh_fetch_asset(a, target)
    if overlay:
        return out, _gh_overlay_digest(out, assets)
    return out, dir_hash(out)


def gh_release_unclaimed(cfg):
    """Сверка релизов с юнитами: ({'repo@tag': [имена файлов, которые не берёт ни один
    включённый юнит]}, {'repo@tag': 'почему не проверить'}). Так видно выход новой версии
    или фиксов под неё: маски юнитов закреплены за версией, и новый файл сам в каталог не
    поедет. Известные лишние файлы — `github_release_ignore` в конфиге:
    {'<owner>/<repo>@<tag>': [маски]}. Файлы, заливка которых не закончена, не считаем."""
    ignore = cfg.get('github_release_ignore', {})
    by_rel = {}
    for u in cfg.get('units', []):
        if u.get('enabled', True) and u.get('github_release'):
            ref = gh_release_ref(u['github_release'])
            if ref:
                by_rel.setdefault(ref, []).append(u)
    unclaimed, errors = {}, {}
    for (repo, tag), units in sorted(by_rel.items()):
        key = f'{repo}@{tag}'
        try:
            rel = _gh_release_json(repo, tag)
            claimed = set()
            for u in units:
                claimed |= _gh_release_claimed(u, rel)
            rest = [a.get('name', '') for a in rel.get('assets', [])
                    if a.get('state', 'uploaded') == 'uploaded'
                    and a.get('name') not in claimed
                    and not _gh_match(a.get('name', ''), ignore.get(key, []))]
        except Exception as e:           # сбой API или маски не должен ронять прогон
            errors[key] = str(e)
            continue
        if rest:
            unclaimed[key] = sorted(rest)
    return unclaimed, errors


def dir_hash(d):
    """Стабильный хэш каталога по (относительный путь, размер)."""
    h = hashlib.sha256()
    for p in sorted(Path(d).rglob('*')):
        if p.is_file():
            h.update(str(p.relative_to(d)).encode('utf-8', 'replace'))
            h.update(b'\0')
            h.update(str(p.stat().st_size).encode())
            h.update(b'\n')
    return h.hexdigest()


_TOKEN_CACHE = {}


def _rclone_token(rclone_exe, remote):
    """Достать свежий OAuth access_token из rclone (для вызовов Drive API)."""
    if remote in _TOKEN_CACHE:
        return _TOKEN_CACHE[remote]
    subprocess.run([rclone_exe, 'about', f'{remote}:'], capture_output=True)  # refresh
    dump = subprocess.run([rclone_exe, 'config', 'dump'], capture_output=True,
                          text=True, encoding='utf-8', errors='replace')
    try:
        tok = json.loads(json.loads(dump.stdout)[remote]['token'])['access_token']
    except Exception:
        return None
    _TOKEN_CACHE[remote] = tok
    return tok


def download_url(url, dest, token=None, timeout=300):
    """Скачать произвольный URL в dest (для HF public — token не нужен)."""
    import requests
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    with requests.get(url, headers=headers, stream=True, timeout=timeout) as r:
        r.raise_for_status()
        with open(dest, 'wb') as f:
            for c in r.iter_content(1 << 20):
                f.write(c)
    return dest


def _drive_file_meta(fid, rclone_exe, remote):
    import requests
    tok = _rclone_token(rclone_exe, remote)
    if not tok:
        return None
    try:
        r = requests.get('https://www.googleapis.com/drive/v3/files/' + fid,
                         params={'fields': 'size,modifiedTime,md5Checksum,sha256Checksum'},
                         headers={'Authorization': 'Bearer ' + tok}, timeout=30)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def remote_signature(unit, rclone_exe, remote, folder_files=None):
    """Отпечаток источника GDrive БЕЗ скачивания — для skip-if-unchanged.
      * файл  -> sha256Checksum (Drive API);
      * папка -> sha256 от строк '<path>|<size>|<sha256>' всех файлов (rclone lsjson).
    folder_files — если передан словарь, сохранить опись для проверки rclone copy.
    Возвращает строку или None (метаданные недоступны -> откат к download-then-compare).
    У юнита с прямой ссылкой (`url`) отпечатка нет: он маленький, его сравнивают по хэшу.
    Релиз GitHub (`github_release`) -> sha256 от '<имя>|<размер>|<digest>' файлов под маски."""
    if unit.get('github_release'):
        try:
            assets = gh_release_assets(unit)
        except Exception as e:
            print(f'    [warn] отпечаток релиза {unit["name"]}: {e}')
            return None
        return _gh_asset_sig(assets) if assets else None
    if not rclone_exe or not unit.get('gdrive'):
        return None
    gid = gdrive_id(unit['gdrive'])
    if not gid:
        return None
    if unit.get('kind') == 'folder':
        res = subprocess.run([rclone_exe, 'lsjson', '-R', '--hash', f'{remote}:',
                              '--drive-root-folder-id', gid],
                             capture_output=True, text=True, encoding='utf-8',
                             errors='replace')
        if res.returncode != 0:
            return None
        try:
            items = json.loads(res.stdout)
        except Exception:
            return None
        inc, exc = unit.get('include'), unit.get('exclude')
        parts = []
        for it in sorted((x for x in items if not x.get('IsDir')),
                         key=lambda x: x['Path']):
            if (inc or exc) and not _folder_archive_allowed(os.path.basename(it['Path']), inc, exc):
                continue
            hh = it.get('Hashes') or {}
            h = hh.get('sha256') or hh.get('md5') or ''
            if folder_files is not None:
                folder_files[it['Path']] = it.get('Size')
            parts.append(f"{it['Path']}|{it.get('Size')}|{h}")
        if not parts:
            return None
        return hashlib.sha256('\n'.join(parts).encode('utf-8', 'replace')).hexdigest()
    meta = _drive_file_meta(gid, rclone_exe, remote)
    if not meta:
        return None
    return meta.get('sha256Checksum') or meta.get('md5Checksum') or None


def _find_rclone():
    rc = shutil.which('rclone')
    if rc:
        return rc
    base = Path(os.path.expandvars(r'%LOCALAPPDATA%\Microsoft\WinGet\Packages'))
    hits = sorted(base.glob('Rclone.Rclone*/**/rclone.exe'))
    return str(hits[0]) if hits else None


def _sniff_ext(path):
    with open(path, 'rb') as f:
        magic = f.read(8)
    if magic[:4] == b'PK\x03\x04':
        return '.zip'
    if magic[:4] == b'Rar!':
        return '.rar'
    if magic[:6] == b'7z\xbc\xaf\x27\x1c':
        return '.7z'
    return '.bin'


# ---------------------------------------------------------------------------
# Шаг 1: Скачивание (file / folder)
# ---------------------------------------------------------------------------

DL_TIMEOUT = 2400        # сек на одну загрузку файла/папки (анти-зависание)
RCLONE_TIMEOUT = 2400    # сек на rclone copy/copyid
LIST_TIMEOUT = 300       # сек на листинг/метаданные


def _gdown_file(gid, out, timeout=DL_TIMEOUT):
    """Скачать один файл gdown ЧЕРЕЗ subprocess с таймаутом (сам gdown таймаута не имеет).
    Бросает subprocess.TimeoutExpired при зависании (процесс убивается)."""
    url = f'https://drive.google.com/uc?id={gid}'
    res = subprocess.run([sys.executable, '-m', 'gdown', url, '-O', str(out)],
                         timeout=timeout, capture_output=True, text=True,
                         encoding='utf-8', errors='replace')
    return res


def _publish_staged(staged, root, paths):
    """Replace completed outputs on one volume. Keep backups if rollback itself fails."""
    previous = staged.with_name(staged.name + '.previous')
    previous.mkdir()
    moved = []
    try:
        for rel in paths:
            target, backup = root / rel, previous / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                backup.parent.mkdir(parents=True, exist_ok=True)
                target.replace(backup)
            moved.append(rel)
            (staged / rel).replace(target)
    except BaseException:
        # Windows cannot replace a non-empty directory in one rename.
        for rel in reversed(moved):
            target, backup = root / rel, previous / rel
            if target.exists():
                target.replace(staged / rel)
            if backup.exists():
                backup.replace(target)
        shutil.rmtree(previous)
        raise
    shutil.rmtree(previous)


def _from_cache(unit):
    name = unit['name']
    kind = unit.get('kind')
    cached = _cached_archive(name, kind)
    if cached is None:
        suffix = 'folder' if kind == 'folder' else '*'
        raise FileNotFoundError(f'--no-download, нет cache/{name}.{suffix}')
    return cached, dir_hash(cached) if kind == 'folder' else sha256_file(cached)


def download_rclone(unit, remote, no_download, folder_files=None):
    """Скачать 'расшаренный мне' юнит через rclone (OAuth). path = файл/каталог."""
    if no_download:
        return _from_cache(unit)
    name = unit['name']
    gid = gdrive_id(unit.get('gdrive') or '')
    if not gid:
        raise ValueError(f'не распознан id GDrive для {name}')
    exe = _find_rclone()
    if not exe:
        raise RuntimeError('rclone не найден (winget install Rclone.Rclone)')
    CACHE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.rclone-', dir=CACHE) as tmp:
        staged = Path(tmp)
        if unit.get('kind') == 'folder':
            folder = staged / f'{name}.folder'
            folder.mkdir()
            cmd = [exe, 'copy', f'{remote}:', str(folder), '--drive-root-folder-id', gid]
            cmd.extend(_rclone_folder_filters(unit.get('include'), unit.get('exclude')))
            res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                                 errors='replace', timeout=RCLONE_TIMEOUT)
            if res.returncode != 0 or not any(p.is_file() for p in folder.rglob('*')):
                raise RuntimeError(f'rclone copy папки не удался (код {res.returncode}): '
                                   f'{(res.stderr or "")[:200]}')
            if folder_files:
                actual = {p.relative_to(folder).as_posix(): p.stat().st_size
                          for p in folder.rglob('*') if p.is_file()}
                missing = [rel for rel, size in folder_files.items()
                           if rel not in actual or (size is not None and size >= 0
                                                    and actual[rel] != size)]
                if missing:
                    raise RuntimeError(f'rclone copy: {len(missing)} файлов отсутствуют или '
                                       f'другого размера: {", ".join(missing[:5])}')
            digest = dir_hash(folder)
            _publish_staged(staged, CACHE, [folder.name])
            return CACHE / folder.name, digest

        res = subprocess.run([exe, 'backend', 'copyid', f'{remote}:', gid, str(staged)],
                             capture_output=True, text=True, encoding='utf-8',
                             errors='replace', timeout=RCLONE_TIMEOUT)
        got = [p for p in staged.iterdir() if p.is_file()]
        if res.returncode != 0 or not got:
            raise RuntimeError(f'rclone copyid не удался: {(res.stderr or "")[:200]}')
        src = got[0]
        final = CACHE / f'{name}{_sniff_ext(src)}'
        digest = sha256_file(src)
        src.replace(final)
        print(f'    rclone: {final.name} ({human(final.stat().st_size)})')
        return final, digest


def download(unit, no_download, rclone_remote='gdrive', folder_files=None):
    """Скачать юнит в cache/. Возвращает (path, digest). path = файл или каталог.
    Папки и 'shared'-юниты — через rclone (надёжно для сотен файлов и для приватных);
    одиночные публичные файлы — через gdown; прямая ссылка (`url`) — обычным HTTP;
    релиз GitHub (`github_release`) — файлы под маски `assets`."""
    name = unit['name']
    is_folder = unit.get('kind') == 'folder'
    if unit.get('github_release'):
        return download_gh_release(unit, no_download)
    if unit.get('overlay'):
        raise ValueError(f'{name}: overlay требует github_release')
    if no_download or not unit_source(unit):
        return _from_cache(unit)
    if unit.get('gdrive') and (is_folder or unit.get('access') == 'shared'):
        return download_rclone(unit, rclone_remote, False, folder_files)

    CACHE.mkdir(parents=True, exist_ok=True)
    tmp = CACHE / f'{name}.part'
    tmp.unlink(missing_ok=True)
    try:
        if unit.get('url'):
            download_url(unit['url'], tmp)
            if tmp.stat().st_size == 0:
                raise RuntimeError(f'по ссылке {name} пришёл пустой файл')
        else:
            gid = gdrive_id(unit['gdrive'])
            if not gid:
                raise ValueError(f'не распознан file id: {unit["gdrive"]}')
            res = _gdown_file(gid, tmp)
            if res.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
                raise RuntimeError(f'gdown не скачал {name}: {(res.stderr or res.stdout or "")[:200]}')
        return _settle_download(name, tmp)
    finally:
        tmp.unlink(missing_ok=True)


def _settle_download(name, tmp):
    """Скачанный cache/<name>.part -> cache/<name><расширение по сигнатуре>, (path, sha256).
    Тот же архив, что уже лежит в cache/, не перекладывается."""
    ext = _sniff_ext(tmp)
    final = CACHE / f'{name}{ext}'
    digest = sha256_file(tmp)
    if final.exists() and sha256_file(final) == digest:
        tmp.unlink()
        return final, digest
    tmp.replace(final)
    print(f'    скачан: {final.name} ({human(final.stat().st_size)})')
    return final, digest


# ---------------------------------------------------------------------------
# Шаг 2: Распаковка (zip с CP866-именами, rar/7z через 7-Zip)
# ---------------------------------------------------------------------------

ARCHIVE_EXT = ('.zip', '.rar', '.7z')


def _folder_archive_allowed(filename, include=None, exclude=None):
    """Фильтр архивов раздачи-папки по имени файла (exclude сильнее include).
    Неархивные файлы пропускаются без фильтрации — как в extract()."""
    if os.path.splitext(filename)[1].lower() not in ARCHIVE_EXT:
        return True
    low = filename.lower()
    if include and not any(fnmatch.fnmatch(low, pat.lower()) for pat in include):
        return False
    if exclude and any(fnmatch.fnmatch(low, pat.lower()) for pat in exclude):
        return False
    return True


def _rclone_folder_filters(include=None, exclude=None):
    """Аргументы rclone copy для фильтрации архивов папки на уровне скачивания.
    Оба списка (include и exclude) действуют только на архивы ARCHIVE_EXT,
    чтобы совпадать с remote_signature() и extract() и не отрезать README/тексты."""
    if not include and not exclude:
        return []
    args = ['--ignore-case']
    for pat in (exclude or []):
        if os.path.splitext(pat)[1].lower() in ARCHIVE_EXT:
            args.extend(['--filter', f'- {pat}'])
        else:
            for ext in ARCHIVE_EXT:
                args.extend(['--filter', f'- {pat}{ext}'])
    if include:
        for pat in include:
            args.extend(['--filter', f'+ {pat}'])
        for ext in ARCHIVE_EXT:
            args.extend(['--filter', f'- *{ext}'])
    return args


# innounp (J. Rathlev, MIT) в репозитории не храним — чужой бинарник в публичном репо:
# закреплённая сборка скачивается при первом обращении в tools/innounp/ (в .gitignore)
# и сверяется по sha256. 2.71.x знает Inno Setup до 7.1.1; прежний вендоренный 2.67.9
# знал только до 6.7, и установщик Universe 18.09.26 (Inno Setup 7) с ним каждую ночь
# падал «неизвестный формат» (SR-4). Обновить: свежий коммит
# jrathlev/InnoUnpacker-Windows-GUI → INNOUNP_URL, версия и обе суммы.
INNOUNP_VERSION = '2.71.3'
INNOUNP_URL = ('https://raw.githubusercontent.com/jrathlev/InnoUnpacker-Windows-GUI/'
               '75ded58da3a81c029db4f73ab803b9b4154400e9/innounp-2/bin/innounp-2.zip')
INNOUNP_ZIP_SHA256 = 'f8e45c9676bebc7d7570108ab572673b541fcf7a7d3d24a04319ac6b5315b4e8'
INNOUNP_EXE_SHA256 = 'ab58400460cfda503ec88702dd3d82f6ee207b28e0548c9f8861ef008f85b644'
INNOUNP_DIR = REPO / 'tools' / 'innounp'
# Коды выхода innounp (innounp.htm, «Exit codes»).
INNOUNP_EXIT = {1: 'версия не поддерживается', 2: 'установщик повреждён или несовместим',
                3: 'прочая ошибка'}
# -b: не ждать ответа (пароль, следующий диск) — без него прогон висел бы до таймаута;
# -h -o -u: без заголовка и цвета, вывод в UTF-8 — чтобы текст ошибки читался.
INNOUNP_FLAGS = ['-b', '-h', '-o', '-u']


def _find_innounp():
    """Путь к innounp закреплённой версии (INNOUNP_*): из tools/innounp/, а если файла
    нет или сумма не та (старая версия) — скачать. Не вышло — RuntimeError с причиной:
    раньше без innounp установщик молча становился «неизвестным форматом»."""
    exe = INNOUNP_DIR / 'innounp.exe'
    if exe.exists() and sha256_file(exe) == INNOUNP_EXE_SHA256:
        return str(exe)
    INNOUNP_DIR.mkdir(parents=True, exist_ok=True)
    zpath = INNOUNP_DIR / 'innounp.zip'
    try:
        try:
            download_url(INNOUNP_URL, zpath, timeout=120)
        except Exception as e:
            raise RuntimeError(f'innounp {INNOUNP_VERSION} не скачался ({e}): {INNOUNP_URL}') from e
        got = sha256_file(zpath)
        if got != INNOUNP_ZIP_SHA256:
            raise RuntimeError(f'innounp {INNOUNP_VERSION}: sha256 архива {got}, '
                               f'ожидался {INNOUNP_ZIP_SHA256}')
        with zipfile.ZipFile(zpath) as z:
            data = z.read('innounp.exe')
    finally:
        zpath.unlink(missing_ok=True)
    got = hashlib.sha256(data).hexdigest()
    if got != INNOUNP_EXE_SHA256:
        raise RuntimeError(f'innounp {INNOUNP_VERSION}: sha256 innounp.exe {got}, '
                           f'ожидался {INNOUNP_EXE_SHA256}')
    exe.write_bytes(data)
    print(f'    innounp {INNOUNP_VERSION} скачан: {exe.relative_to(REPO)}')
    return str(exe)


def _inno_exes(path):
    """ВСЕ Inno Setup установщики в path (файл/папка). Папка может содержать
    несколько инсталляторов (напр. большой пак + патч) — извлекать надо ВСЕ.
    Возвращает список .exe, отсортированный по размеру УБЫВ. (база → патч поверх).
    Установщик Inno незнакомой innounp версии — RuntimeError, а не «не Inno»."""
    cands = []
    p = Path(path)
    if p.is_dir():
        cands = sorted(p.glob('*.exe')) + sorted(p.glob('*.[0-9]'))  # exe или setup.0
    elif p.suffix.lower() == '.exe' or _sniff_ext(p) == '.bin':
        cands = [p]
    if not cands:
        return []
    iu = _find_innounp()
    inno = []
    for c in cands:
        try:
            r = subprocess.run([iu, '-v', *INNOUNP_FLAGS, str(c)], capture_output=True,
                               text=True, encoding='utf-8', errors='replace',
                               timeout=LIST_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RuntimeError(f'innounp -v {c.name}: {e}') from e
        out = r.stdout or ''
        # «=> Signature detected:» innounp пишет, только когда узнал загрузчик Inno, но
        # не версию его данных (innounp.dpr): так 2.67.9 видел Inno Setup 7. Распаковку
        # наугад не пробуем — пусть юнит упадёт с понятной причиной.
        sig = re.search(r'Signature detected:\s*(.+)', out)
        if sig:
            raise RuntimeError(
                f'{c.name}: установщик Inno Setup незнакомой версии ({sig.group(1).strip()}) — '
                f'innounp {INNOUNP_VERSION} его не распакует; нужен новый innounp '
                f'(INNOUNP_* в pipeline/aggregate.py)')
        if 'Inno Setup version detected' in out:
            inno.append(c)
    inno.sort(key=lambda c: c.stat().st_size, reverse=True)
    return inno


def _inno_exe(path):
    """Первый Inno-установщик (back-compat). См. _inno_exes."""
    lst = _inno_exes(path)
    return lst[0] if lst else None


def _innounp_extract(exe, dest):
    """Извлечь Inno-установщик через innounp в dest (создаёт dest/{app}/...)."""
    iu = _find_innounp()
    dest.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([iu, '-x', '-y', '-q', *INNOUNP_FLAGS, f'-d{dest}', str(exe)],
                       capture_output=True, text=True, encoding='utf-8',
                       errors='replace', timeout=RCLONE_TIMEOUT)
    # Код возврата раньше не смотрели: частичная распаковка (код 2/3) проходила, если
    # в dest хоть что-то легло, — а у патча поверх базы dest не пуст никогда.
    if r.returncode != 0:
        why = INNOUNP_EXIT.get(r.returncode, 'неизвестный код')
        tail = ' | '.join((r.stdout or '').strip().splitlines()[-3:] +
                          (r.stderr or '').strip().splitlines()[-3:])
        raise RuntimeError(f'innounp {exe.name}: {why} (код {r.returncode}): {tail[:300]}')
    if not any(dest.rglob('*')):
        raise RuntimeError(f'innounp ничего не извлёк: {(r.stderr or r.stdout or "")[:200]}')


def _unpack_one(arc, into):
    suf = arc.suffix.lower()
    if suf == '.zip':
        _extract_zip_cp866(arc, into)
    elif suf in ('.rar', '.7z'):
        if not Path(SEVENZIP).exists():
            raise RuntimeError(f'нужен 7-Zip для {suf}: {SEVENZIP}')
        subprocess.run([SEVENZIP, 'x', '-y', f'-o{into}', str(arc)],
                       check=True, stdout=subprocess.DEVNULL)
    else:
        raise RuntimeError(f'неизвестный формат: {arc}')


def extract(archive, dest, include=None, exclude=None):
    """include: список glob-масок по ИМЕНИ архива. Если задан и папка содержит
    несколько архивов (folder-of-zips), распаковываются ТОЛЬКО подходящие, остальные
    отбрасываются. Нужно для папок с вариантами одного пака под разные базы (напр.
    Solyanka_..._For_Redux vs _For_Original в одной GDrive-папке) — без фильтра оба
    архива слились бы в один юнит и моды одного варианта «протекали» бы в другой.
    exclude: то же наоборот — маски архивов, которые НЕ брать. Нужно, когда в раздаче
    рядом с обычными модами лежит альтернативная версия одного из них (zelmods:
    ZelDomiks «новая» и «старая + фиксы»): её выносим в отдельный юнит, чтобы у игрока
    был ВЫБОР версии, а не молчаливое схлопывание в одну. exclude сильнее include, и
    новые архивы, которые автор добавит в раздачу, продолжают ехать в основной юнит."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    # Inno Setup установщик(и) -> innounp. Папка может содержать несколько
    # (большой пак + патч): извлекаем ВСЕ в общий dest (база, затем патч поверх).
    innos = _inno_exes(archive)
    if innos:
        for inno in innos:
            print(f'    Inno Setup -> innounp: {inno.name} ({inno.stat().st_size // (1<<20)} МБ)')
            _innounp_extract(inno, dest)
        return dest
    if Path(archive).is_dir():
        shutil.copytree(archive, dest, dirs_exist_ok=True)
    else:
        _unpack_one(Path(archive), dest)
    # Папки часто содержат вложенные архивы (folder-of-zips) — распаковываем
    # их на месте, повторяя пока появляются новые. arc -> arc_unpacked/, arc удаляем.
    for round_i in range(6):
        nested = [p for p in dest.rglob('*')
                  if p.is_file() and p.suffix.lower() in ARCHIVE_EXT]
        if not nested:
            if round_i == 0 and include and Path(archive).is_dir():
                raise RuntimeError(f'нет архивов под маски include={include}')
            break
        # include/exclude применяем только на ПЕРВОМ проходе — к архивам-братьям из самой
        # папки. Глубже (внутри выбранного архива) фильтр не трогаем, чтобы случайно
        # не выкинуть нужные вложенные части по совпадению имени.
        if round_i == 0 and (include or exclude):
            def _hit(p, pats):
                return any(fnmatch.fnmatch(p.name.lower(), pat.lower()) for pat in pats)
            keep = []
            for p in nested:
                if include and not _hit(p, include):
                    print(f'    [include] пропускаю архив {p.name} (не подходит под {include})')
                elif exclude and _hit(p, exclude):
                    print(f'    [exclude] пропускаю архив {p.name} (подходит под {exclude})')
                else:
                    keep.append(p)
                    continue
                p.unlink(missing_ok=True)
            nested = keep
            if not nested and include:
                raise RuntimeError(f'нет архивов под маски include={include}, exclude={exclude}')
        for arc in nested:
            sub = arc.parent / (arc.stem + '_unpacked')
            try:
                _unpack_one(arc, sub)
            except Exception as e:
                raise RuntimeError(f'вложенный архив не распакован: {arc.name} ({e})') from e
            arc.unlink()
    else:
        if any(p.is_file() and p.suffix.lower() in ARCHIVE_EXT for p in dest.rglob('*')):
            raise RuntimeError('слишком много уровней вложенных архивов')
    return dest


def extract_overlay(archives, dest, include=None, exclude=None):
    """Распаковать архивы по очереди в одно дерево, сохраняя даты файлов из архивов."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        layer = Path(tmp) / 'layer'
        for archive in archives:
            extract(archive, layer, include, exclude)
            for entry in layer.rglob('*'):
                target = dest / entry.relative_to(layer)
                # Путь мог сменить тип между слоями.
                if entry.is_file() and target.is_dir():
                    shutil.rmtree(target)
                elif entry.is_dir() and target.is_file():
                    target.unlink()
            shutil.copytree(layer, dest, dirs_exist_ok=True)
    return dest


def _extract_unit(unit, archive, dest, include=None, exclude=None):
    if unit.get('overlay'):
        assets = _gh_cached_overlay(unit, archive)
        return extract_overlay([archive / a['name'] for a in assets], dest, include, exclude)
    return extract(archive, dest, include, exclude)


def _prepare_unit(cfg, unit, archive, dest):
    """Use exactly the same files for the manifest and the subsequent asset upload."""
    root = _extract_unit(unit, archive, dest, include=unit.get('include'),
                         exclude=unit.get('exclude'))
    _remove_excluded_mod_files(root, _excluded_mod_ids(cfg))
    _remove_excluded_paths(root, unit.get('exclude_paths'))
    _inject_notices(root)
    return root


def _safe_zip_target(dest, name):
    """Путь распаковки записи внутри dest — или ValueError, если запись выводит наружу.

    Имена берутся из архива, а архивы приезжают с чужого GDrive. Запись вида
    '../../x' или 'C:/Windows/x' в обычных модах не встречается, но zipfile
    сам ничего не проверяет, а `dest / 'C:/x'` в pathlib даёт АБСОЛЮТНЫЙ путь —
    правая часть с буквой диска побеждает, и файл уезжает мимо dest целиком.
    Ведущий '/' безобиден: пустой сегмент отбрасывается, путь остаётся внутри.
    """
    parts = [p for p in name.replace('\\', '/').split('/') if p not in ('', '.')]
    if any(p == '..' or ntpath.splitdrive(p)[0] or posixpath.isabs(p) for p in parts):
        raise ValueError(f'запись выводит за пределы каталога распаковки: {name!r}')
    target = dest.joinpath(*parts) if parts else dest
    root = os.path.abspath(dest)
    if os.path.abspath(target) != root and not os.path.abspath(target).startswith(root + os.sep):
        raise ValueError(f'запись выводит за пределы каталога распаковки: {name!r}')
    return target


def _extract_zip_cp866(archive, dest):
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            name = info.filename
            if not (info.flag_bits & 0x800):
                try:
                    name = name.encode('cp437').decode('cp866')
                except Exception:
                    pass
            target = _safe_zip_target(dest, name)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target, 'wb') as out:
                shutil.copyfileobj(src, out)
            # Восстановить дату файла из архива (info.date_time — локальное время без tz).
            # Иначе распакованный файл получает время РАСПАКОВКИ, а не дату разработчика
            # (см. EMIT_DEV_MTIME). zipfile сам mtime НЕ ставит. Мин. год в zip — 1980.
            dt = info.date_time
            if dt and dt[0] >= 1980 and dt[1] >= 1:
                try:
                    ts = datetime(*dt).timestamp()
                    os.utime(target, (ts, ts))
                except (ValueError, OverflowError, OSError):
                    pass


# ---------------------------------------------------------------------------
# Шаг 3: Декомпиляция .scr -> RSON
# ---------------------------------------------------------------------------

def decompile(extracted, out_dir, run_py, check):
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    scr = list(Path(extracted).rglob('*.scr'))
    if not scr:
        return 0
    cmd = [sys.executable, str(run_py), str(extracted), '--out-dir', str(out_dir)]
    if check:
        cmd.append('--check')
    print(f'    декомпиляция {len(scr)} .scr ...')
    # The converter runs locally on the unpacked files and needs no API credentials.
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in {'GH_API_TOKEN', 'HF_TOKEN', 'RCLONE_CONFIG', 'PUSH_TOKEN'}}
    res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                         errors='replace', env=env)
    for l in [l for l in (res.stdout or '').splitlines() if l.strip()][-2:]:
        print('      ' + l)
    if res.returncode != 0:
        raise RuntimeError(f'декомпилятор завершился с кодом {res.returncode}: '
                           f'{(res.stderr or "").strip()[:200]}')
    return len(list(out_dir.rglob('*.rson')))


def collect_rson(out_dir, dest):
    """Скопировать исходники (.rson + Lang.txt) в репозиторий."""
    if dest.exists():
        shutil.rmtree(dest)
    n = 0
    for sd in sorted(p for p in out_dir.iterdir() if p.is_dir()):
        td = dest / sd.name
        td.mkdir(parents=True, exist_ok=True)
        for f in sd.iterdir():
            if f.suffix == '.rson' or f.name.lower() == 'lang.txt':
                shutil.copy2(f, td / f.name)
                if f.suffix == '.rson':
                    n += 1
    return n


# ---------------------------------------------------------------------------
# Шаг 4: Классификатор код/ассет
# ---------------------------------------------------------------------------

def _inject_notices(extracted):
    """Положить закреплённые условия рядом с найденными сторонними загрузчиками."""
    root = Path(extracted)
    components = load_json(REPO / 'third_party' / 'notices.json', [])
    for component in components:
        markers = {name.lower() for name in component['markers']}
        folders = {p.parent for p in root.rglob('*')
                   if p.name.lower() in markers and p.is_file()}
        if not folders:
            continue
        source = REPO / component['license_file']
        if sha256_file(source) != component['license_sha256']:
            raise ValueError(f"неверная сумма условий {component['id']}")
        for folder in sorted(folders):
            target = folder / component['install_as']
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def classify(extracted, code_dir, policy):
    """Разложить распакованное дерево:
      * код-файлы (ext в code_ext И размер<=code_max) -> копия в code_dir (verbatim);
      * остальное -> ассет: запись в манифест {relpath: {sha256, size}}.
    Возвращает (manifest, code_stats, asset_stats)."""
    code_ext = set(e.lower() for e in policy['code_ext'])
    code_max = policy['code_max_bytes']
    if code_dir.exists():
        shutil.rmtree(code_dir)
    manifest = {}
    code_n = code_b = asset_n = asset_b = 0
    base = Path(extracted)
    for p in sorted(base.rglob('*')):
        if not p.is_file():
            continue
        rel = p.relative_to(base).as_posix()
        size = p.stat().st_size
        is_code = p.suffix.lower() in code_ext and size <= code_max
        if is_code:
            dst = code_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
            code_n += 1
            code_b += size
        else:
            # mtime источника = дата изменения файла РАЗРАБОТЧИКОМ. Отключено, пока
            # распаковка zip не сохраняет дату из архива (EMIT_DEV_MTIME, план B).
            entry = {'sha256': sha256_file(p), 'size': size}
            if EMIT_DEV_MTIME:
                entry['mtime'] = int(p.stat().st_mtime)
            manifest[rel] = entry
            asset_n += 1
            asset_b += size
    return manifest, (code_n, code_b), (asset_n, asset_b)


# ---------------------------------------------------------------------------
# git / release
# ---------------------------------------------------------------------------

def git(*args):
    return subprocess.run(['git', '-C', str(REPO), *args],
                          capture_output=True, text=True, encoding='utf-8',
                          errors='replace')


def git_commit(changed):
    if not (REPO / '.git').exists():
        git('init')
    if not git('config', 'user.email').stdout.strip():
        git('config', 'user.email', 'sr-mods-bot@localhost')
        git('config', 'user.name', 'SR Mods Aggregator')
        print('  git: задан локальный identity')
    paths = [name for name in ('mods', 'state', 'descriptors') if (REPO / name).exists()]
    if not paths:
        return None
    git('add', '-A', '--', *paths).check_returncode()
    diff = git('diff', '--cached', '--quiet')
    if diff.returncode == 0:
        print('  git: изменений нет')
        return None
    if diff.returncode != 1:
        diff.check_returncode()
    msg = 'Обновление: ' + ', '.join(changed) if changed else 'Обновление состояния каталога'
    res = git('commit', '-m', msg)
    if res.returncode != 0:
        record_failure('—', 'git commit', f'код выхода {res.returncode}')
        return None
    rev = git('rev-parse', '--short', 'HEAD').stdout.strip()
    print(f'  git: коммит {rev} — {msg}')
    return rev


def _find_gh():
    gh = shutil.which('gh')
    if gh:
        return gh
    for c in (r'C:\Program Files\GitHub CLI\gh.exe',
              os.path.expandvars(r'%LOCALAPPDATA%\Microsoft\WinGet\Links\gh.exe')):
        if Path(c).exists():
            return c
    return None


def _open_output_zip(path, compression=zipfile.ZIP_STORED):
    # Clamp out-of-range dates only in ZIP headers. Manifests keep the source mtime.
    return zipfile.ZipFile(path, 'w', compression, allowZip64=True, strict_timestamps=False)


def build_code_bundle(camp, units_done):
    """Собрать код-трек лагеря: zip из mods/<camp>/*/{rson,code,meta.json}."""
    DIST.mkdir(parents=True, exist_ok=True)
    zip_path = DIST / f'{camp}-code-{stamp()}.zip'
    with _open_output_zip(zip_path, zipfile.ZIP_DEFLATED) as z:
        for name in units_done:
            ud = MODS / camp / name
            for f in ud.rglob('*'):
                if f.is_file() and f.name != 'assets.manifest.json':
                    z.write(f, f.relative_to(MODS))
    return zip_path


CHUNK_MAX = 1900 * 1024 * 1024     # 1.9 ГБ — запас под лимит ассета GitHub (2 ГБ)
ASSET_INDEX = REPO / 'state' / 'asset_index.json'


def _cached_archive(name, kind):
    if kind == 'folder':
        d = CACHE / f'{name}.folder'
        return d if d.is_dir() else None
    hits = [p for p in CACHE.glob(f'{name}.*')
            if p.is_file() and p.suffix not in ('.part', '.folder')]
    return hits[0] if hits else None


def _scan_blob_usage():
    """Сколько РАЗНЫХ юнитов использует каждый блоб (по всем манифестам в mods/).
    Возвращает (usage: sha->count, blob_unit: sha->первый_юнит)."""
    usage, blob_unit = {}, {}
    for man_path in sorted(MODS.glob('*/*/assets.manifest.json')):
        uname = man_path.parent.name
        shas = {m['sha256'] for m in load_json(man_path, {}).get('files', {}).values()}
        for sh in shas:
            usage[sh] = usage.get(sh, 0) + 1
            blob_unit.setdefault(sh, uname)
    return usage, blob_unit


def mod_key(relpath):
    """Ключ группировки ассета по МОДУ из пути.
    'Mods/<Категория>/<Имя>/DATA/...' -> 'Категория/Имя'; всё вне Mods/ -> '_base'.
    Глубина переменная: берём сегменты после последнего 'Mods' до DATA/CFG."""
    parts = relpath.replace('\\', '/').split('/')
    idxs = [i for i, p in enumerate(parts) if p.lower() == 'mods']
    if not idxs:
        return '_base'
    key = []
    for seg in parts[idxs[-1] + 1:]:
        if seg.lower() in ('data', 'cfg'):
            break
        key.append(seg)
    return '/'.join(key) if key else '_base'


def _sanitize_group(g):
    """Имя группы -> безопасный фрагмент имени файла чанка."""
    import re
    return re.sub(r'[^0-9A-Za-z._-]+', '_', g).strip('_') or 'misc'


def _hf_token(store_cfg=None):
    """HF-токен из env/конфига, ОЧИЩЕННЫЙ от BOM/пробелов. Секрет в GitHub Actions
    может прийти с ведущим BOM (﻿) → заголовок 'Authorization: Bearer ﻿...'
    падает UnicodeEncodeError (httpx кодирует значение заголовка в ascii) и ЛЮБАЯ
    заливка на HF из облака рушится. Поэтому чистим токен всегда."""
    t = os.environ.get('HF_TOKEN') or (store_cfg or {}).get('token') or ''
    return t.replace('﻿', '').strip()


def _work_dir(prefix):
    """Isolate scratch files on the repository volume, under an ignored directory."""
    root = REPO / '_extract'
    root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix + '-', dir=root)


def _drop_cache(name):
    """Удалить скачанное из cache/ (для --lean)."""
    for p in CACHE.glob(f'{name}.*'):
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)


def build_asset_track(cfg, units, do_upload, repo_slug, fetch=False, lean=False,
                      remote='gdrive'):
    """ПОТОКОВАЯ заливка ассетов по юниту (пик диска ~ один юнит, не весь набор).

    Для каждого юнита: (опц. --fetch) скачать -> распаковать -> упаковать НОВЫЕ
    блобы (которых ещё нет в индексе) в чанки <chunk_max ПРЯМО из распаковки ->
    залить в asset_store (hf|github) -> инкрементально обновить индекс -> удалить
    распаковку (и cache при --lean). Дедуп — по индексу (блоб грузится один раз;
    общий блоб «принадлежит» первому залившему юниту). Без --upload — только отчёт."""
    from collections import defaultdict
    chunk_max = cfg.get('asset_policy', {}).get('chunk_max_mb', 512) * 1024 * 1024
    index = load_json(ASSET_INDEX, {'blobs': {}, 'chunks': {}})
    seen = set(index['blobs'])
    store_cfg = cfg.get('asset_store', {'type': 'github'})
    stype = store_cfg.get('type', 'github')
    hf_repo = hf_token = None
    if do_upload and stype == 'hf':
        hf_repo = store_cfg.get('hf_repo')
        hf_token = _hf_token(store_cfg)
        if not hf_repo or not hf_token:
            record_failure('—', 'ассеты на HF', 'нет hf_repo/HF_TOKEN')
            return 0

    total_new = total_bytes = 0

    for unit in units:
        name, camp = unit['name'], unit['camp']
        man_path = MODS / camp / name / 'assets.manifest.json'
        if not man_path.exists():
            if do_upload and man_path.parent.is_dir():
                record_failure(name, 'ассеты', 'нет assets.manifest.json у опубликованного юнита')
            continue
        files = load_json(man_path, {}).get('files', {})
        need = {}                       # sha256 -> (relpath, size), первая встреча
        for rel, m in files.items():
            sh = m['sha256']
            if sh in seen or sh in need:
                continue
            need[sh] = (rel, m['size'])
        if not need:
            print(f'  {name}: новых ассетов нет')
            continue
        nbytes = sum(s for _, s in need.values())

        if not do_upload:               # dry-run: только отчёт, без скачивания
            print(f'  {name}: НОВЫХ {len(need)} блобов / {human(nbytes)} (dry-run)')
            total_new += len(need); total_bytes += nbytes
            continue

        arc = _cached_archive(name, 'folder' if unit.get('overlay') else unit.get('kind'))
        if not arc:
            if not unit_source(unit):
                record_failure(name, 'ассеты', f'разовая выкладка без архива: '
                               f'не хватает {len(need)} блобов, нужен локальный прогон')
                continue
            if not fetch:
                record_failure(name, 'ассеты', f'не хватает {len(need)} блобов, нужен --fetch')
                continue
            if unit.get('manual') and os.environ.get('GITHUB_ACTIONS') == 'true':
                # тяжёлый юнит (база Redux, 7+ ГиБ) диск раннера не вмещает — его ассеты
                # заливает локальный прогон
                record_failure(name, 'ассеты', f'нет {len(need)} блобов на HF — '
                               f'manual-юнит, нужен локальный прогон --assets')
                continue
            try:
                print(f'  {name}: скачивание ...')
                arc, _ = download(unit, False, remote)
            except Exception as e:
                record_failure(name, 'ассеты: скачивание', e)
                continue
        stage = 'ассеты: распаковка'
        try:
            with _work_dir('_extract_assets') as tmp:
                ext = _prepare_unit(cfg, unit, arc, Path(tmp) / 'files')
                stage = 'ассеты: сверка с описью'
                base = stamp()
                by_mod = defaultdict(list)
                stale = []
                for sh, (rel, _) in need.items():
                    # Повторно скачанная раздача могла измениться после составления описи.
                    path = ext / rel
                    if not path.is_file() or sha256_file(path) != sh:
                        stale.append(rel)
                        continue
                    by_mod[mod_key(rel)].append(sh)
                if stale:
                    record_failure(name, 'ассеты: раздача сменилась',
                                   f'{len(stale)} файлов отсутствуют или не совпали с описью '
                                   f'(нужен повторный прогон юнита): {", ".join(stale[:5])}')
                stage = 'ассеты: упаковка'
                uchunks = Path(tmp) / '_unit_chunks'
                uchunks.mkdir()
                pending = []                              # (chunk_name, [sha,...], group)
                seq = 0

                def build(grp, cur):                      # собрать чанк ЛОКАЛЬНО (без заливки)
                    nonlocal seq
                    if not cur:
                        return
                    san = _sanitize_group(grp)
                    cn = f'assets-{san}-{base}-{seq:03d}.zip'
                    seq += 1
                    with _open_output_zip(uchunks / cn) as z:
                        for sh in cur:
                            z.write(ext / need[sh][0], sh)
                    pending.append((cn, list(cur), grp))

                for grp in sorted(by_mod):           # чанки группируются ПО МОДУ
                    cur, cur_sz = [], 0
                    for sh in sorted(by_mod[grp]):
                        size = need[sh][1]
                        if size > chunk_max:         # «гигант» — отдельный чанк
                            build(grp, [sh]); continue
                        if cur_sz + size > chunk_max and cur:
                            build(grp, cur); cur, cur_sz = [], 0
                        cur.append(sh); cur_sz += size
                    build(grp, cur)
                stage = f'ассеты: заливка на {stype}'
                # Заливка ВСЕЙ папки чанков юнита ОДНИМ коммитом (мало коммитов —
                # обходит rate-limit HF; subprocess+таймаут — не зависает; резюмируемо).
                uploaded = 0
                if pending:
                    if stype == 'hf':
                        ok = _hf_put_folder(hf_repo, uchunks, hf_token)
                        if not ok:
                            record_failure(name, 'ассеты: заливка на HF',
                                           'после ретраев — юнит переедет в следующий прогон')
                        else:
                            for cn, shas, grp in pending:
                                url = (f'https://huggingface.co/datasets/{hf_repo}/'
                                       f'resolve/main/{cn}')
                                index['chunks'][cn] = {'url': url, 'store': stype,
                                                       'group': grp, 'blob_count': len(shas)}
                                for sh in shas:
                                    index['blobs'][sh] = {'chunk': cn, 'size': need[sh][1]}
                                    seen.add(sh)
                                uploaded += len(shas)
                            save_json(ASSET_INDEX, index)
                    else:
                        for cn, shas, grp in pending:
                            tag = f'assets-{name}-{base}'
                            publish_release(repo_slug, tag, f'assets {name}', [uchunks / cn])
                            url = (f'https://github.com/{repo_slug}/releases/'
                                   f'download/{tag}/{cn}')
                            index['chunks'][cn] = {'url': url, 'store': stype, 'group': grp,
                                                   'blob_count': len(shas)}
                            for sh in shas:
                                index['blobs'][sh] = {'chunk': cn, 'size': need[sh][1]}
                                seen.add(sh)
                            uploaded += len(shas)
                        save_json(ASSET_INDEX, index)
                sent_bytes = sum(size for sh, (_, size) in need.items() if sh in seen)
                print(f'  {name}: залито {uploaded} блобов / {human(sent_bytes)} '
                      f'({len(by_mod)} мод-групп, {len(pending)} чанков)')
                total_new += uploaded
                total_bytes += sent_bytes
        except Exception as e:
            record_failure(name, stage, e)
        finally:
            if lean and unit_source(unit):
                _drop_cache(name)

    print(f'Ассет-трек: новых блобов {total_new} / {human(total_bytes)}; '
          f'в индексе {len(index["blobs"])} блобов, {len(index["chunks"])} чанков')
    return total_new


def _build_code_manifest(code_dir, prev=None):
    """relpath('/') -> {'sha256','size','mtime'} для всех файлов в code/. ЕДИНЫЙ источник
    истины для code.manifest.json — используется и code_track, и build_descriptors,
    чтобы манифест не отставал от содержимого code/ (см. self-heal в build_descriptors).

    mtime — дата изменения файла РАЗРАБОТЧИКОМ. КЛЮЧЕВОЕ: mtime держим по REL-ПУТИ из
    prev, НЕ по sha. Причина: git checkout сбрасывает mtime файла И (при autocrlf)
    переводит CRLF↔LF, из-за чего sha на диске «плывёт» между Windows/Linux и не
    совпадает с sha в манифесте. Если привязывать сохранение к sha (как было), на
    Linux-раннере sha не сходится → берётся mtime файла = дата CHECKOUT → дата
    разработчика затирается (ре-порча всех модов при sync-descriptors). Диск (st_mtime)
    достоверен ТОЛЬКО сразу после распаковки (главный прогон, свежий copy2), поэтому
    его берём лишь для НОВЫХ файлов, которых ещё нет в prev."""
    prev = prev or {}
    files = {}
    if not Path(code_dir).is_dir():
        return files
    for f in Path(code_dir).rglob('*'):
        if f.is_file():
            rel = str(f.relative_to(code_dir)).replace('\\', '/')
            sha = sha256_file(f)
            pm = prev.get(rel)
            entry = {'sha256': sha, 'size': f.stat().st_size}
            if EMIT_DEV_MTIME:
                entry['mtime'] = pm['mtime'] if (pm and pm.get('mtime')) \
                    else int(f.stat().st_mtime)
            files[rel] = entry
    return files


def code_track(cfg):
    """Нарезать КОД по модам (из committed mods/<camp>/<unit>/code/) и залить на HF.
    Пишет code.manifest.json (path->sha,size) на юнит; код-блобы идут в общий
    asset_index (chunk kind='code'). Без GDrive — код уже в git."""
    from collections import defaultdict
    index = load_json(ASSET_INDEX, {'blobs': {}, 'chunks': {}})
    seen = set(index['blobs'])
    store_cfg = cfg.get('asset_store', {})
    if store_cfg.get('type') != 'hf':
        record_failure('—', 'code-track', 'требуется asset_store type=hf')
        return
    repo_id = store_cfg.get('hf_repo')
    token = _hf_token(store_cfg)
    if not repo_id or not token:
        record_failure('—', 'code-track', 'нет hf_repo/HF_TOKEN')
        return
    os.environ['HF_HUB_DISABLE_XET'] = '1'
    chunk_max = cfg.get('asset_policy', {}).get('chunk_max_mb', 512) * 1024 * 1024
    manual_units = {u['name'] for u in cfg.get('units', []) if u.get('manual')}
    total = 0

    for unit_dir in sorted(MODS.glob('*/*')):
        code_dir = unit_dir / 'code'
        if not code_dir.is_dir():
            continue
        name = unit_dir.name
        # манифест кода (path -> sha,size,mtime) — единый билдер с build_descriptors;
        # prev сохраняет dev-mtime неизменившихся файлов через git-checkout (см. билдер).
        # manual-юниты (redux_base) НЕ пересобираем: их манифест авторитетно пишет
        # локальный прогон при живой распаковке; на раннере пересборка затёрла бы mtime.
        prev_cm = load_json(unit_dir / 'code.manifest.json', {}).get('files', {})
        if name in manual_units:
            files = prev_cm
        else:
            files = _build_code_manifest(code_dir, prev_cm)
            if files:
                save_json(unit_dir / 'code.manifest.json', {'files': files})
        if not files:
            continue

        need = {}                       # sha -> relpath (первая встреча новых)
        for rel, m in files.items():
            sh = m['sha256']
            if sh in seen or sh in need:
                continue
            need[sh] = rel
        if not need:
            print(f'  {name}: код без новых блобов')
            continue

        by_mod = defaultdict(list)
        for sh, rel in need.items():
            by_mod[mod_key(rel)].append(sh)
        with _work_dir('_code_chunks') as tmp:
            uchunks = Path(tmp)
            base = stamp()
            usan = _sanitize_group(name)
            pending = []
            seq = 0

            def build(grp, cur):
                nonlocal seq
                if not cur:
                    return
                cn = f'code-{usan}-{_sanitize_group(grp)}-{base}-{seq:03d}.zip'
                seq += 1
                with _open_output_zip(uchunks / cn) as z:
                    for sh in cur:
                        z.write(code_dir / need[sh], sh)
                pending.append((cn, list(cur), grp))

            for grp in sorted(by_mod):
                cur, cur_sz = [], 0
                for sh in sorted(by_mod[grp]):
                    sz = files[need[sh]]['size']
                    if sz > chunk_max:
                        build(grp, [sh]); continue
                    if cur_sz + sz > chunk_max and cur:
                        build(grp, cur); cur, cur_sz = [], 0
                    cur.append(sh); cur_sz += sz
                build(grp, cur)

            if _hf_put_folder(repo_id, uchunks, token):
                for cn, shas, grp in pending:
                    url = f'https://huggingface.co/datasets/{repo_id}/resolve/main/{cn}'
                    index['chunks'][cn] = {'url': url, 'store': 'hf', 'group': grp,
                                           'kind': 'code', 'blob_count': len(shas)}
                    for sh in shas:
                        index['blobs'][sh] = {'chunk': cn, 'size': files[need[sh]]['size']}
                        seen.add(sh)
                save_json(ASSET_INDEX, index)
                total += sum(len(s) for _, s, _ in pending)
                print(f'  {name}: код залит — {len(need)} блобов, {len(pending)} чанков '
                      f'({len(by_mod)} мод-групп)')
            else:
                record_failure(name, 'код: заливка на HF', 'после ретраев')

    print(f'Код-трек: новых код-блобов {total}; в индексе {len(index["blobs"])} блобов, '
          f'{len(index["chunks"])} чанков')


def fill_missing(cfg, dry=False):
    """Долить на HF блобы, на которые ССЫЛАЮТСЯ committed-манифесты, но которых НЕТ
    в asset_index — восстановить инвариант «каждый sha манифеста есть в индексе».
    Манифесты могут уйти вперёд HF (--descriptors самовосстанавливает code.manifest
    из git, а заливка не переобрабатывает неизменившиеся юниты). КОД восстановим из
    git (mods/<юнит>/code/<rel>, sha должен совпасть) и доливается дёшево. Ассеты
    (нет байт в git) и устаревшие код-записи (файл на диске изменился) НЕ доливаются —
    только сообщаются (нужен --assets --fetch / пересборка манифеста). dry=True —
    только посчитать, без заливки/записи индекса."""
    from collections import defaultdict
    index = load_json(ASSET_INDEX, {'blobs': {}, 'chunks': {}})
    seen = set(index['blobs'])
    store_cfg = cfg.get('asset_store', {})
    if store_cfg.get('type') != 'hf':
        record_failure('—', 'fill-missing', 'требуется asset_store type=hf')
        return
    repo_id = store_cfg.get('hf_repo')
    token = _hf_token(store_cfg)
    if not (dry or (repo_id and token)):
        record_failure('—', 'fill-missing', 'нет hf_repo/HF_TOKEN')
        return
    os.environ['HF_HUB_DISABLE_XET'] = '1'
    chunk_max = cfg.get('asset_policy', {}).get('chunk_max_mb', 512) * 1024 * 1024

    need = {}                       # sha -> (relpath, abspath) — код к доливу из git
    asset_units, stale_units = set(), set()
    asset_gap = stale = 0
    for unit in cfg['units']:
        if not unit.get('enabled', True):
            continue
        unit_dir = MODS / unit['camp'] / unit['name']
        cm = load_json(unit_dir / 'code.manifest.json', {}).get('files', {})
        am = load_json(unit_dir / 'assets.manifest.json', {}).get('files', {})
        code_dir = unit_dir / 'code'
        for rel, m in cm.items():
            sh = m['sha256']
            if sh in seen or sh in need:
                continue
            fp = code_dir / rel
            if fp.is_file() and sha256_file(fp) == sh:
                need[sh] = (rel, fp)
            else:
                stale += 1; stale_units.add(unit_dir.name)
        for m in am.values():
            if m['sha256'] not in seen:
                asset_gap += 1; asset_units.add(unit_dir.name)
    print(f'fill-missing: код к доливу из git {len(need)}; устаревших код-записей '
          f'{stale} ({len(stale_units)} юн.); ассет-дыр {asset_gap} ({len(asset_units)} юн.)')
    if not dry:
        for unit in sorted(asset_units):
            record_failure(unit, 'ассеты', 'в индексе не хватает блобов, нужен --assets --fetch')
        for unit in sorted(stale_units):
            record_failure(unit, 'код', 'файлы не совпадают с описью, нужен --code-track')
    if asset_units:
        print('  ассеты долить ре-фетчем (--assets --fetch --only <юнит>): '
              + ', '.join(sorted(asset_units)))
    if stale_units:
        print('  устаревшие код-записи (нужна пересборка манифеста --code-track): '
              + ', '.join(sorted(stale_units)))
    if not need:
        print('  из git доливать нечего.'); return
    if dry:
        print(f'  [dry] залилось бы {len(need)} код-блобов.'); return

    by_mod = defaultdict(list)
    for sh in need:
        by_mod[mod_key(need[sh][0])].append(sh)
    with _work_dir('_fill_chunks') as tmp:
        uchunks = Path(tmp)
        base = stamp()
        pending = []
        seq = 0

        def build(grp, cur):
            nonlocal seq
            if not cur:
                return
            cn = f'code-fill-{_sanitize_group(grp)}-{base}-{seq:03d}.zip'
            seq += 1
            with _open_output_zip(uchunks / cn) as z:
                for sh in cur:
                    z.write(need[sh][1], sh)
            pending.append((cn, list(cur), grp))

        for grp in sorted(by_mod):
            cur, cur_sz = [], 0
            for sh in sorted(by_mod[grp]):
                sz = need[sh][1].stat().st_size
                if sz > chunk_max:
                    build(grp, [sh]); continue
                if cur_sz + sz > chunk_max and cur:
                    build(grp, cur); cur, cur_sz = [], 0
                cur.append(sh); cur_sz += sz
            build(grp, cur)

        if _hf_put_folder(repo_id, uchunks, token):
            for cn, shas, grp in pending:
                url = f'https://huggingface.co/datasets/{repo_id}/resolve/main/{cn}'
                index['chunks'][cn] = {'url': url, 'store': 'hf', 'group': grp,
                                       'kind': 'code', 'blob_count': len(shas)}
                for sh in shas:
                    index['blobs'][sh] = {'chunk': cn, 'size': need[sh][1].stat().st_size}
            save_json(ASSET_INDEX, index)
            print(f'  залито {len(need)} код-блобов в {len(pending)} чанках; '
                  f'в индексе теперь {len(index["blobs"])} блобов')
        else:
            record_failure('—', 'долив код-блобов на HF', 'после ретраев')


# ---- Проверка содержимого: датники CFG, которые движок читает при старте ----
# Только отчёт: файлы авторов не правим (решение Артёма 13.10.2026), находки уходят в
# state/content_check.json, в сводку прогона и в Telegram. Образец — sr-lab
# srscript/registry.read_cache (правило cache-wrong-kind); читатель .dat — srblockpar из
# декомпилятора (он и так лежит рядом: ../rson_decompiler/vendor).

def dat_reader(run_py):
    """Модуль srblockpar.datfile из декомпилятора или None (нет — проверка пропускается)."""
    vendor = Path(run_py).parent / 'vendor'
    if str(vendor) not in sys.path:
        sys.path.insert(0, str(vendor))
    try:
        from srblockpar import datfile
    except ImportError as e:
        print(f'  проверка содержимого недоступна — нет srblockpar ({vendor}): {e}')
        return None
    return datfile


def _package_findings(path, rel, packages, complete):
    """Compare game-relative package names with the launcher's installation paths."""
    from srblockpar import api
    try:
        tree = api.read_text(path)
    except Exception as exc:
        yield {'file': rel, 'rule': 'install-unreadable', 'message': str(exc)}
        return
    installed = _after_mods(rel)
    if not installed or '/' not in installed:
        return
    folder = 'Mods/' + installed.rsplit('/', 1)[0] + '/'
    for key, value in tree.walk():
        if not (key.startswith('Packages.') and key.split('(')[0].count('.') == 1
                and isinstance(value, str) and value.strip()):
            continue
        wanted = posixpath.normpath(value.strip().replace('\\', '/'))
        low = wanted.lower()
        if not low.startswith('mods/') or low in packages:
            continue
        # A dependency may supply an external package. Report mismatched locations
        # only for this mod's own files (including a changed category).
        local = [p for p in packages.values() if p.lower().startswith(folder.lower())
                 and posixpath.basename(p).lower() == posixpath.basename(low)]
        if local:
            message = f'игра ищет {wanted}, пакет устанавливается в {", ".join(sorted(local))}'
        elif complete and low.startswith(folder.lower()):
            message = f'пакета {wanted} нет в раздаче'
        else:
            continue
        yield {'file': rel, 'rule': 'missing-package', 'message': message}


def _script_key(value):
    return re.sub(r'[\\/]', '.', value)


# Script.* names from vanilla CFG/CacheData.dat. CI has the converter but no game.
_GAME_SCRIPT_KEYS = {'Script.' + name for name in (
    'MS_Begin', 'MS_Blazer', 'MS_Keller', 'MS_PB', 'MS_SB1', 'MS_SB2', 'MS_Terron',
    'PC_destroyer', 'PC_fem_rangers', 'PC_final', 'test',
    *(f'PC_part{i}' for i in range(8)), *(f'PC_pla{i:02}' for i in range(1, 22)))}


def _cache_keys(path, datfile):
    try:
        from srblockpar import api
        doc = api.read_dat(path)
        if doc.container.kind == datfile.KIND_DATA:
            return {_script_key(k) for k, v in doc.tree.walk() if isinstance(v, str)}
    except Exception:
        # The owning unit reports unreadable files. Never trust their keys here.
        pass
    return set()


class _ContentSources:
    """Cache external keys per run, excluding the previous copy of the unit under test."""
    def __init__(self, units, datfile, game_cache):
        self.units = [u for u in units if u.get('enabled', True)]
        self.datfile = datfile
        self.game = _cache_keys(game_cache, datfile) if game_cache.is_file() else set()
        self.keys = {}

    def check(self, unit, root, **options):
        parent = unit.get('fix_parent') or FIX_PARENT.get(unit['name'])
        known = self.game.copy()
        for other in self.units:
            name = other['name']
            if name == unit['name']:
                continue
            # A downstream fix may repair a broken template in its parent.
            # Check the unpatched distribution independently of such overlays.
            if name != parent and (other.get('role') == 'fixes' or other.get('fix_parent')
                                   or name in FIX_PARENT):
                continue
            if name != parent and other['camp'] not in (unit['camp'], 'shared'):
                continue
            folder = MODS / other['camp'] / name
            if name not in self.keys:
                keys = set()
                for path in (folder / 'code').rglob('*.[dD][aA][tT]'):
                    if path.name.lower() == 'cachedata.dat' and path.parent.name.lower() == 'cfg':
                        keys.update(_cache_keys(path, self.datfile))
                self.keys[name] = keys
            known.update(self.keys[name])
            if name == parent:
                code = folder / 'code'
                options['parent_packages'] = [
                    rel for rel in load_json(folder / 'assets.manifest.json', {}).get('files', {})
                    if rel.lower().endswith('.pkg')]
                options['parent_packages'].extend(p.relative_to(code).as_posix()
                                                  for p in code.rglob('*.[pP][kK][gG]') if p.is_file())
        if known:
            options['known_keys'] = known
        return check_content(root, self.datfile, **options)


def check_content(root, datfile, asset_paths=(), *, known_keys=(), parent_packages=()):
    """Находки по файлам юнита в root: [{'file', 'rule', 'message'}].

    Сверяем пакеты INSTALL.TXT и ключи шаблонов в Main.dat и CacheData.dat прямо в
    папке CFG (GR_Main.LoadDatConfigAndModOverrides: `Mods\\<мод>\\CFG\\…`; CFG\\Rus\\ и
    прочие подпапки он не грузит). Оба файла он открывает LoadFromEncryptedDatFile: не
    сошлась сумма после расшифровки — дерево остаётся пустым («… is empty!» в журнале).

    * cache-wrong-kind — CacheData.dat упакован ключом Main.dat: ключи мода пропадают, новая
      игра не строится (TDataEC.PathGetBuf; 12.10.2026 — ExpPilotBridge, ExpTraitors,
      ShuKlissan, RefSpAgHybrid);
    * dat-unreadable — файл не датник игры вовсе (напр. дерево без шифра и рамки)."""
    found = []
    root = Path(root)
    packages, installs, templates, keys = {}, [], [], set()
    keys.update(_GAME_SCRIPT_KEYS)
    keys.update(known_keys)

    def package(rel):
        target = _after_mods(rel)
        if target:
            packages['mods/' + target.lower()] = 'Mods/' + target

    for rel in parent_packages:
        package(rel)
    for rel in asset_paths or ():
        if rel.lower().endswith('.pkg'):
            package(rel)
    for p in sorted(root.rglob('*')):
        low = p.name.lower()
        if low.endswith('.pkg') and p.is_file():
            package(p.relative_to(root).as_posix())
        if low in ('install.txt', 'install_russian.txt') and p.is_file():
            installs.append(p)
        if (low not in ('cachedata.dat', 'main.dat') or p.parent.name.lower() != 'cfg'
                or not p.is_file()):
            continue
        rel = p.relative_to(root).as_posix()
        try:
            doc = datfile.unpack(p.read_bytes())
            kind = doc.kind
        except Exception as e:  # чужой файл может быть любым
            found.append({'file': rel, 'rule': 'dat-unreadable',
                          'message': f'не датник игры ({e}): движок сочтёт его пустым'})
            continue
        if low == 'cachedata.dat' and kind != datfile.KIND_DATA:
            found.append({'file': rel, 'rule': 'cache-wrong-kind',
                          'message': 'упакован ключом Main.dat, а не CacheData: движок считает '
                                     'его пустым, ключи мода пропадут, новая игра не построится'})
            continue
        try:
            from srblockpar import api
            tree = api.blockpar.read_tree(doc.payload, api.FLAVORS[kind])
        except Exception as exc:
            found.append({'file': rel, 'rule': 'dat-unreadable',
                          'message': f'не удалось прочитать дерево датника ({exc})'})
            continue
        for key, value in tree.walk():
            if not isinstance(value, str):
                continue
            if low == 'cachedata.dat':
                keys.add(_script_key(key))
            elif key.startswith('Data.Script.'):
                fields = value.split(',')
                templates.append((rel, key[len('Data.Script.'):], fields[1] if len(fields) > 1 else ''))
    for path in installs:
        found.extend(_package_findings(path, path.relative_to(root).as_posix(), packages,
                                      asset_paths is not None))
    for rel, name, key in templates:
        if not key or _script_key(key) not in keys:
            found.append({'file': rel, 'rule': 'missing-key',
                          'message': f'шаблон {name} (Data.Script): ключ «{key}» отсутствует '
                                     'в CacheData.dat игры и доступных модов сборки'})
    return found


def save_content_report(results):
    """results: {юнит: {'sha256', 'findings'}} — дописать в CONTENT_REPORT."""
    report = load_json(CONTENT_REPORT, {})
    for name, r in results.items():
        report[name] = dict(r, checked_at=now_iso())
    save_json(CONTENT_REPORT, dict(sorted(report.items())))


def print_findings(name, findings):
    for f in findings:
        print(f'  [CONTENT] {name}: {f["rule"]} — {f["file"]}: {f["message"]}')


# ---- Фаза 1: дескрипторы модов (мод = пакет по URL) ----

# Корень игры (НЕ моды): эти имена при роутинге уходят в папку игры, не в Mods.
# Должно совпадать с install_route в лаунчере (launcher_core.py) — иначе агрегатор
# каталогизирует не те папки, что лаунчер кладёт на диск.
# xenonative / xenonative.ini — загрузчик нативных плагинов XenoNative (Xenomorphchyma):
# лежит рядом с Rangers.exe вместе с dsound.dll и XenoCore.dll.
# fhdnative / fhdnative.ini — загрузчик нативных плагинов FHDNative (Prolog_D):
# лежит рядом с Rangers.exe вместе с version.dll и FHDCore.dll.
_ROOT_DIRS = {'cfg', 'data', 'matrix', 'soundtrack', 'help', 'man', 'build', 'dist',
              'xenonative', 'fhdnative'}
_ROOT_FILES = {
    'rangers.exe', 'cassandra.exe', 'manualrus.exe', 'matrixgame.dll',
    'build version.txt', 'cachedata.txt', 'cfg.txt', 'cfg.dat', 'lang.txt',
    'main.txt', 'changelog_rus.txt', 'generatemergedcfg.bat',
    'install.txt', 'install_russian.txt', 'readme_ru_ru.txt', 'xenonative.ini',
    'fhdnative.ini',
}
_ROOT_EXTS = {'.dll'}


def _is_game_root_file(relpath):
    """Ляжет ли файл в корень игры (Rangers.exe, DATA/…, XenoNative/…, *.dll сверху) —
    ветка 'root' в install_route() лаунчера."""
    parts = [p for p in relpath.replace('\\', '/').split('/') if p]
    if any(p.startswith('.') for p in parts):
        return False
    while parts and parts[0].lower().endswith('_unpacked'):
        parts = parts[1:]
    if parts and parts[0].lower() == '{app}':
        parts = parts[1:]
    if not parts or any(p.lower() == 'mods' for p in parts):
        return False
    base = parts[-1].lower()
    ext = os.path.splitext(base)[1]
    if ext == '.iss' or (ext == '.exe' and base not in _ROOT_FILES):
        return False
    if parts[0].lower() in _ROOT_DIRS:
        return True
    return len(parts) == 1 and (base in _ROOT_FILES or ext in _ROOT_EXTS)


def _after_mods(relpath):
    """Путь мода относительно Mods/ — или None, если файл не модовый (корень игры,
    мусор инсталлятора, Inno-плейсхолдер). Зеркалит install_route() лаунчера:
    срезает обёртки '<X>_unpacked/' и '{app}', отклоняет прочие Inno-плейсхолдеры,
    .exe (кроме игры) и .iss. Берёт всё после последнего 'Mods'. Корневые папки и
    одиночные верхнеуровневые файлы -> None, прочая папка -> мод (путь как есть)."""
    parts = [p for p in relpath.replace('\\', '/').split('/') if p]
    if any(p.startswith('.') for p in parts):    # staging агрегатора (.temp/.tmp) — не мод
        return None
    while parts and parts[0].lower().endswith('_unpacked'):
        parts = parts[1:]
    if parts and parts[0].lower() == '{app}':
        parts = parts[1:]
    if not parts or (parts[0].startswith('{') and parts[0].endswith('}')):
        return None
    base = parts[-1].lower()
    ext = os.path.splitext(base)[1]
    if ext == '.iss' or (ext == '.exe' and base not in _ROOT_FILES):
        return None
    low = [p.lower() for p in parts]
    if 'mods' in low:
        i = max(j for j, p in enumerate(low) if p == 'mods')
        rest = parts[i + 1:]
        return '/'.join(rest) if rest else None
    if low[0] in _ROOT_DIRS:
        return None
    if len(parts) == 1:          # одиночный файл сверху — не мод (readme/корневой файл)
        return None
    return '/'.join(parts)


def _excluded_mod_ids(cfg):
    return tuple(mid.replace('\\', '/').strip('/').casefold()
                 for mid in cfg.get('excluded_mods', []))


def _is_excluded_mod_file(relpath, excluded):
    inst = _after_mods(relpath)
    if inst is None:
        return False
    inst = inst.casefold()
    return any(inst == mid or inst.startswith(mid + '/') for mid in excluded)


def _remove_excluded_mod_files(root, excluded):
    """Remove files by their mod folder, never by a script's historical name."""
    if not excluded:
        return 0
    root = Path(root).resolve()
    removed = 0
    for path in root.rglob('*'):
        if path.is_file() and _is_excluded_mod_file(path.relative_to(root).as_posix(), excluded):
            path.resolve().relative_to(root)
            path.unlink()
            removed += 1
    return removed


def _remove_excluded_paths(root, patterns):
    """Удалить посторонние файлы после распаковки (напр. SOURCE/ или SDK/) по glob-маскам
    относительно корня архива (после снятия обёрток *_unpacked и {app})."""
    if not patterns:
        return 0
    pats = [p.replace('\\', '/').lstrip('/').lower() for p in patterns]
    root = Path(root).resolve()
    removed = 0
    for path in list(root.rglob('*')):
        if not path.is_file():
            continue
        parts = [p for p in path.relative_to(root).as_posix().split('/') if p]
        while parts and parts[0].lower().endswith('_unpacked'):
            parts = parts[1:]
        if parts and parts[0].lower() == '{app}':
            parts = parts[1:]
        rel = '/'.join(parts).lower()
        if any(fnmatch.fnmatch(rel, pat) for pat in pats):
            path.resolve().relative_to(root)
            path.unlink()
            removed += 1
    return removed


def prune_excluded_mods(cfg):
    """Apply exclusions to stored units even when their source archive is unchanged."""
    excluded = _excluded_mod_ids(cfg)
    if not excluded:
        return
    lock = load_json(LOCK, {})
    lock_changed = False
    for unit_dir in sorted(MODS.glob('*/*')):
        cm_path, am_path = (unit_dir / name for name in
                            ('code.manifest.json', 'assets.manifest.json'))
        cm, am = load_json(cm_path, {}), load_json(am_path, {})
        old_code, old_assets = cm.get('files', {}), am.get('files', {})
        code = {rel: meta for rel, meta in old_code.items()
                if not _is_excluded_mod_file(rel, excluded)}
        assets = {rel: meta for rel, meta in old_assets.items()
                  if not _is_excluded_mod_file(rel, excluded)}
        removed = len(old_code) + len(old_assets) - len(code) - len(assets)
        if not removed:
            continue
        _remove_excluded_mod_files(unit_dir / 'code', excluded)
        # RSON folders use script stems. Keep one if a supported mod in this unit
        # still uses that script (RefRangers contains Mod_ExpRangers.scr).
        scripts = {Path(rel).stem.casefold() for rel in code if rel.lower().endswith('.scr')}
        retired_scripts = {Path(rel).stem.casefold() for rel in old_code
                           if rel not in code and rel.lower().endswith('.scr')} - scripts
        rson_dir = (unit_dir / 'rson').resolve()
        for path in rson_dir.rglob('*'):
            if path.is_file() and path.relative_to(rson_dir).parts[0].casefold() in retired_scripts:
                path.resolve().relative_to(rson_dir)
                path.unlink()
        if code != old_code:
            cm['files'] = code
            save_json(cm_path, cm)
        if assets != old_assets:
            am.update(files=assets, asset_count=len(assets),
                      asset_bytes=sum(m['size'] for m in assets.values()))
            save_json(am_path, am)
        counts = {'code_files': len(code), 'asset_files': len(assets),
                  'rson_count': len(list(rson_dir.rglob('*.rson')))}
        meta_path = unit_dir / 'meta.json'
        meta = load_json(meta_path, None)
        if meta is not None:
            meta.update(counts, code_bytes=sum(m['size'] for m in code.values()),
                        asset_bytes=sum(m['size'] for m in assets.values()))
            save_json(meta_path, meta)
        if unit_dir.name in lock:
            lock[unit_dir.name].update(counts)
            lock_changed = True
        print(f'  excluded mods: {unit_dir.parent.name}/{unit_dir.name}: removed {removed} files')
    if lock_changed:
        save_json(LOCK, lock)


def _safe_mtime(path):
    """mtime файла или None, если файла нет/недоступен (для дедупа по свежести)."""
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None


def _dedup_key(rel, meta, mtime_of):
    """Ключ выбора копии при дедупе install-пути: (dev-дата, меньшая вложенность, rel).

    Свежесть берём из dev-mtime МАНИФЕСТА (дата из архива), а не из mtime файла в
    code/: файлы репозитория датируются копированием/checkout'ом, у всех копий это
    одно и то же время — «свежую» фактически выбирал алфавит, а он ставил вложенную
    обёртку выше прямой ветки (NorthSouth.zip внутри раздачи NorthSouth → каталог
    получил версию на неделю старше; Mod_ExpTCPlus/Mods/.../Mod_ExpTCPlus → сентябрь
    вместо декабря). mtime_of(rel) остаётся фолбэком для манифестов без dev-даты.
    При равной дате побеждает МЕНЕЕ вложенная копия — именно её читает игра."""
    mt = meta.get('mtime')
    if mt is None:
        mt = mtime_of(rel)
    depth = len([p for p in rel.replace('\\', '/').split('/') if p])
    return (mt if mt is not None else float('-inf'), -depth, rel)


def _dedup_install_path(entries, mtime_of):
    """Схлопнуть записи манифеста, делящие ОДИН install-путь (_after_mods).
    Двойная укладка пака (прямая ветка Mods/X/ и обёртка X_unpacked/Mods/X/) даёт
    обе копии одного файла под РАЗНЫМИ code-rel, но одинаковым install-путём —
    иначе обе уезжают в дескриптор и лаунчер арбитрарно выбирает при установке.
    Оставляем лучшую по _dedup_key. Возвращает (deduped, dropped)."""
    best = {}   # install-path -> (rel, meta, key)
    dropped = 0
    for rel, meta in entries.items():
        ip = _after_mods(rel)
        if ip is None:
            continue
        k = _dedup_key(rel, meta, mtime_of)
        cur = best.get(ip)
        if cur is None:
            best[ip] = (rel, meta, k)
            continue
        dropped += 1
        if k > cur[2]:
            best[ip] = (rel, meta, k)
    return {rel: meta for (rel, meta, _) in best.values()}, dropped


def _variant_default_key(v):
    """Порядок вариантов мода в каталоге: первый становится default_source.

    Сначала default_rank юнита (0 по умолчанию; больше = юнит не претендует на роль
    дефолта — так помечена раздача с заведомо СТАРОЙ версией мода рядом с новой), затем
    «специализированность» юнита (меньше модов в юните = ближе к авторской раздаче, а не
    к сборнику), затем больше файлов."""
    return (v.get('default_rank', 0), v['unit_mod_count'],
            -(v['code_files'] + v['asset_files']))


def _cosmetic_installs(files):
    """Install-пути регенерируемых/косметических файлов мода: .dat, скомпилированный из
    соседнего .txt (Lang.dat←Lang.txt, Main.dat←Main.txt) либо рантайм-кэш игры
    (CacheData.dat). У скачавших мод ВРУЧНУЮ их байты дрейфуют (игра пересобирает .dat
    из .txt / перестраивает кэш; фидбэк RevDiggers: Lang.dat разошёлся на 4 байта) →
    лаунчер не должен считать такое расхождение обновлением. Агрегатор знает о .txt-
    источнике рядом, поэтому маркирует авторитетно (лаунчер иначе гадает по имени)."""
    installs = set()
    for sub in ('code', 'assets'):
        for rel in files.get(sub, {}):
            ip = _after_mods(rel)
            if ip:
                installs.add(ip)
    txt_stems = {ip[:-4].lower() for ip in installs if ip.lower().endswith('.txt')}
    cos = []
    for ip in installs:
        low = ip.lower()
        if low.endswith('.dat') and (low[:-4] in txt_stems
                                     or low.rsplit('/', 1)[-1] == 'cachedata.dat'):
            cos.append(ip)
    return sorted(cos)


def _read_text_auto(path):
    """Прочитать ModuleInfo.txt с автоопределением кодировки (UTF-16 BOM / cp1251)."""
    b = Path(path).read_bytes()
    if b[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return b.decode('utf-16', 'replace')
    try:
        return b.decode('utf-8')
    except UnicodeDecodeError:
        return b.decode('cp1251', 'replace')


def _parse_moduleinfo(text):
    """ModuleInfo.txt 'Ключ=Значение' -> dict (повторы ключа склеиваем переводом строки)."""
    out = {}
    for line in text.splitlines():
        if '=' not in line:
            continue
        k, _, v = line.partition('=')
        k, v = k.strip(), v.strip()
        if not k:
            continue
        out[k] = (out[k] + '\n' + v) if k in out else v
    return out


def _split_modlist(val):
    """Conflict/Dependence -> список id модов (разделители , ; пробел)."""
    if not val:
        return []
    return [x for x in re.split(r'[,;\s]+', val.strip()) if x]


def _strip_color(s):
    """Убрать игровую разметку <color=...>...</color> для отображаемого имени."""
    return re.sub(r'</?color[^>]*>', '', s or '').strip()


def _norm_name(s):
    """Каноничная форма имени мода для сравнения идентичности: без цветовой
    разметки, без скобочных пометок (напр. '(нано-версия)') и без пробелов/
    подчёркиваний, в нижнем регистре. 'ShuMM'->'shumm', 'PolMM'->'polmm',
    'Dr_Kles_Mod (нано-версия)'->'drklesmod'."""
    s = re.sub(r'\([^)]*\)', '', _strip_color(s))
    return re.sub(r'[\s_]+', '', s).lower()


def _mi_localized(mi, *keys):
    """Первое непустое значение из ModuleInfo по списку ключей (рус → eng-фолбэк),
    с убранной цветовой разметкой. Для описаний в дескрипторе/каталоге."""
    for k in keys:
        v = mi.get(k)
        if v:
            return _strip_color(v)
    return ''


def _descriptor_code_files(unit_dir, staged):
    """Use a rebuilt manifest during this generation, otherwise the published one."""
    manifest = unit_dir / 'code.manifest.json'
    if staged is not None:
        candidate = staged / manifest.relative_to(REPO)
        if candidate.is_file():
            manifest = candidate
    return load_json(manifest, {}).get('files', {})


def _fold_fix_overlays(cfg, variants, staged=None):
    """Свернуть файлы фикс-юнитов (role=fixes) в дескрипторы РОДИТЕЛЬСКИХ модов.

    Причина: лаунчер ставит отдельный мод per-mod (install_set по default_source из
    каталога) и НЕ накладывает фикс-юнит поверх. Без сворачивания игрок получал базовую
    версию мода без фикса (напр. EvoDreadnought: краш-гард из redux_fixes терялся,
    Lang.dat/.scr отдавались до-фиксовые). А там, где у фикса СЛУЧАЙНО был ModuleInfo.txt
    и потому свой дескриптор, каталог выбирал фикс-юнит как default_source (эвристика
    «меньше модов = специализированнее») → дефолт ставил ЧАСТИЧНЫЙ оверлей без базы.

    Обе беды лечатся здесь: файлы каждого фикс-юнита накладываются на дескриптор его
    родителя (fix_parent, по load_order — поздний перекрывает), а сам фикс-юнит
    перестаёт быть отдельным вариантом каталога. Моды, существующие ТОЛЬКО в фикс-юните
    (нет родительского варианта), остаются самостоятельными дескрипторами."""
    output = staged if staged is not None else REPO
    units = cfg.get('units', [])
    camp_unit_of = {u['name']: f"{u['camp']}/{u['name']}" for u in units}
    # выключенный фикс (фиксы прошлой версии базы) не накладываем: его опись в mods/ осталась
    fix_units = [u for u in units if u.get('role') == 'fixes' and u.get('enabled', True)]
    fix_units.sort(key=lambda u: (u.get('load_order') or 999, u['name']))

    folded = added = 0
    touched = {}                       # rel_path дескриптора -> desc (пишем в конце)

    def _load(rel_path):
        if rel_path not in touched:
            touched[rel_path] = load_json(output / rel_path, None)
        return touched[rel_path]

    for fu in fix_units:
        parent_name = fu.get('fix_parent') or FIX_PARENT.get(fu['name'])
        pcamp_unit = camp_unit_of.get(parent_name) if parent_name else None
        if not pcamp_unit:
            continue
        fdir = MODS / fu['camp'] / fu['name']
        fcm = _descriptor_code_files(fdir, staged)
        fam = load_json(fdir / 'assets.manifest.json', {})
        fam = fam.get('files', fam) if isinstance(fam, dict) else {}

        parent_roots = {root: v['path'] for root, vs in variants.items()
                        for v in vs if v['source'] == pcamp_unit}
        if not parent_roots:
            continue
        sorted_proots = sorted(parent_roots, key=len, reverse=True)

        def _root_of(inst):
            il = inst.lower()
            for r in sorted_proots:
                rl = r.lower()
                if il == rl or il.startswith(rl + '/'):
                    return r
            return None

        for kind, man in (('code', fcm), ('assets', fam)):
            for rel, meta in man.items():
                inst = _after_mods(rel)
                if inst is None:
                    continue
                root = _root_of(inst)
                if root is None:
                    continue           # мода нет у родителя — не наш случай, пропускаем
                desc = _load(parent_roots[root])
                if desc is None:
                    continue
                files = desc.setdefault('files', {'code': {}, 'assets': {}})
                # найти запись родителя с тем же install-путём (в любом kind-ведре)
                fk = fkey = None
                for k2 in ('code', 'assets'):
                    for pk in files.get(k2, {}):
                        if (_after_mods(pk) or '').lower() == inst.lower():
                            fk, fkey = k2, pk
                            break
                    if fkey:
                        break
                nm = {'sha256': meta['sha256'], 'size': meta.get('size')}
                if meta.get('mtime'):
                    nm['mtime'] = meta['mtime']
                if fkey:
                    if files[fk][fkey].get('sha256') != meta['sha256']:
                        files[fk][fkey] = nm         # перекрыть базу фиксом
                        folded += 1
                else:
                    files.setdefault(kind, {})[rel] = nm   # фикс добавляет новый файл
                    added += 1

    # пересчитать version/mtime/cosmetic изменённых дескрипторов и синхронизировать variants
    for rel_path, desc in touched.items():
        if desc is None:
            continue
        files = desc.get('files', {})
        allmeta = {**files.get('code', {}), **files.get('assets', {})}
        allpairs = sorted([(_after_mods(k), v['sha256']) for k, v in allmeta.items()])
        desc['version'] = hashlib.sha256(
            json.dumps(allpairs, ensure_ascii=False).encode('utf-8')).hexdigest()[:16]
        _mts = [m['mtime'] for m in allmeta.values() if m.get('mtime')]
        desc['mtime'] = max(_mts) if _mts else None
        desc['cosmetic'] = _cosmetic_installs(files)
        desc['overlaid_fixes'] = True
        save_json(output / rel_path, desc)
        for vs in variants.values():
            for v in vs:
                if v['path'] == rel_path:
                    v['version'], v['mtime'] = desc['version'], desc['mtime']
                    v['code_files'] = len(files.get('code', {}))
                    v['asset_files'] = len(files.get('assets', {}))

    # фикс-юниты — оверлеи, не самостоятельные варианты: убрать их из каталога там, где у
    # мода есть непустой родительский вариант (иначе default_source брал бы частичный фикс).
    fix_sources = {f"{u['camp']}/{u['name']}" for u in fix_units}
    pruned = 0
    for root, vs in list(variants.items()):
        if not any(v['source'] not in fix_sources for v in vs):
            continue                    # фикс-only мод (нет родителя) — оставляем как есть
        keep = []
        for v in vs:
            if v['source'] in fix_sources:
                fp = output / v['path']
                if fp.exists():
                    fp.unlink()
                pruned += 1
            else:
                keep.append(v)
        variants[root] = keep

    print(f'  фикс-фолд: перекрыто {folded} файлов, добавлено {added}, '
          f'убрано отдельных фикс-вариантов {pruned}')


def build_descriptors(cfg):
    """Сгенерировать дескриптор на каждый (источник, мод) — мод = папка с ModuleInfo.txt.
    Один и тот же мод в разных паках = РАЗНЫЕ варианты (версии часто отличаются), поэтому
    путь дескриптора квалифицирован источником: descriptors/<camp>/<unit>/<modid>.json.
    catalog.json группирует по логическому id со списком вариантов и дефолтным источником.
    Дескриптор самоописываем: id/source/version, мета из ModuleInfo, отфильтрованные
    code/assets манифесты, depends/conflicts, указатель на индекс чанков."""
    with _work_dir('_descriptors') as tmp:
        staged = Path(tmp)
        _write_descriptors(cfg, staged)
        manifests = [p.relative_to(staged) for p in staged.glob('mods/*/*/code.manifest.json')]
        _publish_staged(staged, REPO, [*manifests, 'state/packs.json', 'descriptors'])


def _write_descriptors(cfg, staged):
    from collections import defaultdict
    store_cfg = cfg.get('asset_store', {})
    repo_id = store_cfg.get('hf_repo', '')
    chunk_index_url = (f'https://huggingface.co/datasets/{repo_id}/resolve/main/asset_index.json'
                       if repo_id else 'state/asset_index.json')
    out_root = staged / 'descriptors'
    out_root.mkdir()

    variants = defaultdict(list)   # mod_id -> [variant catalog-entry]
    n_desc = 0
    manual_units = {u['name'] for u in cfg.get('units', []) if u.get('manual')}
    unit_by_key = {f"{u['camp']}/{u['name']}": u for u in cfg.get('units', [])}
    for unit_dir in sorted(MODS.glob('*/*')):
        camp_unit = f'{unit_dir.parent.name}/{unit_dir.name}'
        unit_cfg = unit_by_key.get(camp_unit)
        if unit_cfg is not None and not unit_cfg.get('enabled', True):
            continue        # выключенный юнит игрокам не раздаём (опись в mods/ хранится)
        code_dir = unit_dir / 'code'
        # Источник истины — сам code/ на диске. code.manifest.json мог отстать, если
        # юнит переагрегировали (новое содержимое code/), но --code-track ещё не
        # прогоняли — тогда в манифесте файлы прошлой версии, и часть ModuleInfo.txt
        # (а значит и модов-дескрипторов) теряется. Пересобираем из code/ и сохраняем.
        # ИСКЛЮЧЕНИЕ — manual-юниты (redux_base): их манифест авторитетно пишет
        # локальный прогон (живая распаковка, реальные mtime). На раннере code/ =
        # git-checkout (дата checkout, sha CRLF-файла ≠ sha LF-блоба) → пересборка
        # затёрла бы даты разработчика. Берём committed-манифест как есть.
        if code_dir.is_dir() and unit_dir.name not in manual_units:
            prev_cm = load_json(unit_dir / 'code.manifest.json', {}).get('files', {})
            code_man = _build_code_manifest(code_dir, prev_cm)
            save_json(staged / unit_dir.relative_to(REPO) / 'code.manifest.json',
                      {'files': code_man})
        else:
            code_man = load_json(unit_dir / 'code.manifest.json', {}).get('files', {})
        am = load_json(unit_dir / 'assets.manifest.json', {})
        asset_man = am.get('files', am) if isinstance(am, dict) else {}
        if not code_man and not asset_man:
            continue

        roots = {}  # mod_id -> relpath ModuleInfo
        for rel in code_man:
            a = _after_mods(rel)
            if a and a.lower().endswith('/moduleinfo.txt'):
                roots[a[:-len('/ModuleInfo.txt')]] = rel
        if not roots:
            continue
        sorted_roots = sorted(roots, key=len, reverse=True)

        def assign(rel):
            a = _after_mods(rel)
            if a is None:
                return None
            for root in sorted_roots:
                if a == root or a.startswith(root + '/'):
                    return root
            return None

        buckets = {r: {'code': {}, 'assets': {}} for r in roots}
        for rel, meta in code_man.items():
            r = assign(rel)
            if r:
                buckets[r]['code'][rel] = meta
        for rel, meta in asset_man.items():
            r = assign(rel)
            if r:
                buckets[r]['assets'][rel] = meta

        for root, mi_rel in roots.items():
            raw = buckets[root]
            code_files, dc = _dedup_install_path(
                raw['code'], lambda rel: _safe_mtime(code_dir / rel))
            asset_files, da = _dedup_install_path(raw['assets'], lambda rel: None)
            files = {'code': code_files, 'assets': asset_files}
            if dc or da:
                print(f'  дедуп install-путей {camp_unit}/{root}: '
                      f'code -{dc}, assets -{da}')
            # ModuleInfo парсим из победившей копии (mi_rel мог отсеяться при дедупе)
            mi_install = root + '/ModuleInfo.txt'
            mi_rel = next((r for r in code_files if _after_mods(r) == mi_install), mi_rel)
            mi = _parse_moduleinfo(_read_text_auto(code_dir / mi_rel))
            allmeta = {**files['code'], **files['assets']}
            allpairs = sorted([(_after_mods(k), v['sha256']) for k, v in allmeta.items()])
            version = hashlib.sha256(
                json.dumps(allpairs, ensure_ascii=False).encode('utf-8')).hexdigest()[:16]
            # дата варианта = самый свежий dev-mtime среди его файлов (фикс-пак с более
            # новым файлом поднимает дату мода). None, если манифесты ещё без mtime.
            _mts = [m['mtime'] for m in allmeta.values() if m.get('mtime')]
            mtime = max(_mts) if _mts else None
            raw_title = mi.get('Name', root.split('/')[-1])
            # drop_depends: зависимости мода в каталог не пишем. Лаунчер (0.28.0) ставит
            # зависимости из той же сборки, что и вариант мода, а вариант берёт по
            # default_source: мод, лежащий одним архивом в нескольких сборках (YartMods),
            # притянул бы игроку Universe UtilityFunctionsPack из Redux поверх своего.
            # Игра всё равно требует зависимость (ModuleInfo на диске), и лаунчер включает
            # её с диска; файлы есть в базе каждой сборки.
            depends = ([] if (unit_cfg or {}).get('drop_depends')
                       else _split_modlist(mi.get('Dependence', '')))
            desc = {
                'schema': 'srmod/1',
                'id': root,
                'source': camp_unit,
                'name': _strip_color(raw_title) or root.split('/')[-1],
                'title': raw_title,
                'author': mi.get('Author') or mi.get('Autor', ''),
                'section': mi.get('Section', ''),
                'priority': mi.get('Priority', ''),
                'description': _mi_localized(mi, 'SmallDescription', 'SmallDescriptionEng'),
                'full_description': _mi_localized(mi, 'FullDescription', 'FullDescriptionEng'),
                'version': version,
                'depends': depends,
                'conflicts': _split_modlist(mi.get('Conflict', '')),
                'chunk_index_url': chunk_index_url,
                'cosmetic': _cosmetic_installs(files),
                'mtime': mtime,
                'files': files,
            }
            rel_path = f'descriptors/{camp_unit}/{root}.json'
            out_f = staged / rel_path
            out_f.parent.mkdir(parents=True, exist_ok=True)
            save_json(out_f, desc)
            variants[root].append({
                'source': camp_unit, 'version': version, 'name': desc['name'],
                'author': desc['author'], 'depends': desc['depends'],
                'conflicts': desc['conflicts'], 'code_files': len(files['code']),
                'asset_files': len(files['assets']), 'path': rel_path, 'mtime': mtime,
                'unit_mod_count': len(roots),
                'default_rank': int((unit_cfg or {}).get('default_rank', 0)),
                'description': desc['description'],
                'full_description': desc['full_description'],
                'section': desc['section'],
            })
            n_desc += 1

    # свернуть фикс-оверлеи в родительские дескрипторы (см. _fold_fix_overlays):
    # per-mod установка получит base+fix, фикс-юниты уйдут из вариантов каталога
    _fold_fix_overlays(cfg, variants, staged)

    # каталог: группировка по id; дефолт = вариант из самого «специализированного» юнита
    # (меньше всего модов в юните), tie-break — больше файлов. Юнит может отказаться от
    # роли дефолта полем default_rank в конфиге (больше = позже): так помечен zelmods_old
    # — юнит из одного мода, и «специализированность» вывела бы в дефолт заведомо СТАРУЮ
    # версию ZelDomiks, которую автор держит рядом с новой.
    # ВАЖНО: id (путь папки) НЕ равен идентичности мода. Некоторые источники кладут
    # РАЗНЫЕ моды в одну папку (Polus Mira: PolMM в ShusRangers/ShuMM, PolMusic в
    # ShuMusic и т.д.). Истинный идентификатор в движке — Name= из ModuleInfo (через
    # него заданы depends/conflicts). Поэтому внутри одного пути доразбиваем варианты
    # по нормализованному имени: группа, чьё имя совпадает с именем папки (или дефолт,
    # если совпадения нет), держит ключ = путь; остальные получают ключ '<путь>@<Name>',
    # чтобы чужой мод не маскировался под имя папки.
    def _emit(mid, group):
        vs_sorted = sorted(group, key=_variant_default_key)
        default = vs_sorted[0]
        # описание/раздел — из дефолта, но если у него пусто, берём первое непустое
        # среди вариантов (фиксы часто без ModuleInfo-описания, а установщик с ним)
        def _first(field):
            return next((v[field] for v in vs_sorted if v.get(field)), '')
        catalog[mid] = {
            'name': default['name'], 'author': default['author'],
            'default_source': default['source'],
            'description': default.get('description') or _first('description'),
            'full_description': default.get('full_description') or _first('full_description'),
            'section': default.get('section') or _first('section'),
            'versions_differ': len({v['version'] for v in group}) > 1,
            # дата мода по умолчанию = дата дефолтного варианта (лаунчер для versions_differ
            # берёт дату ВЫБРАННОГО варианта из списка ниже)
            'mtime': default.get('mtime'),
            'variants': [{k: v.get(k) for k in ('source', 'version', 'name', 'depends',
                                                'conflicts', 'code_files', 'asset_files',
                                                'path', 'mtime')}
                         for v in vs_sorted],
        }

    catalog = {}
    for root, vs in variants.items():
        by_norm = defaultdict(list)
        for v in vs:
            by_norm[_norm_name(v['name'])].append(v)
        if len(by_norm) == 1:                       # обычный случай — один мод, путь = id
            _emit(root, vs)
            continue
        base_norm = _norm_name(root.split('/')[-1])
        # какая группа удержит «голый» путь как ключ: совпадение с именем папки,
        # иначе — группа с общим дефолтным вариантом
        keep = next((n for n in by_norm if n == base_norm), None)
        if keep is None:
            overall_default = sorted(
                vs, key=lambda v: (v['unit_mod_count'],
                                   -(v['code_files'] + v['asset_files'])))[0]
            keep = _norm_name(overall_default['name'])
        for n, group in by_norm.items():
            mid = root if n == keep else f"{root}@{group[0]['name']}"
            _emit(mid, group)
    # Direct author downloads stay separate from mirrored mods and camp installs.
    result = {'schema': 'srmod-catalog/2'}
    if cfg.get('author_packs'):
        result['author_packs'] = cfg['author_packs']
    for entry in catalog.values():
        for variant in entry['variants']:
            if not (staged / variant['path']).is_file():
                raise RuntimeError(f"не создан дескриптор {variant['path']}")
    save_json(out_root / 'catalog.json', {**result, 'mods': catalog})

    # packs.json: тир каждого юнита для проверки совместимости в лаунчере (Фаза 2).
    #   base   — полноценная игра (содержит Rangers.exe); сейвы привязаны к базе.
    #   fix    — фикс-пак, ставится ТОЛЬКО на родителя (fix_parent); обновление обязательно.
    #   assets — графика/музыка; mod — обычный мод.
    packs = {}
    for u in cfg.get('units', []):
        if not u.get('enabled', True):
            continue
        name, camp = u['name'], u['camp']
        unit_dir = MODS / camp / name
        cm = _descriptor_code_files(unit_dir, staged)
        am = load_json(unit_dir / 'assets.manifest.json', {})
        am = am.get('files', am) if isinstance(am, dict) else {}
        contains_exe = any(k.lower().endswith('rangers.exe') for k in {**cm, **am})
        # размер юнита (байты на диске после установки) — для показа в лаунчере
        code_bytes = sum(int(v.get('size', 0)) for v in cm.values())
        asset_bytes = sum(int(v.get('size', 0)) for v in am.values())
        role = u.get('role')
        if role == 'pack' and contains_exe:
            tier = 'base'
        elif role == 'fixes':
            tier = 'fix'
        elif role == 'assets':
            tier = 'assets'
        else:
            tier = 'mod'
        packs[f'{camp}/{name}'] = {
            'name': name, 'camp': camp, 'role': role, 'tier': tier,
            'contains_exe': contains_exe,
            'fix_parent': u.get('fix_parent') or (FIX_PARENT.get(name) if tier == 'fix' else None),
            'load_order': u.get('load_order'),
            'update_required': tier in ('base', 'fix'),  # критично: обновление обязательно
            'display_name': u.get('display_name', name),
            'code_bytes': code_bytes,
            'asset_bytes': asset_bytes,
            'bytes': code_bytes + asset_bytes,
        }
        if u.get('addon'):
            # пак по выбору (лаунчер с 0.28.0): в установку сборки не входит, а его файлы
            # игры (свой Rangers.exe, загрузчик) ложатся поверх сборки. Пометку «патчит
            # игру» даём только ему: у движка и исправлений к нему это видно и так.
            packs[f'{camp}/{name}']['addon'] = True
            packs[f'{camp}/{name}']['touches_game_root'] = any(
                _is_game_root_file(k) for k in {**cm, **am})
    save_json(staged / 'state' / 'packs.json', {'schema': 'srmod-packs/1', 'packs': packs})
    n_base = sum(1 for p in packs.values() if p['tier'] == 'base')
    n_fix = sum(1 for p in packs.values() if p['tier'] == 'fix')
    print(f'  packs.json: {len(packs)} юнитов (base {n_base}, fix {n_fix})')

    multi = sum(1 for v in catalog.values() if len(v['variants']) > 1)
    differ = sum(1 for v in catalog.values() if v['versions_differ'])
    with_dep = sum(1 for v in variants.values() for x in v if x['depends'])
    with_con = sum(1 for v in variants.values() for x in v if x['conflicts'])
    n_var = sum(len(v) for v in variants.values())     # после фикс-фолда (n_desc — до прунинга)
    print(f'Дескрипторы: {n_var} вариантов / {len(catalog)} уник. модов '
          f'(в неск. источниках {multi}, версии различаются {differ}); '
          f'записей с depends {with_dep}, с conflicts {with_con}; '
          f'каталог descriptors/catalog.json')


def regroup_assets(cfg):
    """Перегруппировать уже залитые на HF ассеты ПО МОДАМ (без GDrive).
    Скачивает блобы из текущих HF-чанков -> локальный store -> переупаковывает
    по mod_key (mod-unique -> 'Категория/Имя', cross-mod -> 'shared', вне Mods -> '_base')
    -> заливает новые чанки -> заменяет локальный индекс. Старые ссылки нужны,
    пока новые индексы не опубликованы и не проверены и в Git, и на HF."""
    index = load_json(ASSET_INDEX, {'blobs': {}, 'chunks': {}})
    store_cfg = cfg.get('asset_store', {})
    if store_cfg.get('type') != 'hf':
        print('regroup: поддержан только asset_store type=hf'); return
    repo_id = store_cfg.get('hf_repo')
    token = _hf_token(store_cfg)
    if not repo_id or not token:
        print('regroup: нет hf_repo/HF_TOKEN'); return
    os.environ['HF_HUB_DISABLE_XET'] = '1'
    chunk_max = cfg.get('asset_policy', {}).get('chunk_max_mb', 512) * 1024 * 1024
    if not index['blobs']:
        raise RuntimeError('regroup: исходный индекс пуст')
    with _work_dir('_regroup') as tmp:
        _regroup_chunks(index, repo_id, token, chunk_max, Path(tmp))


def _regroup_chunks(index, repo_id, token, chunk_max, work):
    from collections import defaultdict

    # 1. sha -> множество mod_key (по всем манифестам)
    sha_keys = defaultdict(set)
    for man in MODS.rglob('assets.manifest.json'):
        for rel, m in load_json(man, {}).get('files', {}).items():
            sha_keys[m['sha256']].add(mod_key(rel))

    def group_of(sha):
        nb = {k for k in sha_keys.get(sha, ()) if k != '_base'}
        if not nb:
            return '_base'
        return next(iter(nb)) if len(nb) == 1 else 'shared'

    # 2. материализуем все блобы из текущих HF-чанков
    store = work / '_regroup_store'
    store.mkdir()
    old_chunks = list(index['chunks'].items())
    failed_chunks = []
    tmpz = work / '_regroup_tmp.zip'
    print(f'Скачиваю {len(old_chunks)} старых чанков с HF -> store ...')
    for ci, (cname, cmeta) in enumerate(old_chunks, 1):
        try:
            url = cmeta.get('url')
            if not url:
                raise ValueError('нет URL')
            download_url(url, tmpz)
            with zipfile.ZipFile(tmpz) as z:
                for info in z.infolist():
                    sh = info.filename
                    if sh not in index['blobs'] or not re.fullmatch(r'[0-9a-f]{64}', sh):
                        raise ValueError(f'неожиданное имя блоба: {sh!r}')
                    tgt = store / sh
                    if not tgt.exists():
                        digest = hashlib.sha256()
                        with z.open(info) as src, tgt.open('wb') as dst:
                            for block in iter(lambda: src.read(1024 * 1024), b''):
                                digest.update(block)
                                dst.write(block)
                        if digest.hexdigest() != sh:
                            raise ValueError(f'неверная сумма блоба {sh}')
        except Exception as e:
            failed_chunks.append(cname)
            print(f'  [warn] чанк {cname}: {e}')
        finally:
            tmpz.unlink(missing_ok=True)
        if ci % 10 == 0:
            print(f'  ...{ci}/{len(old_chunks)} чанков')
    have = [p.name for p in store.iterdir() if p.is_file()]
    print(f'материализовано блобов: {len(have)}')
    missing = index['blobs'].keys() - set(have)
    if failed_chunks or missing:
        raise RuntimeError(f'regroup: сбои чанков: {len(failed_chunks)}, '
                           f'недостающих блобов: {len(missing)}. Индекс сохранён без изменений.')

    # 3. группируем по модам, СОБИРАЕМ все чанки локально (без заливки)
    groups = defaultdict(list)
    for sh in have:
        groups[group_of(sh)].append(sh)
    print(f'групп: {len(groups)} (примеры: {sorted(groups)[:5]})')
    new_index = {'blobs': {}, 'chunks': {}}
    base = stamp()
    out = work / '_regroup_out'
    out.mkdir()
    counter = {'seq': 0}

    def build_chunk(grp, shas):
        san = _sanitize_group(grp)
        name = f'assets-{san}-{base}-{counter["seq"]:03d}.zip'
        counter['seq'] += 1
        with _open_output_zip(out / name) as z:
            for sh in shas:
                z.write(store / sh, sh)
        new_index['chunks'][name] = {
            'url': f'https://huggingface.co/datasets/{repo_id}/resolve/main/{name}',
            'store': 'hf', 'group': grp, 'blob_count': len(shas)}
        for sh in shas:
            new_index['blobs'][sh] = {'chunk': name, 'size': (store / sh).stat().st_size}

    for grp in sorted(groups):
        cur, cur_sz = [], 0
        for sh in sorted(groups[grp]):
            sz = (store / sh).stat().st_size
            if sz > chunk_max:
                build_chunk(grp, [sh]); continue
            if cur_sz + sz > chunk_max and cur:
                build_chunk(grp, cur); cur, cur_sz = [], 0
            cur.append(sh); cur_sz += sz
        if cur:
            build_chunk(grp, cur)
    if new_index['blobs'].keys() != index['blobs'].keys():
        raise RuntimeError('regroup: набор блобов изменился при упаковке')
    if new_index['chunks'].keys() & index['chunks'].keys():
        raise RuntimeError('regroup: имя нового чанка уже занято')
    nchunks = len(new_index['chunks'])
    print(f'собрано {nchunks} чанков локально, заливаю одним upload_folder ...')

    # Старые чанки остаются рабочими и при сбое публикации любого из двух индексов.
    candidate = work / 'asset_index.json'
    save_json(candidate, new_index)
    if not _hf_put_folder(repo_id, out, token):
        raise RuntimeError('regroup: новые чанки не загружены, индекс не изменён')
    candidate.replace(ASSET_INDEX)
    print(f'REGROUP готово: блобов {len(new_index["blobs"])}, '
          f'чанков {nchunks}, групп {len(groups)}')


def _hf_put(repo_id, path, token, timeout=600, retries=4):
    """Залить ОДИН файл в HF dataset через subprocess с таймаутом+ретраями.
    upload из РФ иногда виснет навсегда (нет таймаута) — subprocess убивается по
    таймауту и попытка повторяется. Возвращает True при успехе."""
    path = Path(path)
    code = ('import sys,os;'
            'os.environ["HF_HUB_DISABLE_XET"]="1";'
            'from huggingface_hub import HfApi;'
            'HfApi(token=os.environ["HF_TOKEN"]).upload_file('
            'path_or_fileobj=sys.argv[2],path_in_repo=os.path.basename(sys.argv[2]),'
            'repo_id=sys.argv[1],repo_type="dataset")')
    # PYTHONIOENCODING/UTF8: дочерний python на Windows-раннере по умолч. пишет stdout
    # в ascii → huggingface_hub, печатая путь/имя с не-ASCII (BOM, кириллица), падал
    # UnicodeEncodeError. Форсим UTF-8 вывод, чтобы любой не-ASCII не валил заливку.
    env = dict(os.environ, HF_TOKEN=token, HF_HUB_DISABLE_XET='1',
               PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    for attempt in range(1, retries + 1):
        try:
            r = subprocess.run([sys.executable, '-c', code, repo_id, str(path)],
                               env=env, capture_output=True, text=True,
                               encoding='utf-8', errors='replace', timeout=timeout)
            if r.returncode == 0:
                return True
            err = (r.stderr or r.stdout or '').strip()[-800:]   # хвост трейсбека = место+ошибка
        except subprocess.TimeoutExpired:
            err = f'timeout {timeout}s'
        print(f'    [upload retry {attempt}/{retries}] {path.name}: {err}')
    return False


def _hf_put_folder(repo_id, folder, token, timeout=420, retries=8):
    """Залить ВСЮ папку чанков ОДНИМ коммитом (upload_folder) в subprocess с
    таймаутом+ретраями. Мало коммитов (обходит rate-limit HF) + не зависает
    (subprocess убивается по таймауту). upload_folder резюмируемый — пропускает
    уже залитое, поэтому ретрай продолжает с места. Возвращает True при успехе."""
    folder = Path(folder)
    code = ('import sys,os;'
            'os.environ["HF_HUB_DISABLE_XET"]="1";'
            'from huggingface_hub import HfApi;'
            'HfApi(token=os.environ["HF_TOKEN"]).upload_folder('
            'folder_path=sys.argv[1],repo_id=sys.argv[2],repo_type="dataset",'
            'commit_message="assets batch")')
    # PYTHONIOENCODING/UTF8: дочерний python на Windows-раннере по умолч. пишет stdout
    # в ascii → huggingface_hub, печатая путь/имя с не-ASCII (BOM, кириллица), падал
    # UnicodeEncodeError. Форсим UTF-8 вывод, чтобы любой не-ASCII не валил заливку.
    env = dict(os.environ, HF_TOKEN=token, HF_HUB_DISABLE_XET='1',
               PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    for attempt in range(1, retries + 1):
        try:
            r = subprocess.run([sys.executable, '-c', code, str(folder), repo_id],
                               env=env, capture_output=True, text=True,
                               encoding='utf-8', errors='replace', timeout=timeout)
            if r.returncode == 0:
                return True
            err = (r.stderr or r.stdout or '').strip()[-800:]   # хвост трейсбека = место+ошибка
        except subprocess.TimeoutExpired:
            err = f'timeout {timeout}s (резюмируемо, повтор)'
        print(f'    [folder upload retry {attempt}/{retries}]: {err}')
    return False


def _hf_upload(repo_id, paths, token, public):
    """Залить чанки в HF dataset-репозиторий. Возвращает {имя_чанка: resolve-URL}."""
    # Xet-бэкенд (cas-bridge.xethub.hf.co) недоступен из РФ (403) и вешает аплоад —
    # форсим классический LFS-путь.
    os.environ['HF_HUB_DISABLE_XET'] = '1'
    from huggingface_hub import HfApi
    api = HfApi(token=token)
    api.create_repo(repo_id, repo_type='dataset', private=not public, exist_ok=True)
    urls = {}
    for p in paths:
        print(f'  hf upload: {p.name} ({human(p.stat().st_size)}) ...')
        api.upload_file(path_or_fileobj=str(p), path_in_repo=p.name,
                        repo_id=repo_id, repo_type='dataset',
                        commit_message=f'add {p.name}')
        urls[p.name] = (f'https://huggingface.co/datasets/{repo_id}/'
                        f'resolve/main/{p.name}')
    return urls


def publish_release(repo_slug, tag, notes_text, assets):
    gh = _find_gh()
    if not gh:
        raise RuntimeError('release: gh CLI не найден')
    notes = REPO / 'state' / 'last_changelog.md'
    notes.write_text(notes_text, encoding='utf-8')
    cmd = [gh, 'release', 'create', tag, '-R', repo_slug, '-t', tag, '-F', str(notes)]
    cmd += [str(a) for a in assets if a]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                         errors='replace')
    if res.returncode == 0:
        print(f'  release: опубликован {tag}')
    else:
        raise RuntimeError(f'release {tag}: gh завершился с кодом {res.returncode}')


# ---------------------------------------------------------------------------
# Главный цикл
# ---------------------------------------------------------------------------

def _save_cloud_state(name, data):
    """Keep the last meaningful change in Git. Timestamps alone are not changes."""
    path = REPO / 'state' / name
    previous = load_json(path, {})
    previous.pop('checked_at', None)
    if previous != data:
        save_json(path, dict(data, checked_at=now_iso()))


def main():
    # The log spans multiple CLI steps. Only failures in this invocation set its exit code.
    before = _failure_count
    failed = _run()
    return int(bool(failed) or _failure_count != before)


def _run():
    ap = argparse.ArgumentParser(description='Пайплайн агрегации модов SR HD',
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__)
    ap.add_argument('--config', default=str(CONFIG))
    ap.add_argument('--no-download', action='store_true')
    ap.add_argument('--check', action='store_true', help='контрольная пересборка (медленно)')
    ap.add_argument('--commit', action='store_true')
    ap.add_argument('--release', action='store_true')
    ap.add_argument('--only', default=None, help='только юнит с этим name')
    ap.add_argument('--camp', default=None, help='только лагерь (original/redux/universe/shared)')
    ap.add_argument('--force', action='store_true', help='игнорировать lock')
    ap.add_argument('--assets', action='store_true',
                    help='режим ассет-трека: упаковать новые блобы в чанки <2ГБ и залить')
    ap.add_argument('--no-upload', action='store_true',
                    help='с --assets: только собрать чанки локально, без Release')
    ap.add_argument('--lean', action='store_true',
                    help='удалять скачанный архив из cache/ после обработки юнита '
                         '(экономит диск; --assets потом потребует пере-скачивания)')
    ap.add_argument('--code-release', action='store_true',
                    help='перегенерировать код-трек релизы по ВСЕМ юнитам в mods/ '
                         '(не только изменившимся) и опубликовать')
    ap.add_argument('--fetch', action='store_true',
                    help='с --assets: докачивать юнит, если его нет в cache/')
    ap.add_argument('--regroup', action='store_true',
                    help='перегруппировать уже залитые на HF ассеты ПО МОДАМ '
                         '(скачать с HF -> переупаковать -> залить -> заменить локальный индекс)')
    ap.add_argument('--code-track', action='store_true',
                    help='нарезать КОД по модам (из mods/<юнит>/code/) и залить на HF '
                         '+ code.manifest.json (без GDrive)')
    ap.add_argument('--descriptors', action='store_true',
                    help='сгенерировать дескрипторы модов (descriptors/<id>.json + catalog.json) '
                         'из ModuleInfo.txt + манифестов (Фаза 1)')
    ap.add_argument('--publish-index', action='store_true',
                    help='залить state/asset_index.json на HF (chunk_index_url для дескрипторов)')
    ap.add_argument('--fill-missing', action='store_true',
                    help='долить на HF код-блобы, на которые ссылаются манифесты, но '
                         'которых нет в asset_index (из git); ассет-дыры сообщить. '
                         'С --no-upload — только посчитать (dry-run)')
    ap.add_argument('--cloud', action='store_true',
                    help='облачный режим: manual-юниты (тяжёлые, manual:true) НЕ обрабатывать, '
                         'только детектить изменения -> state/manual_pending.json (для уведомления)')
    ap.add_argument('--check-content', action='store_true',
                    help='проверить датники CFG уже разложенных юнитов (mods/<юнит>/code/; '
                         'файлы крупнее порога кода лежат только на HF и не проверяются) '
                         '-> state/content_check.json. Обычный прогон проверяет распаковку сам')
    a = ap.parse_args()

    cfg = load_json(a.config, None)
    if cfg is None:
        print(f'ERROR: конфиг не найден: {a.config}', file=sys.stderr)
        sys.exit(1)

    if a.only and not any(u['name'] == a.only for u in cfg['units']):
        if a.cloud:
            record_failure(a.only, '--only', 'неизвестный юнит')
        ap.error(f'неизвестный юнит --only: {a.only}')
    prune_excluded_mods(cfg)

    # Автономные подкоманды (НЕ требуют декомпилятора/GDrive/юнитов) — диспатчим первыми,
    # чтобы они работали и в облаке (workflow без репо декомпилятора).
    if a.regroup:
        print('=== Перегруппировка ассетов по модам (из HF) ===')
        regroup_assets(cfg)
        return

    if a.code_track:
        print('=== Код-трек по модам (на HF) ===')
        code_track(cfg)
        return

    if a.fill_missing:
        print('=== Долив недостающих блобов (verify-and-fill) ===')
        fill_missing(cfg, dry=a.no_upload)
        return

    if a.descriptors:
        print('=== Генерация дескрипторов модов (Фаза 1) ===')
        build_descriptors(cfg)
        return

    if a.publish_index:
        store_cfg = cfg.get('asset_store', {})
        repo_id = store_cfg.get('hf_repo')
        token = _hf_token(store_cfg)
        if not repo_id or not token:
            record_failure('—', 'publish-index', 'нет hf_repo/HF_TOKEN')
            return
        ok = _hf_put(repo_id, str(ASSET_INDEX), token)
        print(f'asset_index.json -> HF ({repo_id}): {"OK" if ok else "FAIL"}')
        if not ok:
            record_failure('—', 'индекс на HF', f'asset_index.json не залит ({repo_id})')
        return

    run_py = (REPO / cfg['decompiler_run_py']).resolve()
    if not run_py.exists():
        print(f'ERROR: декомпилятор не найден: {run_py}', file=sys.stderr)
        sys.exit(1)
    policy = cfg['asset_policy']

    lock_before = load_json(LOCK, {})
    lock = dict(lock_before)
    changed_by_camp = {}
    remote = cfg.get('rclone', {}).get('remote', 'gdrive')
    rclone_exe = _find_rclone()

    if a.only:
        # явно названный юнит запускаем независимо от enabled
        units = [u for u in cfg['units'] if u['name'] == a.only]
    else:
        units = [u for u in cfg['units'] if u.get('enabled', True)]
        if a.camp:
            units = [u for u in units if u['camp'] == a.camp]
    if not units:
        print('Нет включённых юнитов под выбранные фильтры.')
        return

    datfile = dat_reader(run_py)
    sources = _ContentSources(cfg['units'], datfile,
                              run_py.parent / 'Space Rangers HD A War Apart/CFG/CacheData.dat')

    if a.check_content:
        if datfile is None:
            sys.exit(1)
        print(f'=== Проверка содержимого: {len(units)} юнитов (mods/<юнит>/code/) ===')
        results = {}
        for unit in units:
            code_dir = MODS / unit['camp'] / unit['name'] / 'code'
            if not code_dir.is_dir():
                continue
            assets = load_json(code_dir.parent / 'assets.manifest.json', {}).get('files')
            findings = sources.check(unit, code_dir, asset_paths=assets)
            print_findings(unit['name'], findings)
            results[unit['name']] = {'sha256': lock.get(unit['name'], {}).get('sha256'),
                                     'findings': findings}
        save_content_report(results)
        bad = sum(1 for r in results.values() if r['findings'])
        print(f'--- юнитов с находками: {bad} из {len(results)} ---')
        return

    if a.code_release:
        repo_slug = cfg.get('github', {}).get('repo', '')
        camps = {}
        for ud in sorted(MODS.glob('*/*')):
            if (ud / 'meta.json').exists():
                camps.setdefault(ud.parent.name, []).append(ud.name)
        print(f'=== Код-трек релизы по всем юнитам: {sum(len(v) for v in camps.values())} в {len(camps)} лагерях ===')
        for camp, names in camps.items():
            bundle = build_code_bundle(camp, names)
            tag = f'{cfg["github"].get("release_tag_prefix","")}{camp}-code-{stamp()}'
            notes = f'# Код-трек {camp} (все {len(names)} юнитов) {now_iso()}\n\n' + \
                    '\n'.join(f'- {n}' for n in names)
            print(f'  {camp}: {len(names)} юнитов -> {bundle.name} ({human(bundle.stat().st_size)})')
            publish_release(repo_slug, tag, notes, [bundle])
        return

    if a.assets:
        print(f'=== Ассет-трек: {len(units)} юнитов ===')
        build_asset_track(cfg, units, do_upload=not a.no_upload,
                          repo_slug=cfg.get('github', {}).get('repo', ''),
                          fetch=a.fetch, lean=a.lean, remote=remote)
        return

    # Релизы GitHub: файл, который не берёт ни один юнит, — новая версия или фиксы под неё.
    # Маски юнитов закреплены за версией, сам он в каталог не поедет: сообщить (в сводку ❌).
    if not a.only and not a.no_download:
        unclaimed, rel_errors = gh_release_unclaimed(cfg)
        for key, names in unclaimed.items():
            record_failure(key, 'релиз GitHub',
                           'файлы не берёт ни один юнит (новая версия? поправьте маски '
                           f'assets или github_release_ignore): {", ".join(names)}')
        for key, err in rel_errors.items():
            record_failure(key, 'релиз GitHub', f'сверка с юнитами не выполнена: {err}')

    if datfile is None and a.cloud:
        record_failure('—', 'проверка содержимого', 'не удалось загрузить srblockpar')
    manual_pending = []
    content_results = {}
    failed_units = set()
    by_name = {u['name']: u for u in cfg['units']}
    for unit in units:
        name, camp = unit['name'], unit['camp']
        print(f'\n=== [{camp}] {name} — {unit.get("display_name", name)} ===')

        prev = lock_before.get(name, {})

        # Разовая выкладка: ссылки на раздачу нет (ни gdrive, ни url) — автор прислал архив
        # один раз. Облаку взять его неоткуда; локально архив лежит в cache/<имя>.<ext>,
        # куда его кладут руками (см. README, «Разовая выкладка»).
        oneoff = not unit_source(unit)
        if oneoff and a.cloud:
            print('  разовая выкладка без ссылки — облако пропускает')
            continue
        no_download = a.no_download or oneoff

        # Предзагрузочная проверка: спрашиваем у GDrive контрольную сумму/отпечаток
        # БЕЗ скачивания. Если совпал с локом — не качаем вообще.
        folder_files = {}
        sig = None if no_download else remote_signature(unit, rclone_exe, remote, folder_files)

        # Облако: тяжёлые manual-юниты НЕ обрабатываем — только детектим изменение
        # (lock не трогаем, останется pending до локального прогона).
        if a.cloud and unit.get('manual'):
            if not sig and not a.force and not no_download:
                record_failure(name, 'проверка базы', 'не удалось получить отпечаток раздачи')
                failed_units.add(name)
            elif a.force or (sig and prev.get('remote_sig') != sig):
                manual_pending.append({'name': name, 'camp': camp,
                                       'display_name': unit.get('display_name', name)})
                print(f'  [MANUAL-CHANGED] {name}: изменился на GDrive — нужен локальный прогон')
            else:
                print('  manual-юнит без изменений (облако пропускает)')
            continue

        if not a.force and not a.check and sig and prev.get('remote_sig') == sig:
            print('  без изменений (метаданные GDrive) — не качаем')
            continue

        parent = unit.get('fix_parent') or FIX_PARENT.get(name)
        if parent:
            parent_unit = by_name.get(parent)
            parent_lock = lock.get(parent, {})
            reason = None
            if parent in failed_units:
                reason = f'база {parent} не обработана в этом прогоне'
            elif not parent_unit or not parent_lock:
                reason = f'нет обработанной базы {parent}'
            else:
                parent_sig = remote_signature(parent_unit, rclone_exe, remote)
                if not parent_sig:
                    reason = f'не удалось проверить отпечаток базы {parent}'
                elif parent_sig != parent_lock.get('remote_sig'):
                    reason = f'база {parent} изменилась, сначала обновите её'
            if reason:
                record_failure(name, 'проверка базы', reason)
                failed_units.add(name)
                continue

        try:
            archive, digest = download(unit, no_download, remote, folder_files)
        except Exception as e:
            record_failure(name, 'скачивание', e)
            failed_units.add(name)
            continue

        # Откат для случая, когда метаданные недоступны (sig is None): сравниваем
        # по хэшу уже скачанного файла.
        if not a.force and sig is None and prev.get('sha256') == digest and not a.check:
            print('  без изменений — пропуск')
            if a.lean and not no_download:
                _drop_cache(name)
            continue

        # Изоляция: сбой/таймаут на одном юните не должен ронять весь прогон.
        try:
            extracted = _prepare_unit(cfg, unit, archive, EXTRACT / name)
            # По живой распаковке: здесь все файлы, и крупные, что уйдут только на HF.
            findings = sources.check(unit, extracted) if datfile is not None else None
            if findings is not None:
                print_findings(name, findings)

            rson_tmp = RSON_TMP / name
            decompile(extracted, rson_tmp, run_py, a.check)

            unit_dir = MODS / camp / name
            n_rson = collect_rson(rson_tmp, unit_dir / 'rson')
            manifest, (cn, cb), (an, ab) = classify(extracted, unit_dir / 'code', policy)
            save_json(unit_dir / 'assets.manifest.json',
                      {'asset_count': an, 'asset_bytes': ab, 'files': manifest})
            # code.manifest пишем ЗДЕСЬ, пока распаковка живая и mtime = дата
            # РАЗРАБОТЧИКА. Раньше для обычных юнитов его строил code_track — а он идёт
            # в облаке ПОСЛЕ шага «Push detected changes», где отклонённый push делает
            # `git rebase origin/master` и переписывает рабочую копию: mtime становится
            # временем ребейза. Для существующих юнитов дату спасал prev по rel-пути, а
            # НОВЫЙ юнит спасать нечем — zelmods_old приехал с датой прогона вместо
            # 2020-2021 (ассеты, чей манифест пишется здесь же, даты сохранили).
            # prev передаём, чтобы даты уже известных файлов не переставились.
            prev_cm = load_json(unit_dir / 'code.manifest.json', {}).get('files', {})
            save_json(unit_dir / 'code.manifest.json',
                      {'files': _build_code_manifest(unit_dir / 'code', prev_cm)})
            sources.keys.pop(name, None)  # later fixes must see the newly published parent
            save_json(unit_dir / 'meta.json', {
                'name': name, 'camp': camp, 'role': unit.get('role'),
                'display_name': unit.get('display_name', name),
                'load_order': unit.get('load_order'),
                'known_version': unit.get('known_version') or None,
                'source_url': unit_source(unit) or None, 'kind': unit.get('kind'),
                'sha256': digest,
                'rson_count': n_rson,
                'code_files': cn, 'code_bytes': cb,
                'asset_files': an, 'asset_bytes': ab,
                'updated_at': now_iso(),
            })

            lock[name] = {'sha256': digest, 'remote_sig': sig or digest,
                          'camp': camp, 'rson_count': n_rson,
                          'code_files': cn, 'asset_files': an, 'updated_at': now_iso()}
            save_json(LOCK, lock)            # инкрементально — crash-safe прогресс
            changed_by_camp.setdefault(camp, []).append(name)
            if findings is not None:
                content_results[name] = {'sha256': digest, 'findings': findings}
            print(f'  код: {cn} файлов / {human(cb)} (+{n_rson} .rson)  |  '
                  f'ассеты: {an} / {human(ab)} (в манифесте)')
        except Exception as e:
            record_failure(name, 'обработка', e)
            failed_units.add(name)
        finally:
            shutil.rmtree(EXTRACT / name, ignore_errors=True)
            shutil.rmtree(RSON_TMP / name, ignore_errors=True)
            if a.lean and not oneoff:
                _drop_cache(name)

    save_json(LOCK, lock)
    if content_results:
        save_content_report(content_results)

    # Облако: сводка прогона для Telegram-уведомлений (changed = обработанные авто-юниты,
    # manual = тяжёлые, требующие локального прогона, content = находки проверки содержимого
    # у обработанных; сбои юнитов — в state/failures.log).
    if a.cloud:
        changed_names = [n for names in changed_by_camp.values() for n in names]
        _save_cloud_state('manual_pending.json', {'pending': manual_pending})
        summary = {'changed': changed_names, 'failed_units': sorted(failed_units),
                   'manual': [m['name'] for m in manual_pending],
                   'content': {n: r['findings'] for n, r in content_results.items()
                               if r['findings']}}
        _save_cloud_state('cloud_summary.json', summary)
        # Notifications must survive a rebase and must never read a previous run.
        if os.environ.get('SR_CLOUD_SUMMARY'):
            save_json(os.environ['SR_CLOUD_SUMMARY'], dict(summary, checked_at=now_iso()))
        if manual_pending:
            names = ', '.join(m['name'] for m in manual_pending)
            print(f'\n[MANUAL-PENDING] требуют локального прогона: {names}')

    total_changed = sum(len(v) for v in changed_by_camp.values())
    print(f'\n--- Итого: изменилось {total_changed} юнитов в {len(changed_by_camp)} лагерях ---')
    for camp, names in changed_by_camp.items():
        print(f'   {camp}: {", ".join(names)}')

    if failed_units:
        print(f'Ошибок по юнитам: {len(failed_units)} — {", ".join(sorted(failed_units))}')
    if a.commit or a.release:
        all_changed = [n for names in changed_by_camp.values() for n in names]
        git_commit(all_changed)
    if a.release:
        repo_slug = cfg.get('github', {}).get('repo', '')
        if not repo_slug:
            record_failure('—', 'release', 'не задан github.repo')
        elif not changed_by_camp:
            print('  release: нечего публиковать')
        else:
            for camp, names in changed_by_camp.items():
                bundle = build_code_bundle(camp, names)
                tag = f'{cfg["github"].get("release_tag_prefix","")}{camp}-code-{stamp()}'
                notes = f'# Код-трек {camp} {now_iso()}\n\n' + \
                        '\n'.join(f'- {n}' for n in names)
                publish_release(repo_slug, tag, notes, [bundle])
    return bool(failed_units)


if __name__ == '__main__':
    sys.exit(main())
