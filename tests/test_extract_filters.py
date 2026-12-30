# -*- coding: utf-8 -*-
"""Фильтры архивов-братьев в раздаче-папке (include/exclude).

include нужен, когда в одной GDrive-папке лежат варианты пака под разные базы
(Solyanka For_Redux vs For_Original). exclude — когда рядом с обычными модами лежит
АЛЬТЕРНАТИВНАЯ версия одного из них (zelmods: ZelDomiks «новая» и «старая + фиксы
DrKles»): её выносим в отдельный юнит, чтобы у игрока был выбор версии. Именно
exclude, а не перечисление остальных через include — иначе новый архив, который автор
добавит в раздачу, молча выпал бы из каталога.

Запускать: python -m unittest discover -s tests -t .
"""
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'pipeline'))
import aggregate  # noqa: E402


class ExtractFilterTests(unittest.TestCase):
    ARCS = {
        'ZelDomiks (новая версия от Zelenium).zip': 'OtherMods/ZelDomiks',
        'ZelDomiksOld (старая версия от Zelenium + фиксы от DrKles).zip': 'OtherMods/ZelDomiks',
        'ZelPirates.zip': 'OtherMods/ZelPirates',
        'ZelKligs.zip': 'OtherMods/ZelKligs',
    }

    def _folder(self, root):
        """Раздача-папка из нескольких архивов, как на GDrive."""
        src = root / 'gdrive'
        src.mkdir()
        for arc, mod in self.ARCS.items():
            with zipfile.ZipFile(src / arc, 'w') as z:
                z.writestr(f'Mods/{mod}/ModuleInfo.txt', arc.encode('utf-8'))
        return src

    def _unpacked(self, dest):
        return sorted(p.name for p in dest.iterdir() if p.is_dir())

    def _run(self, include=None, exclude=None):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = Path(d.name)
        return self._unpacked(aggregate.extract(self._folder(root), root / 'out',
                                                include, exclude))

    def test_without_filters_everything_unpacks(self):
        self.assertEqual(len(self._run()), 4)

    def test_exclude_drops_only_the_alternative_version(self):
        got = self._run(exclude=['ZelDomiksOld*'])
        self.assertNotIn('ZelDomiksOld (старая версия от Zelenium + фиксы от DrKles)_unpacked', got)
        self.assertIn('ZelDomiks (новая версия от Zelenium)_unpacked', got)
        self.assertIn('ZelPirates_unpacked', got)      # прочие моды раздачи целы
        self.assertIn('ZelKligs_unpacked', got)

    def test_include_takes_only_the_alternative_version(self):
        """Парный юнит zelmods_old: из той же раздачи берём ТОЛЬКО старую версию."""
        self.assertEqual(self._run(include=['ZelDomiksOld*']),
                         ['ZelDomiksOld (старая версия от Zelenium + фиксы от DrKles)_unpacked'])

    def test_include_prefix_does_not_catch_the_longer_name(self):
        """'ZelDomiks (…' не должен цеплять 'ZelDomiksOld (…' — пробел разделяет."""
        self.assertEqual(self._run(include=['ZelDomiks (*']),
                         ['ZelDomiks (новая версия от Zelenium)_unpacked'])

    def test_exclude_wins_over_include(self):
        self.assertEqual(self._run(include=['Zel*'], exclude=['ZelDomiksOld*',
                                                              'ZelKligs*']),
                         ['ZelDomiks (новая версия от Zelenium)_unpacked',
                          'ZelPirates_unpacked'])

    def test_two_units_over_one_folder_cover_it_without_overlap(self):
        """zelmods (exclude) + zelmods_old (include) = вся раздача, без пересечения."""
        main = set(self._run(exclude=['ZelDomiksOld*']))
        old = set(self._run(include=['ZelDomiksOld*']))
        self.assertEqual(main & old, set())
        self.assertEqual(len(main | old), len(self.ARCS))


class VariantDefaultOrderTests(unittest.TestCase):
    """Какой источник станет default_source мода в каталоге."""

    @staticmethod
    def _v(source, mods_in_unit, files, rank=0):
        return {'source': source, 'unit_mod_count': mods_in_unit,
                'code_files': files, 'asset_files': 0, 'default_rank': rank}

    def _order(self, *variants):
        return [v['source'] for v in sorted(variants, key=aggregate._variant_default_key)]

    def test_specialised_unit_wins_over_compilation(self):
        """Авторская раздача одного мода лучше сборника — правило не изменилось."""
        self.assertEqual(
            self._order(self._v('redux/community_mods', 40, 9),
                        self._v('redux/drkles_mod', 1, 9))[0],
            'redux/drkles_mod')

    def test_default_rank_pushes_a_unit_out_of_the_default_slot(self):
        """zelmods_old — юнит из одного мода, но версия в нём заведомо старая."""
        self.assertEqual(
            self._order(self._v('universe/zelmods_old', 1, 7, rank=1),
                        self._v('universe/zelmods', 5, 8))[0],
            'universe/zelmods')

    def test_more_files_wins_on_a_tie(self):
        self.assertEqual(
            self._order(self._v('a/small', 2, 3), self._v('a/big', 2, 30))[0], 'a/big')

    def test_missing_rank_defaults_to_zero(self):
        v = {'source': 'a/u', 'unit_mod_count': 1, 'code_files': 1, 'asset_files': 0}
        self.assertEqual(aggregate._variant_default_key(v)[0], 0)


class FolderFilterAndFhdNativeRouteTests(unittest.TestCase):
    """Фильтрация папок GDrive (rclone + remote_signature) и маршрутизация FHDNative."""

    def test_folder_archive_allowed_matches_extract_semantics(self):
        # Архивы фильтруются регистронезависимо, exclude сильнее include
        self.assertTrue(aggregate._folder_archive_allowed('FHD_OnlineChat_0.31(exe).zip', include=['*(exe)*']))
        self.assertFalse(aggregate._folder_archive_allowed('FHD_Trade-v6.5.4.rar', include=['*(exe)*']))
        self.assertFalse(aggregate._folder_archive_allowed('FHD_OnlineChat_0.31(exe).zip', exclude=['*(exe)*']))
        self.assertTrue(aggregate._folder_archive_allowed('FHD_Trade-v6.5.4.rar', exclude=['*(exe)*', 'FHD_FON*']))
        # Неархивный файл не режется фильтрами архивов
        self.assertTrue(aggregate._folder_archive_allowed('README.txt', include=['*(exe)*']))

    def test_rclone_folder_filters_order_and_archive_fallback(self):
        self.assertEqual(aggregate._rclone_folder_filters(), [])
        self.assertEqual(
            aggregate._rclone_folder_filters(include=['*(exe)*']),
            ['--ignore-case', '--filter', '+ *(exe)*',
             '--filter', '- *.zip', '--filter', '- *.rar', '--filter', '- *.7z'],
        )
        self.assertEqual(
            aggregate._rclone_folder_filters(exclude=['*(exe)*', 'FHD_FON*']),
            ['--ignore-case',
             '--filter', '- *(exe)*.zip', '--filter', '- *(exe)*.rar', '--filter', '- *(exe)*.7z',
             '--filter', '- FHD_FON*.zip', '--filter', '- FHD_FON*.rar', '--filter', '- FHD_FON*.7z'],
        )

    def test_remove_excluded_paths_strips_unpacked_wrapper(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            keep = root / 'FHD_FindQuest_unpacked' / 'FHDNative' / 'symbols.ini'
            drop1 = root / 'FHD_FindQuest_unpacked' / 'FHDNative' / 'SDK' / 'fhd_core.c'
            drop2 = root / 'FHD_Wormhole_unpacked' / 'SOURCE' / 'build.py'
            for p in (keep, drop1, drop2):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('x', encoding='utf-8')
            n = aggregate._remove_excluded_paths(root, ['FHDNative/SDK/*', 'SOURCE/*'])
            self.assertEqual(n, 2)
            self.assertTrue(keep.exists())
            self.assertFalse(drop1.exists())
            self.assertFalse(drop2.exists())

    def test_game_root_recognizes_app_prefix_case_insensitively(self):
        for prefix in ('{app}', '{APP}', 'Pack_unpacked/{App}'):
            with self.subTest(prefix=prefix):
                self.assertTrue(aggregate._is_game_root_file(prefix + '/Rangers.exe'))
                self.assertTrue(aggregate._is_game_root_file(prefix + r'\DATA\file.dat'))
                self.assertFalse(aggregate._is_game_root_file(prefix + '/Mods/Foo/plugin.dll'))
        self.assertFalse(aggregate._is_game_root_file('{userdocs}/Rangers.exe'))

    def test_exclude_paths_strips_only_app_prefix_case_insensitively(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            drop = [root / '{APP}/SOURCE/build.py', root / 'Pack_unpacked/{App}/SOURCE/build.py']
            keep = [root / '{APP}/DATA/file.dat', root / '{userdocs}/SOURCE/build.py']
            for path in drop + keep:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            self.assertEqual(aggregate._remove_excluded_paths(root, ['SOURCE/*']), len(drop))
            self.assertEqual({p for p in root.rglob('*') if p.is_file()}, set(keep))

    def test_fhdnative_files_route_to_game_root(self):
        for rel in (
            'version.dll',
            'FHDCore.dll',
            'FHDNative.ini',
            'FHDNative/symbols.ini',
            'FHDNative/Plugins/FHDResolverProbe/FHDResolverProbe.FHDPlugin.dll',
            'FHD_Artifacts_0.9(exe)_unpacked/FHDNative/overrides.ini',
            'FHD_Artifacts_0.9(exe)_unpacked/FHDNative.ini',
        ):
            self.assertTrue(aggregate._is_game_root_file(rel), rel)
            self.assertIsNone(aggregate._after_mods(rel), rel)
        self.assertEqual(
            aggregate._after_mods('FHD_Artifacts_0.9(exe)_unpacked/Mods/FHD_MODS/FHD_Artifacts/ModuleInfo.txt'),
            'FHD_MODS/FHD_Artifacts/ModuleInfo.txt',
        )


if __name__ == '__main__':
    unittest.main()
