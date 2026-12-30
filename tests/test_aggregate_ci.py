"""Run the workflow scripts in a temporary directory, with no network or Git writes."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which('bash')
if os.name == 'nt' and shutil.which('git'):
    git_bash = Path(shutil.which('git')).parents[1] / 'bin/bash.exe'
    if git_bash.exists():
        BASH = str(git_bash)


@unittest.skipUnless(yaml, 'workflow tests need PyYAML')
class WorkflowTests(unittest.TestCase):
    @staticmethod
    def workflow(name):
        text = (ROOT / '.github/workflows' / (name + '.yml')).read_text(encoding='utf-8')
        return yaml.load(text, Loader=yaml.BaseLoader)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'pipeline').mkdir()
        shutil.copyfile(ROOT / 'pipeline/push_master.sh', self.root / 'pipeline/push_master.sh')
        self.auto = self.workflow('auto-update')['jobs']['update']
        self.steps = {s.get('name'): s for s in self.auto['steps']}

    def run_step(self, script, **env):
        if not BASH:
            self.skipTest('Git Bash or bash required')
        # The child bash in push_master.sh inherits the same stub. The temp folder
        # has neither a real aggregate.py nor a Git repository.
        stubs = r'''
git() {
    echo "$*" >> calls
    case "$1" in
      diff) return 1 ;;
      push) if [[ -e first ]]; then return 0; fi; touch first; return 1 ;;
      rebase) if [[ $2 != --abort && $CONFLICT == yes ]]; then return 1; fi ;;
    esac
    return 0
}
export -f git
python() { printf '%s\n' "$@" > arguments; }
'''
        (self.root / 'step.sh').write_bytes((stubs + script).encode('utf-8'))
        return subprocess.run([BASH, '--noprofile', '--norc', '-eo', 'pipefail', 'step.sh'],
                              cwd=self.root, capture_output=True, encoding='utf-8', timeout=30,
                              env={**os.environ, 'BASH_ENV': '', 'CONFLICT': '', **env})

    def test_sync_includes_all_results_and_retries_with_git_bash(self):
        workflow = self.workflow('sync-descriptors')
        self.assertIn('mods.config.json', workflow['on']['push']['paths'])
        job = workflow['jobs']['sync']
        self.assertEqual('windows-latest', job['runs-on'])
        self.assertEqual('bash', job['defaults']['run']['shell'])
        script = job['steps'][-1]['run']
        self.assertIn('bash pipeline/push_master.sh', script)
        result = self.run_step(script)
        self.assertEqual(0, result.returncode, result.stderr)
        calls = (self.root / 'calls').read_text(encoding='utf-8').splitlines()
        add = next(line for line in calls if line.startswith('add '))
        self.assertTrue({'descriptors', 'state/asset_index.json', 'state/packs.json',
                         'mods'} <= set(add.split()))
        self.assertFalse(any('state/lock.json' in line.split() for line in calls if line.startswith('add ')))
        self.assertEqual(calls[-4:], ['push origin HEAD:master', 'fetch origin master',
                                      'rebase origin/master', 'push origin HEAD:master'])

    def test_sync_stages_lock_when_present(self):
        (self.root / 'state').mkdir()
        (self.root / 'state/lock.json').touch()
        job = self.workflow('sync-descriptors')['jobs']['sync']
        result = self.run_step(job['steps'][-1]['run'])
        self.assertEqual(0, result.returncode, result.stderr)
        calls = (self.root / 'calls').read_text(encoding='utf-8').splitlines()
        self.assertTrue(any('state/lock.json' in line.split() for line in calls if line.startswith('add ')))

    def test_sync_rebase_conflict_fails_step(self):
        job = self.workflow('sync-descriptors')['jobs']['sync']
        result = self.run_step(job['steps'][-1]['run'], CONFLICT='yes')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('rebase --abort', (self.root / 'calls').read_text(encoding='utf-8'))

    def test_dispatch_values_are_data_in_both_steps(self):
        for step in self.auto['steps']:
            self.assertNotIn('inputs.', step.get('run', ''))
        for step_name, flags in [('Detect & decompile changed units', ['--commit', '--lean', '--cloud']),
                                 ('Assets to HF', ['--assets', '--fetch', '--lean'])]:
            step = self.steps[step_name]
            self.assertIn('inputs.only', step['env']['ONLY'])
            for only in ('', "one ' two * --force"):
                with self.subTest(step=step_name, only=only):
                    result = self.run_step(step['run'], ONLY=only, FORCE='true' if only else '')
                    self.assertEqual(0, result.returncode, result.stderr)
                    args = (self.root / 'arguments').read_text(encoding='utf-8').splitlines()
                    expected = ['pipeline/aggregate.py', *flags]
                    if only:
                        expected.append('--only=' + only)
                        if '--commit' in flags:
                            self.assertIn('inputs.force', step['env']['FORCE'])
                            expected.append('--force')
                    self.assertEqual(args, expected)

    def test_checkout_and_push_credentials(self):
        sync = self.workflow('sync-descriptors')['jobs']['sync']
        self.assertNotIn('GH_API_TOKEN', self.auto['env'])
        checkouts = []
        for step in self.auto['steps'] + sync['steps']:
            if step.get('uses', '').startswith('actions/checkout@'):
                checkouts.append(step['with'])
                self.assertEqual(step['with']['persist-credentials'], 'false')
                self.assertNotIn('token', step['with'])
            env = step.get('env', {})
            push = 'bash pipeline/push_master.sh' in step.get('run', '')
            self.assertEqual(push, 'PUSH_TOKEN' in env)
            if push:
                self.assertIn('PUSH_TOKEN', env)
            else:
                self.assertNotIn('REPO_PAT', str(step))
        push_sh = (ROOT / 'pipeline' / 'push_master.sh').read_text(encoding='utf-8')
        self.assertIn('http.https://github.com/.extraheader', push_sh)
        self.assertIn('AUTHORIZATION: basic', push_sh)
        self.assertIn('GIT_TERMINAL_PROMPT=0', push_sh)
        self.assertEqual(len(checkouts), 3)
        converter, = [c for c in checkouts if c.get('repository') == 'ArtYudin89/rson-decompiler']
        self.assertEqual(converter['ref'], '228a2d33743bfb18464f48b1c6fdd6b1d61855c4')

    def test_detect_failure_does_not_skip_publication_but_fails_summary(self):
        detect = self.steps['Detect & decompile changed units']
        self.assertEqual(detect['id'], 'detect')
        self.assertEqual(detect['continue-on-error'], 'true')
        for name in ('Push detected changes', 'Assets to HF', 'Code to HF', 'Descriptors + index'):
            self.assertNotIn('if', self.steps[name])
        self.assertNotIn('detect', self.steps['Commit & push all']['if'])
        summary = self.steps['Notify auto-update result (Telegram)']
        result = self.run_step(summary['run'], STEP_OUTCOMES='detect=failure;descriptors=success')
        self.assertEqual(result.returncode, 1)
        self.assertIn('summary', (self.root / 'arguments').read_text())

    def test_failures_reach_summary_and_fail_job(self):
        setup = self.steps['Setup rclone + config']['run']
        self.assertIn('$attempt -le 3', setup)
        self.assertIn('& $rc version', setup)
        self.assertIn('if ($LASTEXITCODE -ne 0)', setup)
        self.assertIn('Get-Command rclone.exe -ErrorAction Stop', setup)
        self.assertNotIn('exit 0', setup)
        summary = self.steps['Notify auto-update result (Telegram)']
        self.assertIn('always()', summary['if'])
        for name in ('detect', 'rclone', 'manual', 'assets', 'code', 'descriptors'):
            self.assertIn(f'steps.{name}.outcome', summary['env']['STEP_OUTCOMES'])
        for outcome, status in (('assets=failure;code=success', 1), ('code=success', 0)):
            result = self.run_step(summary['run'], STEP_OUTCOMES=outcome)
            self.assertEqual(status, result.returncode)
            self.assertIn('summary', (self.root / 'arguments').read_text())

    def test_summary_is_scoped_to_run_and_attempt(self):
        path = self.auto['env']['SR_CLOUD_SUMMARY']
        for field in ('github.workspace', 'github.run_id', 'github.run_attempt'):
            self.assertIn(field, path)
        self.assertNotIn('sr-mods-aggregator/', path)

    def test_final_commit_requires_completed_catalog_and_limits_paths(self):
        step = self.steps['Commit & push all']
        self.assertIn("steps.descriptors.outcome == 'success'", step['if'])
        self.assertIn('git add -A -- descriptors mods state', step['run'])
        ignored = (ROOT / '.gitignore').read_text(encoding='utf-8').splitlines()
        for entry in ('_fill_chunks/', '_unit_chunks/', '_code_chunks/', '_extract_assets/',
                      '_regroup_store/', '_regroup_out/', '_regroup_tmp.zip'):
            self.assertIn('/' + entry, ignored)
