# -*- coding: utf-8 -*-
"""Юнит из релиза GitHub по тегу (`github_release`) — Redux, Reflection и Community Mods
с 27.11.2026 (cheniska/Space-Rangers-Mods, теги redux / reflection / community).

Файлы берутся по маскам `assets` (минус `assets_exclude`); отпечаток без скачивания —
из имён, размеров и sha256, которые отдаёт API; скачанное сверяется с ними же.

Запускать: python -m unittest discover -s tests -t .
"""
import hashlib
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'pipeline'))
import aggregate  # noqa: E402

REL = 'https://github.com/cheniska/Space-Rangers-Mods/releases/tag/redux'
DL = 'https://github.com/cheniska/Space-Rangers-Mods/releases/download/redux/'


def _asset(name, data, **kw):
    a = {'name': name, 'size': len(data), 'state': 'uploaded',
         'digest': 'sha256:' + hashlib.sha256(data).hexdigest(),
         'browser_download_url': DL + name, 'updated_at': '2026-11-27T15:00:00Z'}
    a.update(kw)
    return a


class GithubReleaseTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.cache = Path(d.name) / 'cache'
        for p in (patch.object(aggregate, 'CACHE', self.cache),
                  patch.dict(aggregate._GH_RELEASES, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        self.files = {
            'Universe_Redux_1.7.0.exe': b'MZ-installer',
            'Universe_Redux_1.7.0-1.bin': b'part-one',
            'Universe_Redux_1.7.0-2.bin': b'part-two',
            'Universe_Redux_1.6_Fixes_2026-11-27.7z': b'7z\xbc\xaf\x27\x1cold-fixes',
        }
        self.release = {'assets': [_asset(n, b) for n, b in self.files.items()]}
        self.base = {'name': 'redux_base_installer', 'camp': 'redux', 'kind': 'folder',
                     'github_release': REL,
                     'assets': ['Universe_Redux_1.7.0.exe', 'Universe_Redux_1.7.0-*.bin']}
        self.fixes = {'name': 'redux_fixes', 'camp': 'redux', 'kind': 'file',
                      'github_release': REL, 'assets': ['Universe_Redux_1.6_Fixes_*']}
        self.calls = []

    def _api(self):
        return patch.object(aggregate, '_gh_release_json', return_value=self.release)

    def _serve(self, override=None):
        def fake(url, dest, token=None, timeout=300):
            self.assertTrue(url.startswith(DL), url)
            name = url[len(DL):]
            self.calls.append(name)
            Path(dest).write_bytes((override or {}).get(name, self.files[name]))
            return dest
        return patch.object(aggregate, 'download_url', side_effect=fake)

    def test_ref_and_source(self):
        self.assertEqual(('cheniska/Space-Rangers-Mods', 'redux'), aggregate.gh_release_ref(REL))
        self.assertIsNone(aggregate.gh_release_ref('https://github.com/a/b/releases/latest'))
        self.assertEqual(REL, aggregate.unit_source(self.base))

    def test_masks_select_files(self):
        with self._api():
            got = [a['name'] for a in aggregate.gh_release_assets(self.base)]
            self.assertEqual(['Universe_Redux_1.7.0-1.bin', 'Universe_Redux_1.7.0-2.bin',
                              'Universe_Redux_1.7.0.exe'], got)
            wide = dict(self.base, assets=['universe_redux_*'], assets_exclude=['*fixes*'])
            self.assertEqual(got, [a['name'] for a in aggregate.gh_release_assets(wide)])

    def test_unfinished_upload_and_path_names(self):
        self.release['assets'].append(_asset('Universe_Redux_1.7.0-3.bin', b'x', state='new'))
        with self._api():
            self.assertNotIn('Universe_Redux_1.7.0-3.bin',
                             [a['name'] for a in aggregate.gh_release_assets(self.base)])
        self.release['assets'].append(_asset('../Universe_Redux_1.7.0-9.bin', b'x'))
        with self._api(), self.assertRaises(ValueError):
            aggregate.gh_release_assets(dict(self.base, assets=['*']))

    def test_signature_without_download(self):
        with self._api():
            s1 = aggregate.remote_signature(self.base, None, 'gdrive')   # rclone не нужен
            self.assertEqual(s1, aggregate.remote_signature(self.base, 'rclone', 'gdrive'))
            # фиксы в том же релизе на отпечаток базы не влияют
            self.release['assets'][-1]['digest'] = 'sha256:' + '0' * 64
            self.assertEqual(s1, aggregate.remote_signature(self.base, None, 'gdrive'))
            self.release['assets'][1]['digest'] = 'sha256:' + '1' * 64
            self.assertNotEqual(s1, aggregate.remote_signature(self.base, None, 'gdrive'))
            self.assertIsNone(aggregate.remote_signature(
                dict(self.base, assets=['Universe_Redux_1.8*']), None, 'gdrive'))
        with patch.object(aggregate, '_gh_release_json', side_effect=RuntimeError('DPI')), \
                redirect_stdout(io.StringIO()):
            self.assertIsNone(aggregate.remote_signature(self.base, None, 'gdrive'))
        self.assertEqual([], self.calls)

    def test_folder_download_verifies_and_reuses(self):
        out = self.cache / 'redux_base_installer.folder'
        out.mkdir(parents=True)
        (out / 'Universe_Redux_1.6.exe').write_bytes(b'old')          # прошлая версия
        (out / 'Universe_Redux_1.7.0-1.bin').write_bytes(b'part-one')  # уже скачан
        with self._api(), self._serve(), redirect_stdout(io.StringIO()):
            p, digest = aggregate.download(self.base, False)
        self.assertEqual(out, p)
        self.assertEqual(['Universe_Redux_1.7.0-1.bin', 'Universe_Redux_1.7.0-2.bin',
                          'Universe_Redux_1.7.0.exe'], sorted(x.name for x in out.iterdir()))
        self.assertEqual(['Universe_Redux_1.7.0-2.bin', 'Universe_Redux_1.7.0.exe'],
                         sorted(self.calls))
        self.assertEqual(aggregate.dir_hash(out), digest)

    def test_corrupt_download_is_an_error(self):
        bad = {'Universe_Redux_1.7.0-2.bin': b'part-TWO'}               # тот же размер
        with self._api(), self._serve(bad), redirect_stdout(io.StringIO()), \
                self.assertRaises(RuntimeError):
            aggregate.download(self.base, False)
        self.assertEqual(aggregate.GH_API_TRIES, self.calls.count('Universe_Redux_1.7.0-2.bin'))
        self.assertFalse((self.cache / 'redux_base_installer.folder' /
                          'Universe_Redux_1.7.0-2.bin').exists())

    def test_file_unit_needs_exactly_one_file(self):
        with self._api(), self._serve(), redirect_stdout(io.StringIO()):
            p, digest = aggregate.download(self.fixes, False)
            self.assertEqual(self.cache / 'redux_fixes.7z', p)
            self.assertEqual(aggregate.sha256_file(p), digest)
            with self.assertRaises(RuntimeError):
                aggregate.download(dict(self.fixes, assets=['Universe_Redux_*']), False)
            with self.assertRaises(RuntimeError):
                aggregate.download(dict(self.fixes, assets=['Nothing_*']), False)

    def test_no_download_uses_cache(self):
        with self.assertRaises(FileNotFoundError):
            aggregate.download(self.base, True)
        out = self.cache / 'redux_base_installer.folder'
        out.mkdir(parents=True)
        (out / 'Universe_Redux_1.7.0.exe').write_bytes(b'MZ')
        self.assertEqual((out, aggregate.dir_hash(out)), aggregate.download(self.base, True))

    def test_unclaimed_files_are_reported(self):
        cfg = {'units': [self.base, dict(self.fixes, enabled=False)]}
        self.release['assets'].append(_asset('Universe_Redux_1.8.0.exe', b'x', state='starter'))
        with self._api():
            self.assertEqual(({'cheniska/Space-Rangers-Mods@redux':
                               ['Universe_Redux_1.6_Fixes_2026-11-27.7z']}, {}),
                             aggregate.gh_release_unclaimed(cfg))
            cfg['github_release_ignore'] = {
                'cheniska/Space-Rangers-Mods@redux': ['Universe_Redux_1.6_*']}
            self.assertEqual(({}, {}), aggregate.gh_release_unclaimed(cfg))
            cfg['units'][1]['enabled'] = True
            del cfg['github_release_ignore']
            self.assertEqual(({}, {}), aggregate.gh_release_unclaimed(cfg))
            cfg['units'][0] = dict(self.base, assets=[False])          # битая маска
            un, err = aggregate.gh_release_unclaimed(cfg)
            self.assertIn('cheniska/Space-Rangers-Mods@redux', err)

    def test_unclaimed_api_failure_is_an_error_not_a_file(self):
        with patch.object(aggregate, '_gh_release_json', side_effect=RuntimeError('DPI')):
            un, err = aggregate.gh_release_unclaimed({'units': [self.base]})
        self.assertEqual({}, un)
        self.assertIn('DPI', err['cheniska/Space-Rangers-Mods@redux'])

    def test_no_digest_means_no_cache_reuse(self):
        for a in self.release['assets']:
            a['digest'] = None
        out = self.cache / 'redux_base_installer.folder'
        out.mkdir(parents=True)
        (out / 'Universe_Redux_1.7.0-1.bin').write_bytes(b'part-OLD')   # тот же размер
        with self._api(), self._serve(), redirect_stdout(io.StringIO()):
            aggregate.download(self.base, False)
        self.assertIn('Universe_Redux_1.7.0-1.bin', self.calls)
        self.assertEqual(b'part-one', (out / 'Universe_Redux_1.7.0-1.bin').read_bytes())

    def test_windows_unsafe_names_are_rejected(self):
        for bad in ('AUX.zip', 'com1.bin', 'x:y.zip', 'name. '):
            rel = {'assets': [_asset(bad, b'x')]}
            with self.assertRaises(ValueError, msg=bad):
                aggregate.gh_release_assets(dict(self.base, assets=['*']), rel)
        rel = {'assets': [_asset('A.zip', b'x'), _asset('a.zip', b'y')]}
        with self.assertRaises(ValueError):
            aggregate.gh_release_assets(dict(self.base, assets=['*']), rel)


class DisabledFixUnitTests(unittest.TestCase):
    """Выключенный фикс (фиксы прошлой версии базы) не накладывается на базу и не
    попадает в каталог, хотя его опись в mods/ хранится."""

    def test_disabled_fix_is_not_folded(self):
        cfg = {'units': [
            {'name': 'redux_base_installer', 'camp': 'redux', 'role': 'pack'},
            {'name': 'redux_fixes', 'camp': 'redux', 'role': 'fixes', 'enabled': False}]}
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        fdir = Path(d.name) / 'mods' / 'redux' / 'redux_fixes'
        fdir.mkdir(parents=True)
        (fdir / 'code.manifest.json').write_text(
            '{"files": {"Mods/X/ModuleInfo.txt": {"sha256": "aa", "size": 1}}}',
            encoding='utf-8')
        variants = {'X': [{'source': 'redux/redux_base_installer', 'path': 'd/x.json'}]}
        with patch.object(aggregate, 'MODS', Path(d.name) / 'mods'), \
                patch.object(aggregate, 'load_json', wraps=aggregate.load_json) as lj, \
                redirect_stdout(io.StringIO()):
            aggregate._fold_fix_overlays(cfg, variants)
        self.assertFalse(any('redux_fixes' in str(c.args[0]) for c in lj.call_args_list))


if __name__ == '__main__':
    unittest.main()
