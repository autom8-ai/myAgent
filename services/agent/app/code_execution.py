"""Model-written Python runs in the separate adk-code-runner container, never in this process.

This container holds every credential, so there is deliberately no local fallback: if the runner
is unreachable the run fails. Only the code, this turn's upload and this turn's tool results are sent.
"""

import base64
import json
import logging
import re
from pathlib import PurePosixPath

import httpx
from google.adk.code_executors.base_code_executor import BaseCodeExecutor
from google.adk.code_executors.code_execution_utils import CodeExecutionInput, CodeExecutionResult

from .context import _turn

log = logging.getLogger('adk.code')

OUTPUT_TYPES = {
    '.csv': 'text/csv',
    '.ics': 'text/calendar',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.json': 'application/json',
    '.md': 'text/markdown',
    '.pdf': 'application/pdf',
    '.png': 'image/png',
    '.svg': 'image/svg+xml',
    '.txt': 'text/plain',
    '.webp': 'image/webp',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
}
TOOL_RESULT_LIMIT = 1_000_000
TOOL_RESULTS_TOTAL = 4_000_000
TOOL_RESULTS_COUNT = 20
# Tools whose results are not data to compute on.
UNCAPTURED_PREFIXES = ('memory_', 'create_')
UNCAPTURED_TOOLS = frozenset({'list_skills', 'load_skill', 'search_skills', 'unload_skill'})


def _result_bytes(response):
    """The data a tool returned: the JSON inside an MCP text result, else the result itself."""
    if isinstance(response, dict) and isinstance(response.get('content'), list):
        text = '\n'.join(c.get('text', '') for c in response['content'] if isinstance(c, dict))
        if text:
            try:
                return json.dumps(json.loads(text), ensure_ascii=False).encode()
            except ValueError:
                return json.dumps({'text': text}, ensure_ascii=False).encode()
    return json.dumps(response, ensure_ascii=False, default=str).encode()


def capture_tool_result(tool, args, tool_context, tool_response):
    """after_tool_callback: keep this turn's tool results so code can read them as files.

    Saves the model retyping large results into a code block. Never changes the tool response.
    """
    try:
        context = _turn.get(None)
        files = None if context is None else context.get('code_files')
        name = tool.name
        if files is None or name in UNCAPTURED_TOOLS or name.startswith(UNCAPTURED_PREFIXES):
            return
        if isinstance(tool_response, dict) and (
            tool_response.get('isError') or tool_response.get('error') or tool_response.get('status') == 'error'
        ):
            return
        data = _result_bytes(tool_response)
        saved = [v for k, v in files.items() if k.startswith('tool_results/')]
        if (
            len(saved) >= TOOL_RESULTS_COUNT
            or len(data) > TOOL_RESULT_LIMIT
            or sum(map(len, saved)) + len(data) > TOOL_RESULTS_TOTAL
        ):
            return
        safe = re.sub(r'[^A-Za-z0-9_-]', '_', name)[:60]
        files[f'tool_results/{len(saved) + 1:02d}_{safe}.json'] = data
    except Exception as error:  # noqa: BLE001 - capture is best effort; the run continues without it
        log.warning('tool result not captured: %s', type(error).__name__)
    return


class SidecarCodeExecutor(BaseCodeExecutor):
    """Sends code to the runner and registers the files it produces as reply attachments."""

    url: str
    timeout_seconds: int = 30

    def execute_code(self, invocation_context, code_execution_input: CodeExecutionInput) -> CodeExecutionResult:
        context = _turn.get({})
        payload = {
            'code': code_execution_input.code,
            'timeout': self.timeout_seconds,
            'files': [
                {'name': name, 'data_base64': base64.b64encode(data).decode()}
                for name, data in dict(context.get('code_files') or {}).items()
            ],
        }
        try:
            # ADK calls this on a worker thread, so a blocking client is correct here.
            response = httpx.post(
                self.url + '/run',
                json=payload,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(self.timeout_seconds + 30, connect=3),
            )
            if response.status_code != 200:
                log.warning('code runner status=%s', response.status_code)
                reason = 'The code runner is busy.' if response.status_code == 429 else 'The code runner failed.'
                return CodeExecutionResult(stderr=reason + ' The code did not complete.')
            return self._result(response.json(), context)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            log.warning('code runner unavailable: %s', type(error).__name__)
            return CodeExecutionResult(stderr='The code runner is unavailable. The code did not complete.')

    def _result(self, body, context) -> CodeExecutionResult:
        stdout, stderr = str(body['stdout']), str(body['stderr'])
        if body['timed_out']:
            return CodeExecutionResult(stderr=f'{stdout}\n{stderr}\nTimed out after {self.timeout_seconds} seconds.')
        if body['exit_code'] != 0:
            # ADK shows only stderr for a failed run, so keep what was printed before the failure.
            return CodeExecutionResult(stderr=f'{stdout}\n{stderr or "The code exited with an error."}')
        notes = []
        attachments = context.get('attachments')
        delivered = []
        for item in body['files']:
            name = PurePosixPath(str(item['name'])).name
            mime_type = OUTPUT_TYPES.get(PurePosixPath(name).suffix.lower())
            if mime_type is None:
                continue
            if attachments is None:
                notes.append('Files cannot be attached in this context, so none were sent: ' + name)
                continue
            data = base64.b64decode(item['data_base64'], validate=True)
            attachments[:] = [a for a in attachments if a['name'] != name]  # a rerun replaces its earlier file
            attachments.append({'name': name, 'mime_type': mime_type, 'data': data})
            delivered.append(name)
        if delivered:
            notes.append('Files attached to your reply: ' + ', '.join(delivered))
        if body.get('skipped_files'):
            notes.append('Files not attached: ' + '; '.join(map(str, body['skipped_files'])))
        # Warnings on a successful run are output, not failure: ADK treats any stderr as a failed run.
        if stderr.strip():
            notes.append('Warnings:\n' + stderr)
        return CodeExecutionResult(stdout='\n'.join([stdout, *notes]))
