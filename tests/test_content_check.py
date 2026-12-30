# -*- coding: utf-8 -*-
"""Проверка содержимого юнита (датники CFG) и уведомление о сбоях (SR-6).

Датники собираются настоящим srblockpar из декомпилятора (../rson_decompiler/vendor) —
тем же, которым их читает проверка; нет декомпилятора рядом — тесты проверки пропускаются.

Запускать: python -m unittest discover -s tests -t .
"""
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'pipeline'))
import aggregate  # noqa: E402
import notify  # noqa: E402

with redirect_stdout(StringIO()):
    DATFILE = aggregate.dat_reader(aggregate.REPO.parent / 'rson_decompiler' / 'run.py')


class _TmpDir(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)

    def put(self, rel, data):
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


@unittest.skipIf(DATFILE is None, 'нет ../rson_decompiler/vendor/srblockpar')
class CheckContentTests(_TmpDir):
    def pack(self, kind):
        from srblockpar import api
        tree = api.blockpar.parse_text('Version=1')
        return DATFILE.pack(api.blockpar.write_tree(tree, api.FLAVORS[kind]), kind=kind)

    def test_bad_tree_in_valid_container(self):
        self.put('Mods/A/B/CFG/Main.dat', DATFILE.pack(b'bad', kind=DATFILE.KIND_BLOCK))
        found = aggregate.check_content(self.tmp, DATFILE)
        self.assertEqual([f['rule'] for f in found], ['dat-unreadable'])

    def test_rules(self):
        self.put('Mods/Exp/ExpPilotBridge/CFG/CacheData.dat', self.pack(DATFILE.KIND_BLOCK))
        self.put('Mods/Exp/Good/CFG/CacheData.dat', self.pack(DATFILE.KIND_DATA))
        self.put('Mods/Exp/Good/CFG/Main.dat', self.pack(DATFILE.KIND_BLOCK))
        self.put('Mods/Zea/ZeaQuestEnch/CFG/CacheData.dat', b'not a dat at all, just text')
        self.put('Mods/Zea/Other/CFG/Lang.dat', b'other .dat files are not checked')
        # движок не грузит CacheData.dat из подпапок CFG (ZeaLostPromoQuest/CFG/Rus/)
        self.put('Mods/Zea/ZeaLostPromoQuest/CFG/Rus/CacheData.dat', b'not loaded by the engine')
        found = aggregate.check_content(self.tmp, DATFILE)
        self.assertEqual([(f['file'], f['rule']) for f in found], [
            ('Mods/Exp/ExpPilotBridge/CFG/CacheData.dat', 'cache-wrong-kind'),
            ('Mods/Zea/ZeaQuestEnch/CFG/CacheData.dat', 'dat-unreadable'),
        ])

    def test_name_case_does_not_matter(self):
        self.put('Mods/A/B/CFG/cachedata.DAT', self.pack(DATFILE.KIND_BLOCK))
        self.assertEqual([f['rule'] for f in aggregate.check_content(self.tmp, DATFILE)],
                         ['cache-wrong-kind'])

    def test_packages_in_archive_and_published_manifest(self):
        install = 'X_unpacked/{app}/ShadePastMusic/INSTALL.TXT'
        pkg = 'X_unpacked/ShadePastMusic/DATA/Music/X.pkg'
        self.put(install, b'Packages {\n Package=Mods\\Tweaks\\ShadePastMusic\\DATA\\Music\\X.pkg\n}\n')
        check = aggregate.check_content
        found = check(self.tmp, DATFILE, [pkg])
        self.assertEqual([f['rule'] for f in found], ['missing-package'])
        self.assertIn('Mods/ShadePastMusic/DATA/Music/X.pkg', found[0]['message'])
        self.put(pkg, b'pkg')
        self.assertEqual(check(self.tmp, DATFILE), found)
        self.put(install, b'Packages {\n AnyKey=mods/shadepastmusic/data/music/x.pkg\n}\n')
        self.assertEqual(check(self.tmp, DATFILE), [])

    def test_template_looks_up_keys_across_unit(self):
        from srblockpar import api
        def write(rel, text):
            api.write_dat(str(self.tmp / rel), api.blockpar.parse_text(text))
        write('Mods/A/B/CFG/Main.dat', 'Data {\nScript {\nQuest=1,Script/Quest\n}\n}\n')
        write('Mods/A/B/CFG/CacheData.dat', 'Script {\nWrong=Quest.scr\n}\n')
        found = aggregate.check_content(self.tmp, DATFILE)
        self.assertEqual([f['rule'] for f in found], ['missing-key'])
        self.assertIn('Script/Quest', found[0]['message'])
        self.assertIn('missing-key', notify.summary_text({'content': {'unit': found}}, [], [], 'success'))
        write('Mods/A/C/CFG/CacheData.dat', 'Script {\nQuest=Quest.scr\n}\n')
        self.assertEqual(aggregate.check_content(self.tmp, DATFILE), [])

    def test_fix_uses_parent_packages_in_both_check_modes(self):
        units = [dict(name='base', camp='redux'),
                 dict(name='overlay', camp='redux', role='fixes', fix_parent='base')]
        self.put('overlay/Mods/A/INSTALL.TXT',
                 b'Packages {\n Package=Mods/A/X.pkg\n Package=Mods/A/Y.pkg\n}\n')
        self.put('redux/base/code/{app}/Mods/A/Y.pkg', b'y')
        self.put('redux/base/assets.manifest.json', b'{"files":{"B_unpacked/Mods/A/X.pkg":{}}}')
        sources = aggregate._ContentSources(units, DATFILE, self.tmp / 'no-game')
        with patch.object(aggregate, 'MODS', self.tmp):
            for kwargs in ({}, {'asset_paths': {}}):
                self.assertEqual(sources.check(units[1], self.tmp / 'overlay', **kwargs), [])
            (self.tmp / 'redux/base/assets.manifest.json').unlink()
            self.assertEqual([f['rule'] for f in sources.check(units[1], self.tmp / 'overlay')],
                             ['missing-package'])

    def test_packages_ignore_blank_and_nested_values_but_accept_dotted_annotations(self):
        self.put('Mods/A/INSTALL.TXT', b'')
        with patch('srblockpar.api.read_text') as read:
            read.return_value.walk.return_value = [
                ('Packages.Package(a.b)', 'Mods/A/X.pkg'), ('Packages.Empty', '  '),
                ('Packages.Nested.Key', 'Mods/A/N.pkg')]
            findings = aggregate.check_content(self.tmp, DATFILE)
        self.assertEqual([f['rule'] for f in findings], ['missing-package'])
        self.assertIn('X.pkg', findings[0]['message'])

    def test_keys_use_game_parent_and_enabled_neighbors_without_masking_defects(self):
        from srblockpar import api
        units = []
        def write(rel, text):
            api.write_dat(str(self.tmp / rel), api.blockpar.parse_text(text))
        def cache(rel, key):
            write(rel + '/CFG/CacheData.dat', 'Script {\n' + key + '=X.scr\n}\n')
        cache('game', 'Local')
        for name in ('redux_base_installer', 'addon', 'parent', 'disabled', 'other', 'fix', 'child'):
            camp = 'universe' if name == 'other' else 'redux'
            units.append(dict(name=name, camp=camp, enabled=name != 'disabled'))
            cache(camp + '/' + name + '/code/Mods/A', name)
        units[-2].update(role='fixes', fix_parent='parent')
        units[-1].update(role='fixes', fix_parent='fix')
        names = ['MS_Blazer', 'Local'] + [u['name'] for u in units]
        write('new/Mods/A/CFG/Main.dat', 'Data {\nScript {\n' +
              ''.join(k + '=1,Script/' + k + '\n' for k in names) + '}\n}\n')
        with patch.object(aggregate, 'MODS', self.tmp):
            sources = aggregate._ContentSources(units, DATFILE, self.tmp / 'game/CFG/CacheData.dat')
            found = sources.check(units[-2], self.tmp / 'new')
        self.assertEqual([f['rule'] for f in found], ['missing-key'] * 4)
        for name in ('disabled', 'other', 'fix', 'child'):
            self.assertTrue(any('Script/' + name + '»' in f['message'] for f in found))

    def test_report_keeps_other_units(self):
        report = self.tmp / 'state' / 'content_check.json'
        with patch.object(aggregate, 'CONTENT_REPORT', report):
            aggregate.save_content_report({'a': {'sha256': '1', 'findings': []}})
            aggregate.save_content_report({'b': {'sha256': '2', 'findings': [{'rule': 'x'}]}})
        data = json.loads(report.read_text(encoding='utf-8'))
        self.assertEqual(sorted(data), ['a', 'b'])
        self.assertEqual(data['b']['findings'], [{'rule': 'x'}])
        self.assertIn('checked_at', data['a'])


class FailureLogTests(_TmpDir):
    def test_record_and_read_back(self):
        log = self.tmp / 'state' / 'failures.log'
        with patch.object(aggregate, 'FAILURES', log), redirect_stdout(StringIO()) as out:
            aggregate.record_failure('universe_community', 'обработка', RuntimeError('неизвестный формат'))
            aggregate.record_failure('universe_community', 'обработка', RuntimeError('повтор'))
            aggregate.record_failure('solar', 'ассеты: заливка на HF', 'после ретраев')
        self.assertIn('universe_community: FAIL обработка: неизвестный формат', out.getvalue())
        got = notify.read_failures(log)
        self.assertEqual([(f['name'], f['stage']) for f in got],
                         [('universe_community', 'обработка'), ('solar', 'ассеты: заливка на HF')])

    def test_missing_log_is_empty(self):
        self.assertEqual(notify.read_failures(self.tmp / 'nope.log'), [])


class SummaryTextTests(unittest.TestCase):
    def test_nothing_to_say(self):
        self.assertIsNone(notify.summary_text({'changed': []}, [], [], 'success'))

    def test_changed_only_keeps_old_message(self):
        t = notify.summary_text({'changed': ['solar']}, [], [], 'success')
        self.assertTrue(t.startswith('✅ SR Mods: автообновление отработало — обновлено паков: 1'))
        self.assertIn('solar', t)

    def test_unit_failure_is_reported_even_without_changes(self):
        fails = [{'name': 'universe_community', 'stage': 'обработка', 'error': 'неизвестный формат'}]
        t = notify.summary_text({'changed': []}, fails, [], 'success')
        self.assertTrue(t.startswith('❌'))
        self.assertIn('universe_community (обработка): неизвестный формат', t)

    def test_content_findings(self):
        s = {'changed': ['redux_fixes'], 'content': {'redux_fixes': [
            {'file': 'Mods/Exp/ExpPilotBridge/CFG/CacheData.dat', 'rule': 'cache-wrong-kind',
             'message': 'упакован ключом Main.dat'}]}}
        t = notify.summary_text(s, [], [], 'success')
        self.assertTrue(t.startswith('⚠️'))
        self.assertIn('redux_fixes: Mods/Exp/ExpPilotBridge/CFG/CacheData.dat — cache-wrong-kind', t)
        self.assertIn('Обновлено паков: 1 — redux_fixes', t)

    def test_failed_job_and_steps(self):
        steps = notify.failed_steps('assets=failure;code=success;descriptors=')
        self.assertEqual(steps, ['ассеты на HF'])
        t = notify.summary_text({'changed': []}, [], steps, 'failure')
        self.assertIn('Прогон: failure', t)
        self.assertIn('Шаги с ошибкой: ассеты на HF', t)

    def test_long_report_delivers_every_error_and_content(self):
        fails = [{'name': f'u{i}', 'stage': 'upload', 'error': 'x' * 300} for i in range(40)]
        summary = {'content': {'last': [{'file': 'Main.dat', 'rule': 'missing-key', 'message': 'end'}]}}
        text = notify.summary_text(summary, fails, [], 'success', truncate=False)
        with patch.object(notify, 'send_message', return_value=None) as send:
            self.assertIsNone(notify.send_report('dummy', 'chat', text))
        messages = [call.args[-1] for call in send.call_args_list]
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(msg) <= notify.TG_LIMIT for msg in messages))
        self.assertEqual(''.join(messages), text)
        self.assertIn('missing-key', messages[-1])

    def test_long_text_fits_telegram(self):
        fails = [{'name': f'u{i}', 'stage': 'обработка', 'error': 'x' * 300} for i in range(40)]
        self.assertLessEqual(len(notify.summary_text({}, fails, [], 'success')), notify.TG_LIMIT)


if __name__ == '__main__':
    unittest.main()
