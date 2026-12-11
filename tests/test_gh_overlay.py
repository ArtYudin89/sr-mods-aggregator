import io
import tempfile
import unittest
import zipfile
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tests.test_github_release import _asset, aggregate


RELEASE = 'Solar_Release_2026-11-27.zip'
FIXES = 'Solar_Fixes.zip'
REL = 'https://github.com/cheniska/Space-Rangers-Mods/releases/tag/solar'
DL = REL.replace('/tag/', '/download/') + '/'


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as archive:
        for name, data in files.items():
            archive.writestr(zipfile.ZipInfo(name), data)  # одинаковый mtime всех файлов
    return buf.getvalue()


class GithubOverlayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.unit = {'name': 'solar', 'kind': 'file', 'github_release': REL,
                     'assets': ['Solar_Release_*.zip', 'Solar_Fixes*.zip'], 'overlay': True}
        self.files = {}
        self.release = {'assets': []}
        self.fetched = []
        self.output = io.StringIO()
        self.add_archive(RELEASE, {'Rangers.exe': b'base', 'Mods/Solar/keep.txt': b'keep',
                                   'nested.zip': _zip({'inside.txt': b'old'}),
                                   'move/to_file.txt': b'old', 'swap': b'file'})
        self.add_archive(FIXES, {'Rangers.exe': b'fix!', 'Mods/Solar/added.dll': b'dll',
                                 'nested.zip': _zip({'inside.txt': b'new'}),
                                 'move': b'now a file', 'swap/to_dir.txt': b'now a dir'})
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        for context in (patch.object(aggregate, 'CACHE', self.root / 'cache'),
                        patch.object(aggregate, '_gh_release_json', return_value=self.release),
                        patch.object(aggregate, 'download_url', side_effect=self.serve),
                        redirect_stdout(self.output)):
            contexts.enter_context(context)

    def add_archive(self, name, contents, **kw):
        self.files[name] = _zip(contents)
        assets = self.release['assets']
        assets[:] = [asset for asset in assets if asset['name'] != name]
        assets.append(_asset(name, self.files[name], browser_download_url=DL + name, **kw))

    def serve(self, url, dest):
        self.assertTrue(url.startswith(DL), url)
        name = url[len(DL):]
        self.fetched.append(name)
        dest.write_bytes(self.files[name])
        return dest

    def test_later_layer_overwrites_and_preserves_tree(self):
        self.release['assets'].reverse()  # порядок API тоже не определяет порядок слоёв
        archive, _ = aggregate.download(self.unit, False)
        dest = aggregate._extract_unit(self.unit, archive, self.root / 'extracted')
        self.assertEqual([RELEASE, FIXES], self.fetched)
        self.assertEqual({'Rangers.exe': b'fix!', 'Mods/Solar/keep.txt': b'keep',
                          'Mods/Solar/added.dll': b'dll', 'nested_unpacked/inside.txt': b'new',
                          'move': b'now a file', 'swap/to_dir.txt': b'now a dir'},
                         {p.relative_to(dest).as_posix(): p.read_bytes()
                          for p in dest.rglob('*') if p.is_file()})

    def test_missing_optional_layer_matches_single_archive(self):
        self.release['assets'].pop()
        archive, _ = aggregate.download(self.unit, False)
        dest = aggregate._extract_unit(self.unit, archive, self.root / 'extracted')
        expected = aggregate.extract(archive / RELEASE, self.root / 'single')
        self.assertEqual([RELEASE], self.fetched)
        self.assertEqual(1, self.output.getvalue().count("слой 'Solar_Fixes*.zip' отсутствует"))
        self.assertEqual({p.relative_to(expected) for p in expected.rglob('*')},
                         {p.relative_to(dest) for p in dest.rglob('*')})
        for p in expected.rglob('*'):
            if p.is_file():
                self.assertEqual(p.read_bytes(), (dest / p.relative_to(expected)).read_bytes())

    def test_ambiguous_optional_layer_is_an_error_unless_excluded(self):
        self.add_archive('Solar_Fixes_old.zip', {})
        with self.assertRaisesRegex(RuntimeError, r'Solar_Fixes\*\.zip.*не более одного'):
            aggregate.download(self.unit, False)
        self.assertEqual([], self.fetched)
        unit = dict(self.unit, assets_exclude=['*_old.zip'])
        self.assertEqual([RELEASE, FIXES], [a['name'] for a in aggregate.gh_release_assets(unit)])

    def test_missing_required_layer_is_an_error(self):
        del self.release['assets'][0]
        with self.assertRaisesRegex(RuntimeError, r'Solar_Release_\*\.zip.*ровно один'):
            aggregate.download(self.unit, False)
        self.assertEqual([], self.fetched)

    def test_optional_layer_is_claimed(self):
        self.add_archive('Other.zip', {})
        unclaimed, errors = aggregate.gh_release_unclaimed({'units': [self.unit]})
        self.assertEqual({'cheniska/Space-Rangers-Mods@solar': ['Other.zip']}, unclaimed)
        self.assertEqual({}, errors)

    def test_new_optional_digest_changes_signature(self):
        first = aggregate.remote_signature(self.unit, None, None)
        self.release['assets'][1]['digest'] = 'sha256:' + '0' * 64
        second = aggregate.remote_signature(self.unit, None, None)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        self.assertEqual([], self.fetched)

    def test_cache_is_reused_only_for_matching_digest(self):
        archive, digest = aggregate.download(self.unit, False)
        with patch.object(aggregate, '_gh_release_json', side_effect=AssertionError('offline')):
            self.assertEqual((archive, digest), aggregate.download(self.unit, True))
        self.fetched.clear()
        # Искажённый байт без изменения размера должен привести к повторной загрузке.
        (archive / FIXES).write_bytes(b'x' + self.files[FIXES][1:])
        self.assertEqual((archive, digest), aggregate.download(self.unit, False))
        self.assertEqual([FIXES], self.fetched)

    def test_overlay_requires_github_release(self):
        with self.assertRaisesRegex(ValueError, 'overlay требует github_release'):
            aggregate.download(dict(self.unit, github_release=None), False)

    def test_overlay_latest_picks_newest_version_and_claims_older(self):
        unit = dict(self.unit, assets=['Solar_Release_0.5_*.zip', 'Solar_Fixes_0.5.*.zip'],
                    overlay='latest')
        self.release['assets'].clear()
        self.add_archive('Solar_Release_0.5_2026-12-02.zip',
                         {'Rangers.exe': b'base', 'Mods/Solar/keep.txt': b'keep'})
        self.add_archive('Solar_Fixes_0.5.2_2026-12-02.zip',
                         {'Rangers.exe': b'fix2', 'Mods/Solar/old.txt': b'old'})
        self.add_archive('Solar_Fixes_0.5.10_2026-12-10.zip',
                         {'Rangers.exe': b'fix10', 'Mods/Solar/new.txt': b'new'})
        self.add_archive('Solar_Fixes_0.5.9_2026-12-09.zip',
                         {'Rangers.exe': b'fix9'})
        self.add_archive('Solar_Release_0.6_2026-12-20.zip', {})

        archive, digest = aggregate.download(unit, False)
        dest = aggregate._extract_unit(unit, archive, self.root / 'extracted_latest')
        self.assertEqual(['Solar_Release_0.5_2026-12-02.zip', 'Solar_Fixes_0.5.10_2026-12-10.zip'],
                         self.fetched)
        self.assertEqual({'Rangers.exe': b'fix10', 'Mods/Solar/keep.txt': b'keep',
                          'Mods/Solar/new.txt': b'new'},
                         {p.relative_to(dest).as_posix(): p.read_bytes()
                          for p in dest.rglob('*') if p.is_file()})
        with patch.object(aggregate, '_gh_release_json', side_effect=AssertionError('offline')):
            self.assertEqual((archive, digest), aggregate.download(unit, True))

        unclaimed, errors = aggregate.gh_release_unclaimed({'units': [unit]})
        self.assertEqual({'cheniska/Space-Rangers-Mods@solar': ['Solar_Release_0.6_2026-12-20.zip']},
                         unclaimed)
        self.assertEqual({}, errors)

    def test_overlay_latest_prefers_updated_at_over_name_and_guards_base_layer(self):
        unit = dict(self.unit, assets=['Solar_Release_0.5_*.zip', 'Solar_Fixes_0.5.*.zip'],
                    overlay='latest')
        self.release['assets'].clear()
        self.add_archive('Solar_Release_0.5_2026-12-02.zip',
                         {'Rangers.exe': b'base', 'Mods/Solar/keep.txt': b'keep'},
                         updated_at='2026-12-02T10:00:00Z')
        self.add_archive('Solar_Fixes_0.5.1_zzz.zip',
                         {'Rangers.exe': b'old-fix'},
                         updated_at='2026-12-01T10:00:00Z')
        self.add_archive('Solar_Fixes_0.5.1_aaa.zip',
                         {'Rangers.exe': b'new-fix'},
                         updated_at='2026-12-08T10:00:00Z')

        picked = [a['name'] for a in aggregate.gh_release_assets(unit)]
        self.assertEqual(['Solar_Release_0.5_2026-12-02.zip', 'Solar_Fixes_0.5.1_aaa.zip'], picked)

        # Две базы под маску первого слоя в overlay='latest' — по-прежнему громкий отказ, не скрывается.
        self.add_archive('Solar_Release_0.5_zzz.zip', {'Rangers.exe': b'base2'},
                         updated_at='2026-12-01T10:00:00Z')
        with self.assertRaisesRegex(RuntimeError, r'Solar_Release_0\.5_\*\.zip.*ровно один'):
            aggregate.gh_release_assets(unit)
        unclaimed, errors = aggregate.gh_release_unclaimed({'units': [unit]})
        self.assertEqual({}, unclaimed)
        self.assertIn('cheniska/Space-Rangers-Mods@solar', errors)

    def test_overlay_unknown_mode_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'неизвестный режим overlay'):
            aggregate.gh_release_assets(dict(self.unit, overlay='invalid'))
