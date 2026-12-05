"""在临时裸仓库上验证推送只执行一次；不使用项目远端。"""

import json
import os
import shutil
import subprocess
import unittest
from unittest import mock

from tests.test_agent_paths import AgentTestCase
from xiaoyu import push_task


class PushForms(unittest.TestCase):
    def test_only_a_standalone_push_can_report_its_exit_code(self):
        for command in ('git push', 'git push --force origin main', '/usr/bin/git push origin HEAD:main'):
            self.assertEqual(push_task.form(command), 'direct')
        for command in ('git push | tail -20', 'cd repo && git push', 'env X=1 git push origin main',
                        'git -C other push', "bash -c 'git push'"):
            self.assertEqual(push_task.form(command), 'compound', command)
        for command in ('git log --grep push', 'git switch push', "echo 'git push'", 'ls'):
            self.assertFalse(push_task.form(command), command)


@unittest.skipUnless(shutil.which('git') and os.name != 'nt', '使用 POSIX 测试钩子')
class LocalPush(AgentTestCase):
    def setUp(self):
        super().setUp()
        self.config.sandbox = False
        self.config.bash_timeout = 1
        self.approve = mock.Mock(return_value=False)
        self.agent = self.build([], approver=self.approve)
        self.box = self.agent.toolbox
        self.addCleanup(self.box.tasks.shutdown)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'core.hooksPath', '.git/hooks')
        self.git('-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
                 '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'fixture')
        self.git('init', '--bare', '-q', 'remote.git')
        self.git('remote', 'add', 'origin', str(self.root / 'remote.git'))

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.root, encoding='utf-8', errors='replace')

    def hook(self, body):
        path = self.root / '.git/hooks/pre-push'
        path.write_text('#!/bin/sh\necho called >> calls\n' + body + '\n', encoding='utf-8')
        path.chmod(0o755)

    def tool(self, name='bash', **args):
        return self.agent._execute({'id': 'call', 'function': {
            'name': name, 'arguments': json.dumps(args)}})['content']

    def test_slow_push_duplicate_and_wait_share_one_hook(self):
        self.hook('sleep 2')
        self.assertIn('task-1', self.tool(command='git push origin main'))
        self.assertIn('仍在运行', self.tool(command='git push origin main'))
        self.assertIn('exit 0', self.tool('task_output', task_ids='task-1', timeout=10))
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.git('--git-dir=remote.git', 'rev-parse', 'main'))
        self.assertEqual((self.root / 'calls').read_bytes(), b'called\n')
        self.approve.assert_not_called()

    def test_escalation_failure_then_combined_retry_approval(self):
        self.hook('echo "FAIL: test_hook (fixture)" >&2; exit 1')
        args = dict(command='git push origin main', sandbox_permissions='danger-full-access', justification='测试钩子')
        with mock.patch.object(self.box, '_escalation_modes', return_value=['danger-full-access']):
            self.approve.return_value = True
            self.assertIn('task-1', self.tool(**args))
            output = self.tool('task_output', task_ids='task-1', timeout=10)
            self.assertIn('failed（exit 1', output)
            self.assertIn('日志报告测试失败：test_hook', output)
            self.assertIn('远端结果未核实', output)
            self.assertIn('没有启动命令', self.tool(command='git push origin main | tail -5'))
            self.approve.assert_called_once()
            self.assertEqual((self.root / 'calls').read_bytes(), b'called\n')
            self.approve.return_value = False
            self.assertIn('拒绝', self.tool(command='git push --force origin main'))
            self.assertEqual(self.approve.call_count, 2)
            self.hook('exit 0')
            self.approve.return_value = True
            self.assertIn('task-2', self.tool(**args))
            self.assertIn('exit 0', self.tool('task_output', task_ids='task-2', timeout=10))
            self.assertEqual(self.approve.call_count, 3)
            self.assertEqual((self.root / 'calls').read_bytes(), b'called\ncalled\n')

    def test_cancel_does_not_schedule_another_push(self):
        self.hook('sleep 30')
        self.tool(command='git push origin main')
        self.tool('kill_task', task_id='task-1')
        self.assertIn('cancelled', self.tool('task_output', task_ids='task-1', timeout=5))
        self.assertIn('拒绝', self.tool(command='git push origin HEAD:another'))
        self.assertEqual(self.box.tasks.known_ids(), ['task-1'])
        self.assertFalse(self.git('--git-dir=remote.git', 'for-each-ref'))
