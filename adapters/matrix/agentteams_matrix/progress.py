"""Display native envelope calls and results without changing model history."""
import asyncio
import json
import logging
import re
import time


from run_progress import progress_text, progress_value as bounded
try:
    from run_file_activity import FileActivity
except ImportError:  # Older Core build contexts
    FileActivity = None

logger = logging.getLogger(__name__)


def project_dir():
    try:
        from qwenpaw.config import context
        return context.current_project_dir.get(None)
    except (ImportError, AttributeError):
        return None


class MatrixProgress:
    def __init__(self, send, run_id):
        self.send, self.run_id, self.calls = send, run_id, {}
        self.files = FileActivity() if FileActivity else None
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
                if block['tool_name'] in ('execute_shell_command', 'write_file', 'edit_file') and hasattr(self.files, 'observe'):
                    self.files.observe(block, command=block['tool_name'] == 'execute_shell_command')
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
                if self.files and data['name'] in ('edit_file', 'write_file') and isinstance(arguments, dict):
                    try:
                        activity = await asyncio.to_thread(
                            self.files.snapshot, arguments.get('file_path') or arguments.get('path'), project_dir(),
                            arguments if block['arguments'].get('truncated') else None)
                        if activity:
                            block['file_activity'] = activity
                    except Exception:
                        logger.debug('File activity unavailable')
                if block['tool_name'] in ('execute_shell_command', 'write_file', 'edit_file') and hasattr(self.files, 'observe'):
                    self.files.observe(block, command=block['tool_name'] == 'execute_shell_command')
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
