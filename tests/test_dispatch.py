"""Synthetic case only. Exercise the installed command outside the checkout."""
import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DispatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.case = Path(tmp.name)
        for file in (ROOT / 'assets').glob('*.csv'):
            (self.case / file.name).write_bytes(file.read_bytes())
        self.add('person-register', person_id='P1', preferred_label='Ada Example')
        self.add('artifact-register', artifact_id='A1', person_ids='P1', directness='direct', archival_reference='X/7')
        self.add('claims-register', claim_id='C1', subject_person_ids='P1',
                 claim_text='Synthetic fact', artifact_ids='A1', status='single-source')
        self.add('search-log', search_id='S1', target_person_ids='P1', query='Ada',
                 source_or_domain='books', filters='vol 1', result_status='read', artifact_ids='A1')
        self.task = dict(id='one', person='P1', question='Birth?', surname='Example',
                         place='Town', period='1899', source='books', locator='vol 2', target='entry')
        self.plan = dict(slots=2, tasks=[self.task])

    def add(self, register, **row):
        if register == 'search-log':
            row.setdefault('research_goal', 'Birth?')
            task_id = row.pop('task_id', 'one')
            row['query'] = f'[{task_id} | Town | 1899 | entry] ' + row.get('query', 'Ada')
        path = self.case / (register + '.csv')
        with path.open(encoding='utf-8-sig') as f:
            fields = next(csv.reader(f))
        with path.open('a', newline='', encoding='utf-8') as f:
            csv.DictWriter(f, fieldnames=fields).writerow(row)

    def check(self, code=0):
        (self.case / 'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/dispatch.py'), '.', 'plan.json'],
                                cwd=self.case, capture_output=True)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout) if not code else result.stderr.decode()

    def test_brief_and_history(self):
        brief = self.check()['dispatch'][0]
        self.assertEqual(brief['history']['searches'][0]['search_id'], 'S1')
        self.assertEqual(brief['history']['artifacts'][0]['artifact_id'], 'A1')
        self.assertEqual(brief['history']['claims'][0]['claim_id'], 'C1')
        self.task.pop('surname')
        self.assertIn('surname', self.check(2))
        self.task['unknown_surname_reason'] = 'Foundling, only a given name recorded'
        self.assertEqual(len(self.check()['dispatch']), 1)

    def test_repeat_and_duplicate(self):
        self.task['locator'] = 'VOL 1'
        self.assertEqual(self.check()['review'], ['one'])
        self.task['retry_reason'] = 'New scan'
        self.plan['tasks'].append(dict(self.task, id='two'))
        self.assertIn('duplicate', self.check(2))

    def test_slots_checkpoint_and_handoff(self):
        self.plan['tasks'] += [dict(self.task, id='two', source='docs', access='login'),
                               dict(self.task, id='three', source='maps', priority=5),
                               dict(self.task, id='four', source='index', priority=9)]
        self.task.update(state='running', seconds=260, progress='pages')
        result = self.check()
        self.assertEqual([b['id'] for b in result['dispatch']], ['four'])
        self.assertEqual(result['checkpoints'], {'one': 'continue'})
        self.assertEqual(result['handoffs']['docs'][0]['access'], 'login')
        self.task.update(seconds=10, progress='stalled')
        self.assertEqual(self.check()['checkpoints'], {'one': 'pivot'})
        self.task.update(state='blocked', blocker='Missing scan', next_step='Request scan')
        self.assertEqual(len(self.check()['dispatch']), 2)

    def test_gate_and_metrics(self):
        self.task.update(state='inspected', seconds=180)
        self.assertIn('search_id', self.check(2))
        self.task.update(search_id='S1', locator='vol 1', inspected='p. 7', outcome='Birth entry',
                         new_claims=['C1'], reviewed_by='editor')
        self.plan.update(wall_seconds=1800, baseline_claims=[])
        result = self.check()
        self.assertEqual(result['status'], 'review_scope')
        self.assertEqual(result['metrics']['claims_per_hour'], 2)
        self.plan['baseline_claims'] = ['C1']
        self.assertEqual(self.check()['metrics']['claims_per_hour'], 0)
        self.task['next_step'] = 'Inspect another open page'
        self.assertEqual(self.check()['status'], 'open')
        self.task['search_id'] = 'S99'
        self.assertIn('S99', self.check(2))

    def test_block_is_not_completion(self):
        self.task.update(access='payment')
        result = self.check()
        self.assertEqual(result['dispatch'], [])
        self.assertEqual(result['status'], 'blocked')

    def test_catalogue_cannot_close_a_route(self):
        self.add('search-log', search_id='S2', target_person_ids='P1', source_or_domain='books',
                 filters='vol 2', result_status='found', artifact_ids='A1')
        self.task.update(state='inspected', search_id='S2', inspected='catalogue', outcome='entry')
        self.assertIn('result_status', self.check(2))

    def test_limit_is_shared_and_independent_work_continues(self):
        self.plan['tasks'] += [dict(self.task, id='other', locator='vol 3'),
                               dict(self.task, id='independent', source='maps')]
        self.task.update(access='rate_limit')
        result = self.check()
        self.assertEqual(result['pause_sources'], ['books'])
        self.assertEqual([x['id'] for x in result['dispatch']], ['independent'])

    def test_dependencies_and_unrelated_evidence(self):
        self.task.update(after=['missing'])
        self.assertIn('dependency', self.check(2))
        self.task.pop('after')
        self.task.update(state='inspected', search_id='S1', locator='vol 1', inspected='p. 7',
                         outcome='Read', new_claims=['C1'], reviewed_by='editor')
        self.plan['baseline_claims'] = []
        self.add('search-log', search_id='S2', target_person_ids='P1', source_or_domain='books',
                 filters='vol 1', result_status='read', artifact_ids='A2')
        self.task['search_id'] = 'S2'
        self.assertIn('evidence', self.check(2))

    def test_private_summary_and_bounded_negative(self):
        self.add('search-log', search_id='S2', target_person_ids='P1', source_or_domain='books',
                 filters='vol 2', result_status='range-checked')
        self.task.update(state='inspected', search_id='S2', inspected='pp. 7–9',
                         outcome='No entry in range', seconds=180)
        self.plan.update(wall_seconds=240, human_wait_seconds=60)
        metrics = self.check()['metrics']
        self.assertIsNone(metrics['claims_per_hour'])
        self.assertEqual(metrics['bounded_negatives'], 1)
        self.assertEqual(metrics['human_wait_seconds'], 60)
        self.plan['human_wait_seconds'] = 300
        self.assertIn('human_wait_seconds', self.check(2))

    def test_followup_resolution_preserves_old_log(self):
        self.add('search-log', search_id='S2', target_person_ids='P1', source_or_domain='books',
                 filters='vol 2', result_status='read', next_step='Read vol 1')
        self.task.update(state='inspected', search_id='S2', inspected='p. 7', outcome='Read')
        self.assertEqual(self.check()['status'], 'open')
        self.task['followup_task'] = 'two'
        self.assertIn('followup_task', self.check(2))
        self.add('search-log', search_id='S3', target_person_ids='P1', source_or_domain='books',
                 filters='vol 1', result_status='read', task_id='two')
        self.plan['tasks'].append(dict(self.task, id='two', locator='vol 1', search_id='S3'))
        self.plan['tasks'][1].pop('followup_task')
        self.assertEqual(self.check()['status'], 'review_scope')

    def test_dependency_does_not_hide_rate_limit(self):
        self.task.update(access='rate_limit', after=['other'])
        self.plan['tasks'] += [dict(self.task, id='other', source='maps', access='open', after=[]),
                               dict(self.task, id='same', locator='vol 3', access='open', after=[])]
        result = self.check()
        self.assertEqual(result['pause_sources'], ['books'])
        self.assertEqual([x['id'] for x in result['dispatch']], ['other'])

    def test_periods_are_distinct(self):
        self.plan['tasks'].append(dict(self.task, id='two', period='1900'))
        self.assertEqual(len(self.check()['dispatch']), 1)

    def test_search_for_another_question(self):
        self.task.update(question='Burial?', state='inspected', search_id='S1', locator='vol 1',
                         inspected='p. 7', outcome='Read')
        self.assertIn('research_goal', self.check(2))

    def test_lead_cannot_count_as_evidence(self):
        self.add('artifact-register', artifact_id='A2', person_ids='P1', directness='lead-only')
        self.add('claims-register', claim_id='C2', subject_person_ids='P1',
                 claim_text='Lead', artifact_ids='A2', status='single-source')
        self.add('search-log', search_id='S2', target_person_ids='P1', source_or_domain='books',
                 filters='vol 2', result_status='read', artifact_ids='A2')
        self.task.update(state='inspected', search_id='S2', inspected='p. 7', outcome='Read',
                         new_claims=['C2'], reviewed_by='editor')
        self.assertIn('evidence', self.check(2))

    def test_busy_source_does_not_take_a_second_slot(self):
        self.task.update(state='running', seconds=260, progress='pages', last_check_seconds=200)
        self.plan['tasks'] += [dict(self.task, id='busy', state='ready', locator='vol 3', priority=10),
                               dict(self.task, id='free', state='ready', source='press')]
        r = self.check()
        self.assertEqual([x['id'] for x in r['dispatch']], ['free'])
        self.assertEqual(r['checkpoints'], {})

    def test_incomplete_timing_is_explicit(self):
        self.task.update(state='inspected', search_id='S1', locator='vol 1', inspected='p. 7',
                         outcome='Read', useful_at_seconds=45)
        self.plan.update(wall_seconds=200)
        r = self.check()
        self.assertEqual(r['metrics']['first_useful_seconds'], 45)
        self.assertIsNone(r['metrics']['worker_minutes'])

    def test_one_log_row_cannot_cover_two_ranges(self):
        self.task.update(state='inspected', search_id='S1', locator='vol 1', inspected='p. 7',
                         outcome='Read')
        self.plan['tasks'].append(dict(self.task, id='other', period='1910'))
        self.assertIn('reuse', self.check(2))

    def test_wrong_scope_cannot_release_dependent(self):
        self.plan['tasks'].append(dict(self.task, id='two', source='press', after=['one']))
        self.task.update(state='inspected', search_id='S1', locator='vol 1', inspected='p. 7',
                         target='pp. 90–100', outcome='Read')
        self.assertIn('scope', self.check(2))
        self.task['target'] = 'entry'
        self.assertEqual(self.check()['dispatch'][0]['id'], 'two')

    def test_incomplete_handoff(self):
        self.task.update(access='payment', state='blocked')
        self.assertEqual(self.check()['incomplete_handoffs'], ['one'])
        self.task.update(blocker='Subscription required', next_step='Return entry and heading')
        self.assertEqual(self.check()['incomplete_handoffs'], [])

    def stop(self, expected):
        path = self.case / 'plan.json'
        path.write_text(json.dumps(self.plan), encoding='utf-8')
        result = subprocess.run([sys.executable, '-I', str(ROOT / 'scripts/dispatch.py'),
                                 '.', 'plan.json', '--check-stop'], cwd=self.case, capture_output=True)
        self.assertEqual(result.returncode, expected, result.stderr)
        return json.loads(result.stdout)['stop_check']

    def test_stop_distinguishes_progress_and_external_dependency(self):
        self.task['prior_search_ids'] = ['S1']
        self.assertEqual(self.stop(3)['decision'], 'continue')
        self.task.update(access='login')
        self.assertEqual(self.stop(3)['decision'], 'continue')
        self.task.update(blocker='Viewer requires sign-in', next_step='Return page 8')
        self.assertEqual(self.stop(4)['decision'], 'blocked')
        self.plan['tasks'].append(dict(self.task, id='other', source='press', access='open'))
        self.plan['tasks'][1].pop('blocker')
        self.assertEqual(self.stop(3)['decision'], 'continue')

    def test_stop_reconciles_unassigned_history_and_new_leads(self):
        self.task.update(state='inspected', search_id='S1', locator='vol 1', inspected='p. 7',
                         outcome='Read')
        self.assertEqual(self.stop(0)['decision'], 'review_scope')
        self.add('search-log', search_id='S2', result_status='found', next_step='Read original')
        self.assertEqual(self.stop(3)['unmapped_search_ids'], ['S2'])
        self.task['prior_search_ids'] = ['S2']
        self.assertEqual(self.stop(3)['unresolved_next_steps'], ['S2'])
        self.plan['tasks'].append(dict(self.task, id='next', state='ready', locator='vol 3'))
        self.assertEqual(self.stop(3)['decision'], 'continue')

    def test_blocked_viewer_does_not_hide_unchecked_mirror(self):
        self.add('search-log', search_id='S2', result_status='found', next_step='Inspect mirror')
        self.task.update(access='payment', blocker='Fee', next_step='Request access',
                         prior_search_ids=['S1', 'S2'])
        self.assertEqual(self.stop(3)['unresolved_next_steps'], ['S2'])
        self.task['blocked_steps'] = {'S2': 'Mirror also requires a subscription'}
        self.assertEqual(self.stop(4)['decision'], 'blocked')
        self.task.update(access='open', state='inspected', search_id='S1', locator='vol 1',
                         inspected='p. 7', outcome='Read')
        self.task.pop('blocker')
        self.task.pop('next_step')
        self.task.pop('blocked_steps')
        self.task['resolved_steps'] = {'S2': 'Checked the mirror on p. 7'}
        self.assertEqual(self.stop(0)['decision'], 'review_scope')

    def test_expansion_checks_unassigned_and_shared_history(self):
        self.plan['expand_sources'] = True
        self.task.update(gap='Find original birth page', range_key='E')
        self.add('search-log', search_id='S2', source_or_domain='BOOKS', filters=' vol   2 ')
        self.add('search-log', search_id='S3', target_person_ids='P2',
                 source_or_domain='books', filters='vol 2')
        result = self.check()
        self.assertEqual(result['review'], ['one'])
        self.assertEqual(result['overlap']['one'], ['S2', 'S3'])
        self.task['retry_reason'] = 'Previously uninspected supplements'
        self.assertEqual(self.check()['dispatch'][0]['id'], 'one')

    def test_expansion_blocks_reworded_work_and_prior_ranges(self):
        self.plan.update(expand_sources=True, known_ranges=['Repository / 1 / 7 / pp 2-3'])
        self.task.update(gap='Check original', range_key='repository / 1 / 7 / pp 2-3')
        self.assertEqual(self.check()['review'], ['one'])
        self.task.update(range_key='repository / 1 / 7 / pp 4-5')
        self.plan['tasks'].append(dict(self.task, id='again', source='mirror', question='Baptism?'))
        result = self.check()
        self.assertEqual([x['id'] for x in result['dispatch']], ['one'])
        self.assertEqual(result['review'], ['again'])
        self.assertEqual(result['overlap']['again'], ['task:one'])

    def test_expansion_requires_gap(self):
        self.plan.update(expand_sources=True)
        self.assertIn('gap', self.check(2))

    def test_expansion_reserves_only_eligible_ranges(self):
        self.plan['expand_sources'] = True
        self.task.update(gap='Check original', range_key='folio')
        twin = dict(self.task, id='other', source='mirror', priority=10, after=['one'])
        self.plan['tasks'].append(twin)
        self.assertEqual(self.check()['dispatch'][0]['id'], 'one')
        twin.pop('after')
        self.plan['tasks'].append(dict(twin, id='limit', locator='vol 4', access='rate_limit'))
        self.assertEqual(self.check()['dispatch'][0]['id'], 'one')
        self.plan['tasks'].pop()
        self.task.update(state='running', seconds=1)
        twin['retry_reason'] = 'New scan'
        self.assertEqual(self.check()['dispatch'], [])
        twin.pop('range_key')
        self.assertIn('range_key', self.check(2))

    def test_new_routes(self):
        from scripts.find_sources import catalogue
        urls = {row.url for row in catalogue((ROOT / 'references/seed-sources.md').read_text(encoding='utf8'))}
        for domain in ['repo.kpfu.ru', 'back2news.karazin.ua', 'escriptorium.karazin.ua',
                       '1950census.archives.gov', 'a860-historicalvitalrecords.nyc.gov']:
            self.assertTrue(any(domain in url for url in urls), domain)
