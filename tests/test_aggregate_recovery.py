"""Faults at pipeline boundaries. All writes land in a synthetic repository in TEMP."""
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pipeline import aggregate as A
from pipeline import notify


def sha(data):
    return hashlib.sha256(data).hexdigest()


def put(path, data=b'file'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob('*') if p.is_file()}


class TemporaryRepo(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.callback(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(redirect_stderr(io.StringIO()))
        stack.enter_context(mock.patch.dict(os.environ, {
            'HF_TOKEN': '', 'SR_CLOUD_SUMMARY': '', 'TG_BOT_TOKEN': 'test', 'TG_CHAT_ID': '1',
            'TG_EXTRA_CHAT_IDS': '', 'NOTIFY_TEST': '', 'STEP_OUTCOMES': '', 'JOB_STATUS': '',
        }))
        stack.enter_context(mock.patch.multiple(
            A, REPO=self.root, CONFIG=self.root / 'mods.config.json', CACHE=self.root / 'cache',
            MODS=self.root / 'mods', LOCK=self.root / 'state/lock.json', DIST=self.root / 'dist',
            ASSET_INDEX=self.root / 'state/asset_index.json', EXTRACT=self.root / '_extract',
            RSON_TMP=self.root / '_rson_tmp', CONTENT_REPORT=self.root / 'state/content_check.json',
            FAILURES=self.root / 'state/failures.log', INNOUNP_DIR=self.root / 'tools/innounp'))
        for fn in ('git', 'download_url', '_hf_put', 'publish_release', 'gh_release_unclaimed'):
            stack.enter_context(mock.patch.object(A, fn, side_effect=AssertionError(fn)))
        for fn in ('_hf_token', '_find_innounp', '_find_rclone'):
            stack.enter_context(mock.patch.object(A, fn, return_value='stub'))
        self.run_external = stack.enter_context(mock.patch.object(
            A.subprocess, 'run', side_effect=AssertionError('unexpected process')))
        self.upload = stack.enter_context(mock.patch.object(A, '_hf_put_folder', return_value=True))
        self.reader = stack.enter_context(mock.patch.object(A, 'dat_reader', return_value=object()))
        self.send = stack.enter_context(mock.patch.object(notify, 'send_message', return_value=None))
        self.unit = {'name': 'sample', 'camp': 'shared', 'kind': 'folder'}
        self.cfg = {'units': [self.unit], 'asset_store': {'type': 'hf', 'hf_repo': 'test/repo'},
                    'decompiler_run_py': 'run.py',
                    'asset_policy': {'code_ext': ['.txt', '.scr'], 'code_max_bytes': 100000}}
        self.unit_dir = A.MODS / 'shared/sample'
        self.folder = A.CACHE / 'sample.folder'
        put(self.root / 'run.py', b'')

    def cli(self, *args):
        A.save_json(A.CONFIG, self.cfg)
        with mock.patch.object(sys, 'argv', ['aggregate.py', *args]):
            return A.main()

    def check_clean(self):
        for root in (A.EXTRACT, A.RSON_TMP):
            if root.exists():
                self.assertEqual(list(root.iterdir()), [])
        if A.CACHE.exists():
            self.assertFalse(list(A.CACHE.glob('.rclone-*')))

    def failures(self):
        return notify.read_failures(A.FAILURES)


class NightlyFailures(TemporaryRepo):
    def test_failed_detection_reaches_summary_and_exit_code(self):
        self.unit.update(gdrive='remote')
        with mock.patch.object(A, 'remote_signature', return_value='new'), \
                mock.patch.object(A, 'download', side_effect=RuntimeError('offline')):
            self.assertEqual(self.cli('--only', 'sample', '--cloud'), 1)
        summary = A.load_json(self.root / 'state/cloud_summary.json', {})
        self.assertEqual(summary['failed_units'], ['sample'])
        self.assertIn('sample', notify.summary_text(summary, [], [], 'success'))
        self.assertIn('offline', notify.summary_text(summary, self.failures(), [], 'failure'))

    def test_converter_does_not_inherit_publication_environment(self):
        put(self.folder / 'sample.scr')
        self.run_external.side_effect = None
        self.run_external.return_value = subprocess.CompletedProcess([], 0, stdout='', stderr='')
        with mock.patch.dict(os.environ, GH_API_TOKEN='test', PUSH_TOKEN='test', RCLONE_CONFIG='test'):
            A.decompile(self.folder, self.root / 'out', 'run.py', False)
        env = self.run_external.call_args.kwargs['env']
        for name in ('GH_API_TOKEN', 'HF_TOKEN', 'RCLONE_CONFIG', 'PUSH_TOKEN'):
            self.assertNotIn(name, env)

    def test_missing_publication_settings(self):
        for command in ('--publish-index', '--assets', '--code-track', '--fill-missing'):
            with self.subTest(command=command), mock.patch.object(A, '_hf_token', return_value=''):
                self.assertEqual(self.cli(command), 1)
                self.assertIn('HF_TOKEN', self.failures()[-1]['error'])
        self.cfg['asset_store'].pop('hf_repo')
        self.assertEqual(self.cli('--publish-index'), 1)

    def test_failed_unit_does_not_prevent_next_unit_from_reaching_catalog_inputs(self):
        self.cfg['units'].insert(0, dict(self.unit, name='broken', gdrive='remote'))
        self.unit.update(gdrive='remote')
        put(self.folder / 'Mods/A/ModuleInfo.txt', b'Name=A')
        with mock.patch.object(A, 'gh_release_unclaimed', return_value=({}, {})), \
                mock.patch.object(A, 'remote_signature', return_value='new'), \
                mock.patch.object(A, 'download', side_effect=[RuntimeError('offline'), (self.folder, 'sha')]), \
                mock.patch.object(A, 'decompile', side_effect=lambda src, dest, *_: dest.mkdir(parents=True)):
            self.assertEqual(self.cli('--cloud'), 1)
        summary = A.load_json(self.root / 'state/cloud_summary.json', {})
        self.assertEqual(summary['failed_units'], ['broken'])
        self.assertIn('sample', summary['changed'])
        self.assertTrue((self.unit_dir / 'code.manifest.json').is_file())

    def test_fill_ignores_disabled_and_archived_units(self):
        self.unit['enabled'] = False
        for folder in (self.unit_dir, self.unit_dir.parent / 'archived'):
            for kind in ('assets', 'code'):
                A.save_json(folder / (kind + '.manifest.json'),
                            {'files': {'gone.dat': {'sha256': 'unknown'}}})
        self.assertEqual(self.cli('--fill-missing'), 0)
        self.upload.assert_not_called()
        self.unit['enabled'] = True
        self.assertEqual(self.cli('--fill-missing'), 1)
        self.assertEqual({f['name'] for f in self.failures()}, {'sample'})

    def test_blobs_missing_and_dry_run(self):
        for kind in ('assets', 'code'):
            A.save_json(self.unit_dir / (kind + '.manifest.json'),
                        {'files': {'missing.dat': {'size': 1, 'sha256': 'unknown'}}})
        self.assertEqual(self.cli('--fill-missing'), 1)
        self.assertEqual({f['stage'] for f in self.failures()}, {'код', 'ассеты'})
        self.assertEqual(self.cli('--fill-missing', '--no-upload'), 0)
        self.assertEqual(self.cli('--assets', '--fetch'), 1)

    def test_asset_manifest_missing_for_published_unit(self):
        put(self.unit_dir / 'meta.json')
        self.assertEqual(self.cli('--assets', '--fetch'), 1)
        self.assertIn('assets.manifest.json', self.failures()[0]['error'])

    def test_telegram_without_recipient_cannot_claim_success(self):
        with mock.patch.dict(os.environ, TG_CHAT_ID='', JOB_STATUS='failure'), \
                mock.patch.object(sys, 'argv', ['notify.py', 'summary']):
            self.assertEqual(notify.main(), 1)
            self.send.assert_not_called()


class Downloads(TemporaryRepo):
    def test_partial_copy_keeps_previous_cache_manifest_and_signature_then_retries(self):
        self.unit.update(gdrive='https://drive.google.com/drive/folders/test')
        previous = {'sample': {'sha256': 'old', 'remote_sig': 'old'}}
        A.save_json(A.LOCK, previous)
        old_file = put(self.folder / 'old.txt', b'cached')
        put(self.unit_dir / 'code/Mods/A/ModuleInfo.txt', b'Name=Old')
        A.save_json(self.unit_dir / 'code.manifest.json', {'files': {}})
        before = snapshot(self.unit_dir)
        calls = []

        def copy(args, **kwargs):
            calls.append(args[1])
            if args[1] == 'lsjson':
                listing = [{'Path': name, 'Size': 1} for name in ('a.txt', 'b.txt')]
                return subprocess.CompletedProcess(args, 0, json.dumps(listing), '')
            self.assertEqual(args[1], 'copy')
            self.assertNotIn('--ignore-errors', args)
            put(Path(args[3]) / 'a.txt', b'a')
            if calls.count('copy') == 1:
                return subprocess.CompletedProcess(args, 3, '', 'partial')
            put(Path(args[3]) / 'b.txt', b'b')
            return subprocess.CompletedProcess(args, 0, '', '')

        self.run_external.side_effect = copy
        self.cli('--only', 'sample')
        self.assertEqual(A.load_json(A.LOCK, None), previous)
        self.assertEqual(before, snapshot(self.unit_dir))
        self.assertEqual(old_file.read_bytes(), b'cached')
        self.assertIn('partial', self.failures()[0]['error'])
        self.check_clean()
        self.cli('--only', 'sample')
        self.assertEqual(calls, ['lsjson', 'copy'] * 2)
        self.assertNotEqual(A.load_json(A.LOCK, None)['sample']['remote_sig'], 'old')
        self.assertEqual(snapshot(self.folder), {Path('a.txt'): b'a', Path('b.txt'): b'b'})
        self.check_clean()

    def test_successful_copy_still_has_to_match_filtered_listing(self):
        self.unit.update(gdrive='https://drive.google.com/drive/folders/test', exclude=['Alt*'])
        listing = [{'Path': 'Alt.zip', 'Size': 12}, {'Path': 'a.txt', 'Size': 1},
                   {'Path': 'sub/b.txt', 'Size': 2}]
        old = put(self.folder / 'old.txt')

        def copy(args, **kwargs):
            if args[1] == 'lsjson':
                return subprocess.CompletedProcess(args, 0, json.dumps(listing), '')
            put(Path(args[3]) / 'a.txt', b'a')
            if content is not None:
                put(Path(args[3]) / 'sub/b.txt', content)
            return subprocess.CompletedProcess(args, 0, '', '')

        self.run_external.side_effect = copy
        for content in (None, b'b', b'bb'):
            with self.subTest(content=content):
                self.cli('--only', 'sample')
                if content == b'bb':
                    self.assertFalse(old.exists())
                    self.assertIn('sample', A.load_json(A.LOCK, {}))
                else:
                    self.assertTrue(old.is_file())
                    self.assertEqual(A.load_json(A.LOCK, {}), {})
                    self.assertIn('sub/b.txt', self.failures()[0]['error'])
                self.check_clean()

    def test_failed_file_downloads_keep_cache_and_remove_partial_bytes(self):
        previous = put(A.CACHE / 'sample.zip', b'old')

        def partial(url, path):
            put(path, b'partial')
            raise OSError('download interrupted')

        with mock.patch.object(A, 'download_url', side_effect=partial), self.assertRaises(OSError):
            A.download(dict(self.unit, kind='file', url='test'), False)
        self.assertEqual(list(A.CACHE.iterdir()), [previous])

        def gdown(gid, path):
            put(path, b'partial')
            return subprocess.CompletedProcess([], 3, '', 'partial')

        with mock.patch.object(A, '_gdown_file', side_effect=gdown), self.assertRaises(RuntimeError):
            A.download(dict(self.unit, kind='file', gdrive='https://drive.google.com/d/t'), False)
        self.assertEqual(snapshot(A.CACHE), {Path('sample.zip'): b'old'})

    def test_empty_folder_and_copy_timeout_remove_scratch(self):
        self.unit.update(gdrive='https://drive.google.com/drive/folders/test')

        def empty(args, **kwargs):
            (Path(args[3]) / 'empty').mkdir()
            return subprocess.CompletedProcess(args, 0, '', '')

        self.run_external.side_effect = empty
        with self.assertRaisesRegex(RuntimeError, 'rclone copy'):
            A.download_rclone(self.unit, 'drive', False)
        self.assertFalse(self.folder.exists())
        for kind in ('folder', 'file'):
            self.unit.update(kind=kind)
            self.run_external.side_effect = subprocess.TimeoutExpired('rclone', 1)
            with self.assertRaises(subprocess.TimeoutExpired):
                A.download_rclone(self.unit, 'drive', False)
            self.check_clean()

    def test_oneoff_folder_and_shared_file_use_only_cache(self):
        put(self.folder / 'Mods/A/ModuleInfo.txt', b'Name=A')
        archive = put(A.CACHE / 'sample.zip')
        for unit, path, digest in [
                (self.unit, self.folder, A.dir_hash(self.folder)),
                (dict(self.unit, gdrive='', access='shared'), self.folder, A.dir_hash(self.folder)),
                (dict(self.unit, kind='file', access='shared'), archive, A.sha256_file(archive))]:
            with self.subTest(unit=unit):
                self.assertEqual(A.download(unit, True), (path, digest))
                self.assertEqual(A.download(unit, False), (path, digest))
                self.assertEqual(A.download_rclone(unit, 'drive', True), (path, digest))
        with self.assertRaises(FileNotFoundError):
            A.download(dict(self.unit, name='missing'), True)
        self.cli('--only', 'sample', '--lean')
        self.assertTrue(self.folder.exists())
        self.run_external.assert_not_called()


class Processing(TemporaryRepo):
    def test_nested_error_keeps_bad_archive_and_prevents_publication(self):
        self.folder.mkdir(parents=True)
        with zipfile.ZipFile(self.folder / 'ok.zip', 'w') as archive:
            archive.writestr('Mods/A/ModuleInfo.txt', b'Name=New')
        put(self.folder / 'bad.zip', b'incomplete')
        with self.assertRaisesRegex(RuntimeError, 'bad.zip'):
            A.extract(self.folder, self.root / 'out')
        self.assertEqual((self.root / 'out/bad.zip').read_bytes(), b'incomplete')
        put(self.unit_dir / 'code/Mods/A/ModuleInfo.txt', b'Name=Old')
        before = snapshot(self.unit_dir)
        self.cli('--only', 'sample')
        self.assertEqual(before, snapshot(self.unit_dir))
        self.assertEqual(A.load_json(A.LOCK, {}), {})
        self.assertIn('bad.zip', self.failures()[0]['error'])
        self.check_clean()

    def test_required_archive_mask_without_match_stops_unit(self):
        put(self.folder / 'other.zip')
        with self.assertRaisesRegex(RuntimeError, 'include'):
            A.extract(self.folder, self.root / 'out', include=['wanted*'])

    def test_probe_timeout_or_os_error_stops_whole_folder(self):
        put(self.folder / 'setup.exe', b'MZ')
        for error in (subprocess.TimeoutExpired('innounp', 4), OSError('start failed')):
            with self.subTest(error=error):
                self.run_external.side_effect = error
                with self.assertRaisesRegex(RuntimeError, 'innounp -v setup.exe'):
                    A.extract(self.folder, self.root / 'out')

    def test_nonzero_decompiler_exit_preserves_previous_unit_even_with_partial_output(self):
        put(self.folder / 'Mods/A/a.scr')
        put(self.unit_dir / 'rson/a/a.rson', b'old')
        put(self.unit_dir / 'rson/a/Lang.txt', b'translation')
        put(self.unit_dir / 'code/Mods/A/a.scr', b'published')
        A.save_json(A.LOCK, {'sample': {'sha256': 'old'}})
        before = snapshot(self.unit_dir)
        for partial in (False, True):
            def fail(args, **kwargs):
                if partial:
                    put(Path(args[args.index('--out-dir') + 1]) / 'a/a.rson', b'broken')
                return subprocess.CompletedProcess(args, 1, '', 'converter failed')

            self.run_external.side_effect = fail
            with self.subTest(partial=partial):
                self.cli('--only', 'sample')
                self.assertEqual(snapshot(self.unit_dir), before)
                self.assertEqual(A.load_json(A.LOCK, {})['sample']['sha256'], 'old')
                self.assertIn('converter failed', self.failures()[0]['error'])
                self.check_clean()
        self.assertEqual(self.run_external.call_count, 2)

    def test_unavailable_reader_preserves_findings_and_date_until_checked(self):
        put(self.folder / 'Mods/A/ModuleInfo.txt', b'Name=A')
        old = {'sample': {'sha256': 'old', 'findings': [{'rule': 'x'}], 'checked_at': 'old'}}
        A.save_json(A.CONTENT_REPORT, old)
        before = A.CONTENT_REPORT.read_bytes()
        self.reader.return_value = None
        self.cli('--only', 'sample')
        self.assertEqual(A.CONTENT_REPORT.read_bytes(), before)
        self.assertIn('sample', A.load_json(A.LOCK, {}))
        self.reader.return_value = object()
        self.cli('--only', 'sample', '--force')
        current = A.load_json(A.CONTENT_REPORT, {})['sample']
        self.assertEqual(current['findings'], [])
        self.assertNotEqual(current['checked_at'], 'old')
        self.assertEqual(current['sha256'], A.load_json(A.LOCK, {})['sample']['sha256'])

    def test_non_app_inno_prefix_must_not_route_to_mod(self):
        for prefix in ('{userdocs}', 'Pack_unpacked/{tmp}', '{USERAPPDATA}', '{app}/{other}'):
            self.assertIsNone(A._after_mods(prefix + r'\Mods\Foo\a.txt'))
        for prefix in ('{app}', 'Pack_unpacked/{APP}', 'Wrapper'):
            self.assertEqual(A._after_mods(prefix + '/Mods/Foo/a.txt'), 'Foo/a.txt')


class ChunkRecovery(TemporaryRepo):
    def assets(self, entries):
        files = {path: {'sha256': sha(data), 'size': len(data)} for path, data in entries.items()}
        A.save_json(self.unit_dir / 'assets.manifest.json', {'files': files})
        return A.build_asset_track(self.cfg, [self.unit], True, '', fetch=True)

    def test_asset_pass_uses_all_four_filters(self):
        self.cfg['excluded_mods'] = ['Old']
        self.unit.update(include=['Pack*'], exclude=['PackAlt*'], exclude_paths=['SDK/*'])
        self.folder.mkdir(parents=True)
        with zipfile.ZipFile(self.folder / 'Pack.zip', 'w') as archive:
            archive.writestr('Mods/Good/data.bin', b'good')
            archive.writestr('Mods/Old/data.bin', b'old')
            archive.writestr('SDK/junk.bin', b'junk')
        # Both malformed archives must be excluded before nested extraction.
        put(self.folder / 'Other.zip')
        put(self.folder / 'PackAlt.zip')
        with mock.patch.object(A, '_extract_unit', wraps=A._extract_unit) as extract:
            count = self.assets({'Pack_unpacked/Mods/Good/data.bin': b'good',
                                 'Pack_unpacked/Mods/Old/data.bin': b'old',
                                 'Pack_unpacked/SDK/junk.bin': b'junk'})
        self.assertEqual(extract.call_args.kwargs, {'include': ['Pack*'], 'exclude': ['PackAlt*']})
        self.assertEqual(count, 1)
        self.assertEqual(set(A.load_json(A.ASSET_INDEX, {})['blobs']), {sha(b'good')})
        failure, = self.failures()
        self.assertIn('Old/data.bin', failure['error'])
        self.assertIn('SDK/junk.bin', failure['error'])
        self.check_clean()

    def test_missing_and_changed_refetched_files_report_zero_bytes(self):
        self.unit.update(gdrive='remote')
        put(self.root / 'refetched/changed.dat', b'wrong')
        with mock.patch.object(A, 'download', return_value=(self.root / 'refetched', 'new')) as get:
            count = self.assets({'gone.dat': b'missing', 'changed.dat': b'published'})
        get.assert_called_once()
        self.assertEqual(count, 0)
        self.upload.assert_not_called()
        self.assertFalse(A.ASSET_INDEX.exists())
        failure, = self.failures()
        self.assertIn('gone.dat', failure['error'])
        self.assertIn('changed.dat', failure['error'])
        self.assertIn('новых блобов 0 / 0B', self.output.getvalue())
        self.check_clean()

    def test_asset_extraction_hash_and_zip_failures_clean_temporary_files(self):
        put(self.folder / 'a.dat', b'good')
        for fn in ('_extract_unit', 'sha256_file', '_open_output_zip'):
            with self.subTest(fn=fn), mock.patch.object(A, fn, side_effect=OSError(fn)):
                self.assertEqual(0, self.assets({'a.dat': b'good'}))
                self.assertIn(fn, A.FAILURES.read_text(encoding='utf-8'))
                self.check_clean()
        self.upload.assert_not_called()

    def test_fill_and_code_clean_up_on_pack_and_upload_failure(self):
        old = put(self.root / '_fill_chunks/tracked.zip', b'prior')
        code = self.unit_dir / 'code'
        put(code / 'Mods/A/ModuleInfo.txt', b'Name=A')
        A.save_json(self.unit_dir / 'code.manifest.json', {'files': A._build_code_manifest(code)})
        for fn in (A.fill_missing, A.code_track):
            for point in ('_open_output_zip', '_hf_put_folder'):
                with self.subTest(fn=fn.__name__, failure=point), \
                        mock.patch.object(A, point, side_effect=OSError('disk full')), \
                        self.assertRaisesRegex(OSError, 'disk full'):
                    fn(self.cfg)
                self.assertEqual(old.read_bytes(), b'prior')
                self.assertFalse(A.ASSET_INDEX.exists())
                self.check_clean()
        A.fill_missing(self.cfg)
        self.assertEqual(set(A.load_json(A.ASSET_INDEX, {})['blobs']), {sha(b'Name=A')})
        self.check_clean()


class Descriptors(TemporaryRepo):
    def setUp(self):
        super().setUp()
        self.unit.update(load_order=7)
        self.cfg['units'].append({'name': 'patch', 'camp': 'shared', 'role': 'fixes',
                                  'fix_parent': 'sample'})
        put(self.root / 'descriptors/old.json', b'old')
        A.save_json(self.root / 'descriptors/catalog.json', {'mods': {'old': {}}})
        A.save_json(self.root / 'state/packs.json', {'old': True})
        put(self.unit_dir / 'code/Mods/A/ModuleInfo.txt', b'Name=Alpha')
        put(self.unit_dir / 'code/Mods/A/file.txt', b'base')
        put(A.MODS / 'shared/patch/code/Mods/A/ModuleInfo.txt', b'Name=Alpha')
        put(A.MODS / 'shared/patch/code/Mods/A/file.txt', b'patch')
        A.save_json(self.unit_dir / 'code.manifest.json', {'files': {}})

    def test_failure_during_generation_leaves_all_published_bytes_intact(self):
        before = snapshot(self.root)
        save = A.save_json
        for filename in ('A.json', 'catalog.json', 'packs.json'):
            def fail(path, data):
                save(path, data)
                if Path(path).name == filename:
                    raise OSError('disk full')

            with self.subTest(file=filename), mock.patch.object(A, 'save_json', side_effect=fail):
                with self.assertRaisesRegex(OSError, 'disk full'):
                    A.build_descriptors(self.cfg)
                self.assertEqual(before, snapshot(self.root))
                self.check_clean()

    def test_failed_directory_swap_rolls_back_manifests_packs_and_catalog(self):
        before = snapshot(self.root)
        replace = Path.replace
        target = self.root / 'descriptors'

        def fail(src, dest):
            if dest == target and not src.parent.name.endswith('.previous'):
                raise PermissionError('locked')
            return replace(src, dest)

        with mock.patch.object(Path, 'replace', autospec=True, side_effect=fail), \
                self.assertRaisesRegex(PermissionError, 'locked'):
            A.build_descriptors(self.cfg)
        self.assertEqual(before, snapshot(self.root))
        self.check_clean()

    def test_success_uses_staged_fix_and_keeps_public_paths(self):
        A.build_descriptors(self.cfg)
        catalog = A.load_json(self.root / 'descriptors/catalog.json', {})['mods']
        variant, = catalog['A']['variants']
        self.assertEqual(variant['path'], 'descriptors/shared/sample/A.json')
        desc = A.load_json(self.root / variant['path'], {})
        self.assertEqual(desc['files']['code']['Mods/A/file.txt']['sha256'], sha(b'patch'))
        self.assertEqual(desc['version'], variant['version'])
        self.assertFalse((self.root / 'descriptors/shared/patch/A.json').exists())
        self.assertFalse((self.root / 'descriptors/old.json').exists())
        packs = A.load_json(self.root / 'state/packs.json', {})['packs']
        self.assertEqual(packs['shared/sample']['load_order'], 7)
        self.assertEqual(packs['shared/sample']['code_bytes'], len(b'Name=Alphabase'))
        self.assertEqual(packs['shared/patch']['code_bytes'], len(b'Name=Alphapatch'))
        self.check_clean()


class CloudReports(TemporaryRepo):
    def test_quiet_run_keeps_tracked_timestamps_but_writes_current_summary(self):
        runtime = self.root / 'run-1.json'
        os.environ['SR_CLOUD_SUMMARY'] = str(runtime)
        with mock.patch.object(A, 'now_iso', return_value='first'):
            self.cli('--only', 'sample', '--cloud')
        before = snapshot(self.root / 'state')
        with mock.patch.object(A, 'now_iso', return_value='second'):
            self.cli('--only', 'sample', '--cloud')
        self.assertEqual(snapshot(self.root / 'state'), before)
        self.assertEqual(A.load_json(runtime, {})['checked_at'], 'second')

    def test_no_commit_for_clean_index_and_nonempty_title_for_state_changes(self):
        (self.root / '.git').mkdir()
        put(A.LOCK)
        for changed in (0, 1):
            def git(*args):
                return subprocess.CompletedProcess(args, changed if args[0] == 'diff' else 0,
                                                   stdout='test', stderr='')

            with mock.patch.object(A, 'git', side_effect=git) as calls:
                A.git_commit([])
            commits = [c.args for c in calls.call_args_list if c.args[0] == 'commit']
            self.assertEqual(len(commits), changed)
            if changed:
                self.assertNotEqual(commits[0][-1].strip(), 'Обновление:')
            self.assertIn(mock.call('add', '-A', '--', 'state'), calls.call_args_list)

    def test_unknown_only_does_not_repeat_old_manual_or_summary(self):
        A.save_json(self.root / 'state/cloud_summary.json',
                    {'manual': ['old-manual'], 'changed': ['old-changed']})
        os.environ.update(SR_CLOUD_SUMMARY=str(self.root / 'run-2.json'), JOB_STATUS='failure')
        with self.assertRaises(SystemExit) as exc:
            self.cli('--only=unknown', '--cloud')
        self.assertNotEqual(exc.exception.code, 0)
        for kind in ('manual', 'summary'):
            with mock.patch.object(sys, 'argv', ['notify.py', kind]):
                self.assertEqual(notify.main(), 0)
        self.send.assert_called_once()
        message = self.send.call_args.args[-1]
        self.assertIn('unknown', message)
        self.assertNotIn('old-', message)

    def test_fresh_manual_notification_uses_runtime_file(self):
        self.unit.update(manual=True, gdrive='remote')
        os.environ['SR_CLOUD_SUMMARY'] = str(self.root / 'run-3.json')
        with mock.patch.object(A, 'remote_signature', return_value='new'):
            self.cli('--only', 'sample', '--cloud')
        A.save_json(self.root / 'state/cloud_summary.json', {'manual': ['old']})
        with mock.patch.object(sys, 'argv', ['notify.py', 'manual']):
            self.assertEqual(notify.main(), 0)
        self.send.assert_called_once()
        self.assertIn('sample', self.send.call_args.args[-1])
        self.assertNotIn('old', self.send.call_args.args[-1])
