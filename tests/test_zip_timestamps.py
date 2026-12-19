import io
import os
import tempfile
import time
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from pipeline import aggregate


class ZipTimestampTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        paths = patch.multiple(aggregate, REPO=root, MODS=root / 'mods', DIST=root / 'dist',
                               CACHE=root / 'cache', ASSET_INDEX=root / 'index.json',
                               FAILURES=root / 'failures.log')
        paths.start()
        self.addCleanup(paths.stop)
        self.unit_dir = aggregate.MODS / 'redux' / 'fhd'
        self.times = {'hangar': 315525600, 'epoch': 0, 'normal': 1700000000}

    def make_files(self, folder):
        folder.mkdir(parents=True)
        for name, ts in self.times.items():
            path = folder / name
            path.write_bytes(name.encode())
            os.utime(path, (ts, ts))

    def check_archive(self, archive, manifest, compression, member_name):
        with zipfile.ZipFile(archive) as z:
            for name, ts in self.times.items():
                with self.subTest(name=name):
                    self.assertEqual(manifest[name]['mtime'], ts)
                    member = member_name(name)
                    info = z.getinfo(member)
                    self.assertEqual(info.compress_type, compression)
                    self.assertEqual(info.date_time, max(time.gmtime(ts)[:6], (1980, 1, 1, 0, 0, 0)))
                    self.assertEqual(z.read(member), name.encode())

    # Reproduce the UTC runner even where 315525600 is already 1980 locally.
    @patch('zipfile.time.localtime', time.gmtime)
    def test_asset_chunk(self):
        source = aggregate.CACHE / 'fhd.folder'
        self.make_files(source)
        policy = {'code_ext': [], 'code_max_bytes': 0}
        files, _, _ = aggregate.classify(source, self.unit_dir / 'code', policy)
        manifest = self.unit_dir / 'assets.manifest.json'
        aggregate.save_json(manifest, {'files': files})
        chunks = {}

        def capture(repo, folder, token):
            chunks.update((p.name, p.read_bytes()) for p in folder.glob('*.zip'))
            return True

        cfg = {'asset_store': {'type': 'hf', 'hf_repo': 'test'}}
        unit = {'name': 'fhd', 'camp': 'redux', 'kind': 'folder'}
        with patch.object(aggregate, '_hf_token', return_value='test'), \
                patch.object(aggregate, '_hf_put_folder', capture), redirect_stdout(io.StringIO()):
            count = aggregate.build_asset_track(cfg, [unit], do_upload=True, repo_slug='')
        self.assertEqual(count, len(self.times))
        files = aggregate.load_json(manifest, {})['files']
        blobs = aggregate.load_json(aggregate.ASSET_INDEX, {})['blobs']
        chunk, = {blobs[f['sha256']]['chunk'] for f in files.values()}
        self.check_archive(io.BytesIO(chunks[chunk]), files, zipfile.ZIP_STORED,
                           lambda name: files[name]['sha256'])

    @patch('zipfile.time.localtime', time.gmtime)
    def test_code_bundle(self):
        code = self.unit_dir / 'code'
        self.make_files(code)
        bundle = aggregate.build_code_bundle('redux', ['fhd'])
        self.check_archive(bundle, aggregate._build_code_manifest(code), zipfile.ZIP_DEFLATED,
                           lambda name: 'redux/fhd/code/' + name)
