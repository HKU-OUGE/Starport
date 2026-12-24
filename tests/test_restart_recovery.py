import json
from pathlib import Path
import tempfile
import unittest

from compute_runtime.restart_recovery import (
    automatic_request, owns_pause, requeue_validation, validation_complete, validation_receipt,
)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'maintenance'
        self.root.mkdir()
        self.running = set()
        self.n = {'name': 'worker', 'state_root': str(self.root), 'configured_gpus': 2, 'instance_id': 'test'}
        self.nodes = {'worker': self.n}
        self.pause = self.root / 'management.json'
        self.pause.write_text(json.dumps({'accepting_new_jobs': False}))
        self.op = dict(id='a' * 32, node='worker', request_id='b' * 32, phase='failed',
                       mode='drain', resume=True, created_at=10, updated_at=30,
                       start_requested_at=12, checking_at=14, gpus=2, configuration_hash='test',
                       pause_stamp=self.pause.stat().st_mtime_ns, error='isolated_validation_failed')
        self.attempts = self.root.parent / 'gpu-idle-recovery' / 'attempts.json'
        self.attempts.parent.mkdir()
        self.attempts.write_text(json.dumps({'worker': {'dead_gpu_restart': {
            'instance_id': 'test', 'request_id': self.op['request_id'],
            'operation_id': self.op['id'], 'outcome': 'accepted'}}}))
        self.state = self.root / 'validation' / self.op['id'] / 'state.json'
        self.state.parent.mkdir(parents=True)
        self.state.write_text(json.dumps({'id': self.op['id'], 'status': 'failed',
                                         'allocation_released': True, 'cleanup_finished': True}))

    def store(self, op, **fields):
        op.update(fields)

    def test_closed_attempt_has_one_new_id_and_returns_only_to_checks(self):
        requeue_validation(self, [self.op], 59)
        self.assertEqual(self.op['phase'], 'failed')
        requeue_validation(self, [self.op], 60)
        self.assertEqual(self.op['phase'], 'checking')
        self.assertEqual(self.op['validation_retries'], 1)
        new_id = self.op['validation_id']
        self.assertNotEqual(new_id, self.op['id'])
        requeue_validation(self, [self.op], 200)
        self.assertEqual(new_id, self.op['validation_id'])
        self.op.update(phase='failed', updated_at=250, error='restart_health_check_failed')
        requeue_validation(self, [self.op], 300)
        self.assertEqual(self.op['phase'], 'failed')
        requeue_validation(self, [self.op], 370)
        self.assertEqual(self.op['validation_id'], new_id)
        self.assertEqual(self.op['phase'], 'checking')

    def test_manual_pause_and_changed_authority_are_preserved(self):
        self.assertTrue(automatic_request(self, self.n, self.op))
        for changes in ({'mode':'force'}, {'resume':False}, {'pause_stamp':0},
                        {'request_id':'c'*32}, {'configuration_hash':None},
                        {'error':'server_configuration_changed'}, {'gpus':3}):
            op = {**self.op, **changes}
            requeue_validation(self, [op], 500)
            self.assertEqual(op['phase'], 'failed')
        self.n['dead_gpu_auto_restart'] = False
        requeue_validation(self, [self.op], 500)
        self.assertEqual(self.op['phase'], 'failed')
        self.n['dead_gpu_auto_restart'] = True
        self.pause.write_text(json.dumps({'accepting_new_jobs':False, 'pause_owner':'manual'}))
        self.assertFalse(owns_pause(self.n, self.op))
        requeue_validation(self, [self.op], 500)
        self.assertEqual(self.op['phase'], 'failed')

    def test_competing_or_unconfirmed_work_is_never_relaunched(self):
        for state in ('queued', 'cancelled', 'completed'):
            other = {**self.op, 'id':'d'*32, 'created_at':40, 'phase':state}
            requeue_validation(self, [self.op, other], 500)
            self.assertEqual(self.op['phase'], 'failed')
        for field, value in [('cleanup_finished',False), ('allocation_released',False),
                             ('status','running'), ('id','unrelated')]:
            evidence = {'id':self.op['id'], 'status':'failed', 'cleanup_finished':True, 'allocation_released':True}
            self.state.write_text(json.dumps({**evidence, field:value}))
            requeue_validation(self, [self.op], 500)
            self.assertEqual(self.op['phase'], 'failed')
        self.state.unlink()
        requeue_validation(self, [self.op], 500)
        self.assertEqual(self.op['phase'], 'failed')

    def test_full_result_mandatory(self):
        good = dict(passed=True, collective_backend='nccl', cuda_devices_passed=2, hashes_verified=True, resources_released=True,
                    network=dict(available=True, controlled_https=True, direct_public_blocked=True,
                                 unavailable_proxy_blocked=True))
        self.assertTrue(validation_complete(good, 2))
        for changed in ({'collective_backend':'gloo'}, {'cuda_devices_passed':1}, {'resources_released':False},
                        {'network':{}}, {'hashes_verified':False}):
            self.assertFalse(validation_complete({**good, **changed}, 2))

    def test_resume_rereads_only_the_verified_fields_including_nccl(self):
        raw = dict(passed=True, cuda_devices_passed=8, hashes_verified=True, resources_released=True,
                   collective_backend='nccl', diagnostic='private',
                   network=dict(controlled_https=True, direct_public_blocked=True,
                                unavailable_proxy_blocked=True, detail='private'))
        receipt = json.loads(json.dumps(validation_receipt(raw, 8)))
        self.assertNotIn('private', json.dumps(receipt))
        self.assertTrue(validation_complete(receipt, 8))
        self.assertEqual(receipt.pop('collective_backend'), 'nccl')
        with self.assertRaisesRegex(ValueError, 'validation_failed'):
            validation_receipt(receipt, 8)
        for count in (0, 1):
            raw = {**receipt, 'cuda_devices_passed':count}
            self.assertTrue(validation_complete(validation_receipt(raw, count), count))
