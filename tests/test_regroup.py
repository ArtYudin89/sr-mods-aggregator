"""Regroup must never retire a chunk still referenced by a published index."""
import hashlib
import io
import os
import sys
import tempfile
import unittest
import zipfile
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest import mock

from pipeline import aggregate as A


class RegroupTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(mock.patch.multiple(
            A, REPO=self.root, MODS=self.root / 'mods', DIST=self.root / 'dist',
            ASSET_INDEX=self.root / 'state/asset_index.json', FAILURES=self.root / 'failures.log'))
        stack.enter_context(mock.patch.dict(os.environ, {'HF_TOKEN': 'test'}))
        stack.enter_context(redirect_stdout(io.StringIO()))
        self.api = mock.Mock()
        hub = mock.Mock()
        hub.HfApi.return_value = self.api
        stack.enter_context(mock.patch.dict(sys.modules, huggingface_hub=hub))
        self.upload = stack.enter_context(mock.patch.object(A, '_hf_put_folder', return_value=True))
        self.download = stack.enter_context(mock.patch.object(A, 'download_url', side_effect=self.fetch))
        self.cfg = {'asset_store': {'type': 'hf', 'hf_repo': 'test/repo'}}
        self.chunks = {}
        self.index = {'blobs': {}, 'chunks': {}}
        for i in range(10):
            name, data = f'old-{i}.zip', bytes([i])
            sha = hashlib.sha256(data).hexdigest()
            self.chunks[name] = {sha: data}
            self.index['blobs'][sha] = {'chunk': name, 'size': 1}
            self.index['chunks'][name] = {'url': name}
        self.save_original()

    def save_original(self):
        A.save_json(A.ASSET_INDEX, self.index)
        self.before = A.ASSET_INDEX.read_bytes()

    def fetch(self, url, dest):
        with zipfile.ZipFile(dest, 'w') as archive:
            for key, data in self.chunks[url].items():
                archive.writestr(key, data)

    def check_cleanup(self):
        self.api.delete_file.assert_not_called()
        self.assertFalse([p for p in self.root.rglob('*') if '_regroup' in p.name])

    def check_abort(self):
        with self.assertRaises(RuntimeError):
            A.regroup_assets(self.cfg)
        self.assertEqual(self.before, A.ASSET_INDEX.read_bytes())
        self.api.upload_folder.assert_not_called()
        self.upload.assert_not_called()
        self.check_cleanup()

    def test_partial_download_at_and_below_ninety_percent(self):
        for i in (0, 1):
            del self.chunks[f'old-{i}.zip']
            with self.subTest(remaining=9 - i):
                self.check_abort()

    def test_failed_chunk_even_when_another_copy_is_complete(self):
        self.chunks['old-1.zip'].update(self.chunks.pop('old-0.zip'))
        self.check_abort()

    def test_missing_url_even_when_another_copy_is_complete(self):
        self.chunks['old-1.zip'].update(self.chunks['old-0.zip'])
        del self.index['chunks']['old-0.zip']['url']
        self.save_original()
        self.check_abort()

    def test_missing_or_substituted_key_without_download_error(self):
        for replacement in ({}, {hashlib.sha256(b'new').hexdigest(): b'new'}):
            self.chunks['old-0.zip'] = replacement
            with self.subTest(replacement=replacement):
                self.check_abort()

    def test_correct_key_with_wrong_bytes_stops_before_upload(self):
        key, = self.chunks['old-0.zip']
        self.chunks['old-0.zip'][key] = b'changed'
        self.check_abort()

    def test_pack_error_cleans_store_and_output(self):
        with mock.patch.object(A, '_open_output_zip', side_effect=OSError('disk full')), \
                self.assertRaisesRegex(OSError, 'disk full'):
            A.regroup_assets(self.cfg)
        self.assertEqual(self.before, A.ASSET_INDEX.read_bytes())
        self.upload.assert_not_called()
        self.check_cleanup()

    def test_index_replace_failure_after_upload_preserves_original(self):
        with mock.patch.object(Path, 'replace', side_effect=PermissionError('locked')), \
                self.assertRaisesRegex(PermissionError, 'locked'):
            A.regroup_assets(self.cfg)
        self.upload.assert_called_once()
        self.assertEqual(self.before, A.ASSET_INDEX.read_bytes())
        self.check_cleanup()

    def test_upload_error_keeps_index(self):
        self.upload.return_value = False
        with self.assertRaises(RuntimeError):
            A.regroup_assets(self.cfg)
        self.upload.assert_called_once()
        self.assertEqual(self.before, A.ASSET_INDEX.read_bytes())
        self.check_cleanup()

    def test_index_write_interrupted(self):
        def fail(path, data):
            Path(path).write_bytes(b'partial')
            raise OSError('disk full')

        with mock.patch.object(A, 'save_json', side_effect=fail), self.assertRaises(OSError):
            A.regroup_assets(self.cfg)
        self.assertEqual(self.before, A.ASSET_INDEX.read_bytes())
        self.check_cleanup()

    def test_complete_rebuild_keeps_old_remote_links(self):
        uploaded = {}

        def capture(repo, folder, token):
            self.assertEqual(self.before, A.ASSET_INDEX.read_bytes())
            for path in folder.glob('*.zip'):
                with zipfile.ZipFile(path) as archive:
                    for key in archive.namelist():
                        self.assertEqual(hashlib.sha256(archive.read(key)).hexdigest(), key)
                        uploaded[key] = path.name
            return True

        self.upload.side_effect = capture
        A.regroup_assets(self.cfg)
        index = A.load_json(A.ASSET_INDEX, None)
        self.assertEqual(index['blobs'].keys(), self.index['blobs'].keys())
        self.assertEqual({key: v['chunk'] for key, v in index['blobs'].items()}, uploaded)
        self.assertEqual(set(index['chunks']), set(uploaded.values()))
        self.check_cleanup()
