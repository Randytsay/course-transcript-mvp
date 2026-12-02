from __future__ import annotations

import fcntl
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import test_golden_v2_drive_revision as fixture
from app.pipeline import golden_v2_paid_executor as executor
from app.pipeline import golden_v2_trusted_dispatch as dispatch
from app.jobs.golden_v2_ledger import V2Conflict


class ExecutorTests(unittest.TestCase):
    def test_paid_cycle_telemetry_does_not_report_truthy_string_as_call(self):
        result = self.run_pass(paid_services=lambda _: {})
        self.assertIsNone(result["provider_calls_started"])
        self.assertEqual(result["provider_call_audit_status"],
                         "UNKNOWN_REQUIRES_IMMUTABLE_STAGE_AUDITS")

    def setUp(self):
        self.fixture = fixture.DriveRevisionTests(); self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.ledger = self.fixture.ledger
        self.calls = 0

    def services(self, snapshot):
        return {'verify_owner': lambda _: True, 'verify_capability_and_pricing': lambda _: True,
                'read_metadata': self.fixture.live,
                'stage_options': {'storage_client': object(), 'vertex_client': object(),
                                  'bucket_name': 'private-test', 'object_prefix': 'v2-only',
                                  'cost_estimator': lambda _: 30, 'cost_accountant': lambda _: 25}}

    def run_pass(self, **options):
        args = dict(database=self.fixture.db, artifact_root=self.fixture.root, enabled=True,
                    paid_services=self.services, recovery_services=lambda _: {})
        args.update(options)
        return executor.run_paid_executor_pass(**args)

    def complete(self, **kwargs):
        self.calls += 1
        kwargs['ledger'].complete(kwargs['claim'], evidence_sha='a'*64, actual_cents=25)
        return {}

    def test_disabled_never_opens_db_or_constructs_provider(self):
        def fail(_): self.fail('factory forbidden')
        result = executor.run_paid_executor_pass(database=Path('/does-not-exist'), artifact_root=Path('/does-not-exist'),
                                                 paid_services=fail, recovery_services=fail)
        self.assertEqual(result['action'], 'PAID_EXECUTOR_DISABLED')

    def test_success_advances_once_and_reuses_complete_primary(self):
        with patch.object(dispatch, 'execute_approved_primary_stage', autospec=True, side_effect=self.complete):
            result = self.run_pass()
        self.assertEqual(self.calls, 1)
        self.assertEqual(result['outcomes'][0]['action'], 'PAID_STAGE_DISPATCH_RETURNED')
        self.assertEqual(self.ledger.status(self.fixture.job)['stages'][0]['state'], 'COMPLETE')
        # Next pass sees Chirp, never primary again; malformed services hold.
        with patch.object(dispatch, 'execute_approved_primary_stage', autospec=True, side_effect=self.complete):
            self.run_pass()
        self.assertEqual(self.calls, 1)

    def test_timeout_retains_claim_and_next_cycle_never_reissues(self):
        with patch.object(dispatch, 'execute_approved_primary_stage', autospec=True, side_effect=TimeoutError('private upstream error')) as provider:
            first = self.run_pass()
            second = self.run_pass()
        self.assertEqual(provider.call_count, 1)
        self.assertEqual(first['outcomes'][0]['action'], 'JOB_REQUIRES_RECONCILIATION')
        self.assertEqual(second['outcomes'][0]['action'], 'REVIEW_OR_RECONCILIATION_REQUIRED')
        self.assertNotIn('private upstream', str(first))

    def test_owner_or_capability_denial_does_not_claim(self):
        before = self.ledger.status(self.fixture.job)
        for field in ['verify_owner', 'verify_capability_and_pricing']:
            def factory(snapshot): return {**self.services(snapshot), field: lambda _: False}
            self.assertEqual(self.run_pass(paid_services=factory)['outcomes'][0]['action'], 'JOB_REQUIRES_RECONCILIATION')
            self.assertEqual(self.ledger.status(self.fixture.job), before)

    def test_worker_lock_and_exact_source_rejection(self):
        with (self.fixture.root / 'paid-executor.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_pass()['action'], 'PAID_EXECUTOR_BUSY')
        def wrong(snapshot): return {**self.services(snapshot), 'read_metadata': lambda _: {**self.fixture.live(None), 'version': 'changed'}}
        before = self.ledger.status(self.fixture.job)
        self.run_pass(paid_services=wrong)
        self.assertEqual(self.ledger.status(self.fixture.job), before)

    def test_runtime_factory_cannot_replace_cas_identity(self):
        def invalid(snapshot): return {**self.services(snapshot), 'expected_source_sha': 'b'*64}
        before = self.ledger.status(self.fixture.job)
        self.run_pass(paid_services=invalid)
        self.assertEqual(self.ledger.status(self.fixture.job), before)

    def test_provider_free_factory_does_not_authorize_unknown_or_review_states(self):
        state = self.ledger.status(self.fixture.job)
        claim = self.ledger.claim_next(self.fixture.job, worker_id='prior')
        self.ledger.mark_outcome_unknown(claim)
        result = self.run_pass(paid_services=lambda _: self.fail('unknown outcome cannot dispatch'))
        self.assertEqual(result['outcomes'], [])

    def test_bounded_standard_repair_hook_uses_trusted_factory_only_with_qa_sha(self):
        # Provider-free integration at the live paid-executor dispatch boundary.
        with patch.object(dispatch, 'execute_approved_primary_stage',
                          autospec=True, side_effect=self.complete):
            self.run_pass()
        self.ledger.claim_next(self.fixture.job, worker_id='prior-chirp')
        sha = 'd' * 64
        repair_context = {
            'storage_client': object(), 'bucket_name': 'private-test',
            'object_prefix': 'test-repair', 'standard_gateway': object(),
            'estimate_window_cents': lambda _: 2,
            'approving_actor': 'test-owner',
            'approval_reference': 'signed-test-grant',
            'max_intervals': 4, 'max_total_ms': 60000,
        }
        with patch.object(executor, 'run_chirp_recovery_pass',
                          return_value={
                              'job_id': self.fixture.job,
                              'action': 'STANDARD_REPAIR_APPROVAL_REQUIRED',
                              'acoustic_qa_sha256': sha,
                          }) as recovery, patch.object(
                              executor, 'auto_execute_chirp_standard_repair',
                              return_value={'action': 'AUTO_STANDARD_REPAIR_SUBMITTED',
                                            'provider_submissions': 1},
                          ) as auto:
            result = self.run_pass(
                paid_services=lambda _: self.fail('must not resubmit primary'),
                recovery_services=lambda _: {
                    'gateway': object(), 'cost_accountant': lambda _: 2},
                repair_services=lambda _: repair_context)
        self.assertEqual(recovery.call_count, 1)
        self.assertEqual(auto.call_count, 1)
        self.assertEqual(auto.call_args.kwargs['acoustic_qa_sha256'], sha)
        self.assertEqual(auto.call_args.kwargs['approval_reference'], 'signed-test-grant')
        self.assertEqual(result['outcomes'][0]['action'],
                         'AUTO_STANDARD_REPAIR_SUBMITTED')

    def test_standard_repair_refuses_missing_source_bound_qa_and_service(self):
        with patch.object(dispatch, 'execute_approved_primary_stage',
                          autospec=True, side_effect=self.complete):
            self.run_pass()
        self.ledger.claim_next(self.fixture.job, worker_id='prior-chirp')
        with patch.object(executor, 'run_chirp_recovery_pass',
                          return_value={
                              'job_id': self.fixture.job,
                              'action': 'STANDARD_REPAIR_APPROVAL_REQUIRED',
                          }), patch.object(
                              executor, 'auto_execute_chirp_standard_repair',
                          ) as auto:
            result = self.run_pass(
                paid_services=lambda _: self.fail('must not repeat primary'),
                recovery_services=lambda _: {
                    'gateway': object(), 'cost_accountant': lambda _: 2},
                repair_services=lambda _: self.fail(
                    'no repair service without a verified acoustic digest'))
        auto.assert_not_called()
        self.assertEqual(result['outcomes'][0]['action'],
                         'STANDARD_REPAIR_APPROVAL_REQUIRED')

    def test_chirp_recovery_uses_saved_operation_path_and_not_submit(self):
        with patch.object(dispatch, 'execute_approved_primary_stage', autospec=True, side_effect=self.complete): self.run_pass()
        self.ledger.claim_next(self.fixture.job, worker_id='prior-chirp')
        sentinel = {'gateway': object(), 'cost_accountant': lambda _: 2}
        with patch.object(executor, 'run_chirp_recovery_pass', return_value={'job_id': self.fixture.job, 'action': 'WAITING_FOR_EXISTING_OPERATIONS'}) as recover:
            result = self.run_pass(paid_services=lambda _: self.fail('recovery cannot resubmit'), recovery_services=lambda _: sentinel)
        self.assertEqual(recover.call_count, 1)
        self.assertIs(recover.call_args.kwargs['gateway'], sentinel['gateway'])
        self.assertEqual(result['outcomes'][0]['action'], 'WAITING_FOR_EXISTING_OPERATIONS')

    def test_human_audio_review_required_holds_without_third_optional_dispatch(self):
        with patch.object(dispatch, 'execute_approved_primary_stage',
                          autospec=True, side_effect=self.complete):
            self.run_pass()
        c_claim = self.ledger.claim_next(self.fixture.job, worker_id='prior-chirp')
        self.ledger.complete(c_claim, evidence_sha='b'*64, actual_cents=10)
        cmp_claim = self.ledger.claim_next(self.fixture.job, worker_id='prior-cmp')
        self.ledger.complete(cmp_claim, evidence_sha='c'*64, actual_cents=0, comparison_has_dispute=True)
        result = self.run_pass(paid_services=lambda _: self.fail('must not dispatch third_optional'))
        self.assertEqual(result['outcomes'][0]['action'], 'HUMAN_AUDIO_REVIEW_REQUIRED')
