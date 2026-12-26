"""Display native envelope calls and results without changing model history."""
import asyncio
import json
import logging
import os
from functools import lru_cache
from itertools import islice
from pathlib import Path
import re
import subprocess
import time


from run_progress import progress_text, progress_value as bounded
logger = logging.getLogger(__name__)


def branch_source(root, branch):
    """Read local creation evidence only. An upstream can change independently."""
    deadline = time.monotonic() + 0.4

    def git(*args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return []
        try:
            result = subprocess.run(['git', '-C', str(root), *args], capture_output=True,
                                    text=True, timeout=remaining, check=False, env={**os.environ, 'LC_ALL': 'C'})
        except subprocess.TimeoutExpired:
            return []
        return result.stdout.splitlines() if not result.returncode else []

    history = git('reflog', 'show', '-n', '256', '--format=%H %gd %gs', '--date=unix', 'refs/heads/' + branch)
    if not history:
        return None
    commit, _, rest = history[-1].partition(' ')
    ref, _, message = rest.partition(' ')
    if not message.startswith('branch: Created from '):
        return None
    source = message.removeprefix('branch: Created from ')
    if source == 'HEAD':
        stamp = ref.rsplit('@', 1)[-1]
        suffix = ' to ' + branch
        prefix = f'{commit} HEAD@{stamp} checkout: moving from '
        origins = [row[len(prefix):-len(suffix)] for row in
                   git('reflog', 'show', '-n', '256', '--format=%H %gd %gs', '--date=unix', 'HEAD')
                   if row.startswith(prefix) and row.endswith(suffix)]
        if len(origins) != 1:
            return None
        source = origins[0]
    if source == branch or re.fullmatch('[0-9a-f]{7,64}', source):
        return None
    refs = git('rev-parse', '--symbolic-full-name', '--verify', '--end-of-options', source)
    if len(refs) == 1 and refs[0].startswith(('refs/heads/', 'refs/remotes/')):
        return refs[0].removeprefix('refs/heads/').removeprefix('refs/remotes/')
    return None


def file_activity(raw, source_for=branch_source):
    """Use only the native project context. The Matrix process cwd may be unrelated."""
    if not isinstance(raw, str) or not raw or len(raw) > 4096:
        return None
    path = Path(raw)
    if not path.name or '..' in path.parts or re.search(r'[\x00-\x1f]', raw):
        return None
    try:
        from qwenpaw.config import context
        project = context.current_project_dir.get(None)
    except (ImportError, AttributeError):
        project = None
    info = {'path': path.name}
    if project and Path(project).is_absolute():
        root = Path(project)
        path = root / path
        if path.is_relative_to(root):
            info.update(path=str(path.relative_to(root)), workspace=root.name)
    if not path.is_absolute():
        return bounded({'path': str(path)})
    directory = path.parent
    while directory != directory.parent and not directory.is_dir():
        directory = directory.parent
    try:
        result = subprocess.run(
            ['git', '-C', str(directory), 'rev-parse', '--show-toplevel', '--abbrev-ref', 'HEAD'],
            capture_output=True, text=True, timeout=0.4, check=False)
        lines = result.stdout.splitlines()
        if lines and Path(lines[0]).is_absolute():
            root = Path(lines[0])
            relative = path.relative_to(root)
            info.update(path=str(relative), workspace=root.name)
            if not result.returncode and len(lines) == 2:
                info['branch'] = lines[1] if lines[1] != 'HEAD' else 'detached HEAD'
                if lines[1] != 'HEAD':
                    source = source_for(root, lines[1])
                    if source:
                        info['base_branch'] = source
            elif result.returncode:
                branch = subprocess.run(['git', '-C', str(directory), 'symbolic-ref', '--short', 'HEAD'],
                                        capture_output=True, text=True, timeout=0.4, check=False)
                if not branch.returncode:
                    info['branch'] = branch.stdout.strip()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return bounded(info)


def text_layout(arguments):
    """Describe a bounded prefix of a text write without publishing its contents."""
    for name in ('content', 'new_text', 'new_string', 'new_str', 'text'):
        value = arguments.get(name)
        if isinstance(value, str) and value:
            lines = value.count('\n') + int(not value.endswith('\n'))
            widths = [min(120, len(match[0].rstrip('\r')))
                      for match in islice(re.finditer(r'(?m)^[^\n]*', value), min(24, lines))]
            return {'line_count': lines, 'line_widths': widths}
    return {}


class MatrixProgress:
    def __init__(self, send, run_id):
        self.send, self.run_id, self.calls = send, run_id, {}
        # Recheck HEAD for each write, but resolve creation history once per checkout per run.
        self.source_for = lru_cache(maxsize=32)(branch_source)
        self.child_count = 0
        self.pending_children = {}
        self.closed = False
        self.segment = None
        self.supplements = set()

    def continue_after(self, event_id, original, text):
        if event_id in self.supplements:
            return
        self.supplements.add(event_id)
        self.segment = event_id
        asyncio.create_task(self.feedback(event_id, original, text))

    async def feedback(self, event_id, original, text):
        from runtime_feedback import continuation_content, generate_feedback
        try:
            states = [item['block']['status'] for item in list(self.calls.values())[-4:]]
            answer = await generate_feedback(original, text, states)
            if answer:
                await self.send(continuation_content(self.run_id, event_id, answer))
        except (OSError, ValueError, RuntimeError):
            logger.warning("Matrix supplement feedback was unavailable")

    async def publish(self, block, previous=None, *, segment=None):
        content = {'msgtype': 'm.notice', 'body': block.get('tool_name') or '执行过程',
                   'org.agentteams.progress_only': True, 'm.mentions': {'user_ids': []},
                   'org.agentteams.run': {'version': '1', 'run_id': self.run_id, 'blocks': [block]}}
        if segment:
            content['org.agentteams.run']['supplement_event_id'] = segment
        if previous:
            content = {'msgtype': 'm.notice', 'body': content['body'], 'org.agentteams.progress_only': True,
                       'm.mentions': {'user_ids': []}, 'm.new_content': content,
                       'm.relates_to': {'rel_type': 'm.replace', 'event_id': previous}}
        response = await self.send(content)
        return getattr(response, 'event_id', None)

    async def tool(self, event, *, finished):
        for part in event.content:
            data = getattr(part, 'data', None)
            if not isinstance(data, dict) or not data.get('call_id') or not data.get('name'):
                continue
            identity = data['call_id']
            previous = self.calls.get(identity)
            if finished:
                if not previous or previous['block']['status'] != 'running':
                    continue
                block = {**previous['block'], 'result': bounded(data.get('output')),
                         'status': 'succeeded' if data.get('state') == 'success' else 'failed',
                         'finished_at': int(time.time() * 1000)}
                if previous['event_id'] and block.get('file_activity'):
                    # The original Matrix event already carries the bounded write input.
                    # Keep the target and result usable even outside the history window.
                    block['arguments'] = {'file_path': block['file_activity']['path']}
                output = data.get('output')
                output = output.strip() if isinstance(output, str) else ''
                if block.get('subagents') and data['name'] == 'spawn_subagent':
                    # Batch entries always run in the background. The SDK returns
                    # SUCCESS even for individual submission errors.
                    receipts = {int(i): text for i, text in re.findall(r'^\[(\d+)/\d+\] (.*)$', output, re.M)}
                    children = []
                    for i, child in enumerate(block['subagents'], 1):
                        receipt = receipts.get(i, '') if previous['batch'] else output
                        ticket = re.match(r'^\[TASK_ID: ([^\]\n]+)\]', receipt)
                        if block['status'] == 'failed' or receipt.startswith('ERROR:') or output.startswith('ERROR:'):
                            state = 'failed'
                        elif ticket or previous['detached']:
                            state = 'running'
                            if ticket:
                                self.pending_children[ticket[1]] = child
                        else:
                            state = 'completed'
                        children.append({**child, 'status': state})
                    block['subagents'] = children
                elif data['name'] == 'check_agent_task' and block.get('subagents'):
                    task_id = previous['task_id']
                    prefix = f'[TASK_ID: {task_id}]\n[STATUS: finished]\n\nTask '
                    if output.startswith((prefix + 'completed.', prefix + 'failed.')):
                        state = 'completed' if output.startswith(prefix + 'completed.') else 'failed'
                        block['subagents'] = [{**block['subagents'][0], 'status': state}]
                        self.pending_children[task_id] = block['subagents'][0]
                await self.publish(block, previous['event_id'], segment=previous['segment'])
                previous['block'] = block
            elif not previous:
                arguments = data.get('arguments', {})
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except ValueError:
                        arguments = {'raw': arguments}
                block = {'type': 'tool_call', 'tool_call_id': identity, 'tool_name': data['name'],
                         'arguments': bounded(arguments), 'status': 'running',
                         'started_at': int(time.time() * 1000)}
                if data['name'] in ('edit_file', 'write_file') and isinstance(arguments, dict):
                    try:
                        activity = await asyncio.to_thread(file_activity, arguments.get('file_path') or arguments.get('path'),
                                                           self.source_for)
                        if activity:
                            if block['arguments'].get('truncated'):
                                activity.update(text_layout(arguments))
                            block['file_activity'] = activity
                    except Exception:
                        logger.debug('File activity unavailable')
                details = {}
                if data['name'] == 'spawn_subagent' and isinstance(arguments, dict):
                    batch = arguments.get('batch')
                    if isinstance(batch, str):
                        try:
                            batch = json.loads(batch)
                        except ValueError:
                            batch = None
                    tasks = batch if isinstance(batch, list) and batch else [arguments]
                    details['batch'] = bool(isinstance(batch, list) and batch)
                    details['detached'] = details['batch'] or str(arguments.get('background')).lower() in ('true', '1', 'yes')
                    children = []
                    for row in tasks:
                        if not isinstance(row, dict):
                            continue
                        self.child_count += 1
                        label = row.get('name') or row.get('agent_name')
                        title = row.get('task')
                        children.append({'id': f'child-{self.child_count}',
                                         'name': progress_text(label.strip())[:48] if isinstance(label, str) and label.strip() else f'QwenPaw-{self.child_count}',
                                         'task': progress_text(title.strip().split('\n', 1)[0])[:120] if isinstance(title, str) else '',
                                         'status': 'running'})
                    block.update(subagent_action='spawn_agent', subagents=children,
                                 subagent_target='、'.join(child['task'][:80] for child in children[:4]))
                elif data['name'] == 'check_agent_task' and isinstance(arguments, dict):
                    task_id = arguments.get('task_id')
                    if isinstance(task_id, str) and task_id in self.pending_children:
                        block.update(subagent_action='wait_agent', subagents=[self.pending_children[task_id]])
                        details['task_id'] = task_id
                segment = self.segment
                self.calls[identity] = {'block': block, 'event_id': await self.publish(block, segment=segment),
                                        'segment': segment, **details}

    async def finish(self, kind='quiet'):
        if self.closed:
            return
        await self.publish({'type': 'end', 'kind': kind,
                            'title': {'completed': '已完成', 'quiet': '已处理', 'failed': '执行失败', 'cancelled': '已停止'}[kind]}, segment=self.segment)
        self.closed = True
