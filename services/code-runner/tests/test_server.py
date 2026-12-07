import base64
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
from runner import server


def encoded(name, data):
    return {'name': name, 'data_base64': base64.b64encode(data).decode()}


def outputs(result):
    return {f['name']: base64.b64decode(f['data_base64']) for f in result['files']}


def _serve():
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, urllib.request.build_opener(urllib.request.ProxyHandler({}))


def test_successful_run_returns_output_file():
    code = (
        'text = open("input/upload.csv").read()\n'
        'extra = open("input/tool_results/01_tasks.json").read()\n'
        'open("output/result.txt", "w").write(text + extra)\n'
    )
    result = server.run_code(code, 30, {'upload.csv': b'a,b', 'tool_results/01_tasks.json': b'[]'})
    assert result['exit_code'] == 0, result['stderr']
    assert outputs(result) == {'result.txt': b'a,b[]'}


def test_timeout_kills_the_run_and_returns_no_files():
    code = 'import time\nopen("output/a.txt", "w").write("x")\nprint("start", flush=True)\ntime.sleep(30)'
    result = server.run_code(code, 2, {})
    assert result['timed_out'] and result['files'] == [] and 'start' in result['stdout']


def test_oversize_code_and_input_files_are_rejected():
    for body in ({'code': 'x' * 100_001}, {'code': '1', 'files': [encoded('a', b'0' * 16_000_001)]}):
        with pytest.raises(server.BadRequest):
            server.parse_request(body)


def test_links_unlisted_types_and_oversize_output_files_are_not_returned(tmp_path):
    secret = tmp_path / 'secret.txt'
    secret.write_text('private')
    code = (
        f'import os\nos.symlink({str(secret)!r}, "output/link.txt")\n'
        'os.mkdir("output/folder.txt")\nos.mkfifo("output/pipe.txt")\n'
        'open("output/run.sh", "w").write("x")\n'
        'open("output/big.txt", "wb").write(b"0" * 5_000_001)\n'
    )
    result = server.run_code(code, 30, {})
    assert result['exit_code'] == 0, result['stderr']
    assert result['files'] == [] and len(result['skipped_files']) == 5


def test_calls_from_the_container_itself_are_refused():
    httpd, opener = _serve()
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            opener.open(
                urllib.request.Request(
                    f'http://127.0.0.1:{httpd.server_port}/run', json.dumps({'code': 'print(1)'}).encode()
                ),
                timeout=5,
            )
        assert error.value.code == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_health_endpoint_reports_ok():
    httpd, opener = _serve()
    try:
        assert json.load(opener.open(f'http://127.0.0.1:{httpd.server_port}/health', timeout=5)) == {'status': 'ok'}
    finally:
        httpd.shutdown()
        httpd.server_close()
