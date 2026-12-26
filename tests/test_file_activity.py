"""Exercise native Matrix progress against a real checkout without a Matrix server."""
import asyncio
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import os

harness = Path(__file__).resolve().parents[1]
default_core = harness.parent if (harness.parent / 'shared/lib/run_progress.py').exists() else harness / '.deps/AgentTeams'
core = Path(os.getenv('AGENTTEAMS_CORE_SOURCE', default_core))
spec = importlib.util.spec_from_file_location('native_progress', harness / 'adapters/matrix/agentteams_matrix/progress.py')
progress = importlib.util.module_from_spec(spec)
with patch.object(sys, 'path', [str(core / 'shared/lib'), *sys.path]):
    spec.loader.exec_module(progress)
    import run_file_activity as metadata


class FileActivityTest(unittest.TestCase):
    def test_shell_receipt(self):
        async def exercise(root):
            token = metadata.task_output.set(root)
            try:
                send = AsyncMock(return_value=SimpleNamespace(event_id='$start'))
                display = progress.MatrixProgress(send, 'run')
                def event(**args):
                    return SimpleNamespace(content=[SimpleNamespace(data=dict(
                        name='execute_shell_command', call_id='shell', **args))])
                await display.tool(event(arguments={'command': 'touch other'}), finished=False)
                (root / 'actual').touch()
                await display.tool(event(state='success', output='done'), finished=True)
                block = send.await_args.args[0]['m.new_content']['org.agentteams.run']['blocks'][0]
                self.assertEqual(block['file_activity']['path'], 'actual')
            finally:
                metadata.task_output.reset(token)
        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(exercise(Path(temp).resolve()))

    def test_write(self):
        async def exercise(root):
            def git(*args):
                subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True)

            git('init', '-b', 'feat/login')
            config = SimpleNamespace(context=SimpleNamespace(current_project_dir=SimpleNamespace(get=lambda _: root)))
            with patch.dict(sys.modules, {'qwenpaw.config': config}):
                self.assertEqual(metadata.file_activity('src/new.ts', progress.project_dir()),
                                 dict(workspace=root.name, branch='feat/login', path='src/new.ts'))
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-m', 'base')
            path = root / 'src' / 'login.ts'
            send = AsyncMock(return_value=SimpleNamespace(event_id='$start'))
            display = progress.MatrixProgress(send, 'run')

            def event(**args):
                return SimpleNamespace(content=[SimpleNamespace(data=dict(name='write_file', call_id='a', **args))])

            await display.tool(event(arguments={'file_path': str(path), 'content': 'x' * 6000}), finished=False)
            path.parent.mkdir()
            path.write_text('export const login = true')
            git('switch', '-c', 'other')
            self.assertEqual(metadata.file_activity(str(path))['base_branch'], 'feat/login')
            git('switch', '-c', 'explicit', 'feat/login')
            git('branch', '--set-upstream-to=other')
            self.assertEqual(metadata.file_activity(str(path))['base_branch'], 'feat/login')
            git('switch', '--detach')
            self.assertNotIn('base_branch', metadata.file_activity(str(path)))
            await display.tool(event(state='success', output='done'), finished=True)
            await display.tool(event(state='success', output='done'), finished=True)
            start, finish = [call.args[0] for call in send.await_args_list]
            self.assertEqual(finish['m.relates_to']['event_id'], '$start')
            self.assertNotIn('org.agentteams.run', finish)
            self.assertTrue(finish['org.agentteams.progress_only'])
            self.assertEqual(finish['m.new_content']['org.agentteams.run']['blocks'][0]['arguments'],
                             {'file_path': 'src/login.ts'})
            for payload, status in [(start, 'running'), (finish['m.new_content'], 'succeeded')]:
                block = payload['org.agentteams.run']['blocks'][0]
                self.assertEqual(block['status'], status)
                self.assertEqual(block['file_activity'], dict(workspace=root.name, branch='feat/login',
                                                             path='src/login.ts', line_count=1, line_widths=[120]))

        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(exercise(Path(temp).resolve()))

    def test_layout_is_bounded_and_format_independent(self):
        self.assertEqual(metadata.text_layout({'new_text': 'abc\r\n\nx\n'}),
                         {'line_count': 3, 'line_widths': [3, 0, 1]})
        self.assertEqual(metadata.text_layout({'content': 'x\n' * 90}),
                         {'line_count': 90, 'line_widths': [1] * 24})
        self.assertEqual(metadata.text_layout({'other': 'secret'}), {})

    def test_history_lookup_cached_per_run_and_branch(self):
        with patch.object(metadata, 'branch_source', return_value='main') as lookup:
            display = progress.MatrixProgress(None, 'run')
            for _ in range(20):
                self.assertEqual(display.files.source_for(Path('/repo'), 'feat/a'), 'main')
            display.files.source_for(Path('/repo'), 'feat/b')
            display.files.source_for(Path('/other'), 'feat/a')
            progress.MatrixProgress(None, 'next').files.source_for(Path('/repo'), 'feat/a')
            self.assertEqual(lookup.call_count, 4)

    def test_no_host_path(self):
        self.assertIsNone(metadata.file_activity('../escape'))
        with patch.object(metadata.subprocess, 'run', side_effect=OSError):
            self.assertEqual(metadata.file_activity('/tmp/file.txt'), {'path': 'file.txt'})
