"""Display native envelope calls and results without changing model history."""
import asyncio
import json
import logging
import time


from run_progress import progress_text, progress_value as bounded
logger = logging.getLogger(__name__)


class MatrixProgress:
    def __init__(self, send, run_id):
        self.send, self.run_id, self.calls = send, run_id, {}
        self.child_count = 0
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
            content = {**content, 'm.new_content': content,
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
                if not previous:
                    continue
                block = {**previous['block'], 'result': bounded(data.get('output')),
                         'status': 'succeeded' if data.get('state') == 'success' else 'failed',
                         'finished_at': int(time.time() * 1000)}
                if block.get('subagents'):
                    state = 'failed' if block['status'] == 'failed' else 'completed'
                    block['subagents'] = [{**child, 'status': 'running' if state == 'completed' and detached else state}
                                          for child, detached in zip(block['subagents'], previous['detached'])]
                previous['block'] = block
                await self.publish(block, previous['event_id'], segment=previous['segment'])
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
                detached = []
                if data['name'] == 'spawn_subagent' and isinstance(arguments, dict):
                    batch = arguments.get('batch')
                    if isinstance(batch, str):
                        try:
                            batch = json.loads(batch)
                        except ValueError:
                            batch = None
                    tasks = batch if isinstance(batch, list) and batch else [arguments]
                    children = []
                    for row in tasks:
                        if not isinstance(row, dict):
                            continue
                        self.child_count += 1
                        label = row.get('name') or row.get('agent_name')
                        title = row.get('task')
                        children.append({'id': f'child-{self.child_count}',
                                         'name': progress_text(label.strip())[:48] if isinstance(label, str) and label.strip() else f'子智能体 {self.child_count}',
                                         'task': progress_text(title.strip().split('\n', 1)[0])[:120] if isinstance(title, str) else '',
                                         'status': 'running'})
                        detached.append(str(row.get('background', arguments.get('background'))).lower() in ('true', '1', 'yes'))
                    block.update(subagent_action='spawn_agent', subagents=children,
                                 subagent_target='、'.join(child['task'][:80] for child in children[:4]))
                segment = self.segment
                self.calls[identity] = {'block': block, 'event_id': await self.publish(block, segment=segment),
                                        'segment': segment, 'detached': detached}

    async def finish(self, kind='quiet'):
        if self.closed:
            return
        await self.publish({'type': 'end', 'kind': kind,
                            'title': {'completed': '已完成', 'quiet': '已处理', 'failed': '执行失败', 'cancelled': '已停止'}[kind]}, segment=self.segment)
        self.closed = True
