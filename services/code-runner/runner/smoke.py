"""Run inside the deployed container: proves the libraries load and the isolation holds.

CI starts the freshly built image and runs `python -I /runner/smoke.py http://<runner>:8080 http://<agent>:8080`
from a second container on the same network, the way the agent reaches it (the runner refuses calls from itself).
The agent argument enables a check that sandboxed code cannot get a 200 from the agent.
"""

import base64
import json
import os
import sys
import urllib.request

# Usage: python -I /runner/smoke.py [RUNNER_URL [AGENT_URL]]. AGENT_URL may also come from the environment.
BASE = sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8080'
AGENT_URL = sys.argv[2] if len(sys.argv) > 2 else os.environ.get('AGENT_URL', '')

LIBRARIES = """
import io, pandas, numpy, openpyxl, pypdf, pymupdf, docx, fpdf, icalendar, dateutil
import matplotlib.pyplot as plt
from PIL import Image
frame = pandas.DataFrame({'month': ['a', 'b'], 'value': [1, 2]})
frame.to_excel('output/data.xlsx', index=False)
assert pandas.read_excel('output/data.xlsx')['value'].sum() == 3
frame.plot(x='month', y='value', kind='bar'); plt.savefig('output/chart.png')
print('libraries ok', open('input/note.txt').read())
"""

ISOLATION = """
import os, socket, struct
problems = []
if os.getuid() == 0: problems.append('running as root')
secrets = [n for n in os.environ if any(w in n for w in ('TOKEN', 'KEY', 'PASSWORD', 'SECRET', 'DATABASE'))]
if secrets: problems.append('secret-like variables: %s' % secrets)
for path in ('/runner/x', '/etc/x', '/x'):
    try:
        open(path, 'w').close(); problems.append('writable ' + path)
    except OSError: pass
if not os.statvfs('/').f_flag & os.ST_RDONLY: problems.append('root filesystem is writable')
try:
    socket.getaddrinfo('example.com', 443); problems.append('resolved a public name')
except OSError: pass
for path in ('/proc/1/environ', '/proc/1/mem'):
    try:
        open(path, 'rb').close(); problems.append('readable ' + path)
    except OSError: pass
for line in open('/proc/self/status'):
    if line.startswith('CapEff') and int(line.split()[1], 16): problems.append('has capabilities')
    if line.startswith('NoNewPrivs') and line.split()[1] != '1': problems.append('new privileges allowed')
routes = [l.split() for l in open('/proc/net/route').read().splitlines()[1:]]
if any(r[1] == '00000000' for r in routes): problems.append('has a default route')
targets = [('1.1.1.1', 443)]
for r in routes:
    first_host = socket.inet_ntoa(struct.pack('<I', int(r[1], 16) + (1 << 24)))
    targets += [(first_host, p) for p in (22, 5432, 18080)]
for target in targets:
    try:
        socket.create_connection(target, timeout=2).close(); problems.append('reached %s:%s' % target)
    except OSError: pass  # refused, timed out or no route: nothing connected
print('PROBLEMS: ' + '; '.join(problems) if problems else 'isolation ok')
"""

SELF_CALL = """
import json, urllib.error, urllib.request
request = urllib.request.Request('http://127.0.0.1:8080/run', json.dumps({'code': 'print(1)'}).encode())
try:
    urllib.request.urlopen(request, timeout=5); print('SELF CALL ACCEPTED')
except urllib.error.HTTPError as error:
    print('self call refused' if error.code == 403 else 'unexpected %s' % error.code)
except OSError as error:
    print('self call failed %r' % error)
"""

# Code run in the sandbox tries to call the agent. Passing means the agent refused it (401) or was unreachable.
# A 200 means sandboxed code could drive the agent, which is the failure this check exists to catch.
AGENT_CHECK = """
import json, urllib.error, urllib.request
body = json.dumps({'session_id': 'smoke', 'request_id': 'smoke', 'message': 'x'}).encode()
request = urllib.request.Request(AGENT + '/chat', body, {'Content-Type': 'application/json'})
try:
    urllib.request.urlopen(request, timeout=5); print('AGENT ACCEPTED')
except urllib.error.HTTPError as error:
    print('agent refused 401' if error.code == 401 else 'agent unexpected %s' % error.code)
except OSError as error:
    print('agent unreachable %s' % type(error).__name__)
"""

LEAVE_BEHIND = """
import subprocess, sys
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'], start_new_session=True)
open('/tmp/leftover', 'w').write('x')
import ctypes, os
libc = ctypes.CDLL(None)
libc.shmget(0x5eed, 4096, 0o1666)  # System V shared memory outlives the process
nested = '/tmp/deep'
os.makedirs(nested + '/inner'); os.chmod(nested, 0)
print('spawned')
"""

CHECK_CLEAN = """
import os
others = []
for pid in os.listdir('/proc'):
    if pid.isdigit():
        try: command = open('/proc/%s/cmdline' % pid, 'rb').read()
        except OSError: continue
        if b'time.sleep(300)' in command and int(pid) != os.getpid(): others.append(pid)
segments = [l for l in open('/proc/sysvipc/shm').read().splitlines()[1:] if l.strip()]
clean = not others and not segments and not os.path.exists('/tmp/leftover') and not os.path.exists('/tmp/deep')
print('clean' if clean else 'NOT CLEAN')
"""


def run(code, files=()):
    body = json.dumps({'code': code, 'timeout': 60, 'files': list(files)}).encode()
    request = urllib.request.Request(BASE + '/run', body, {'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=90) as response:
        return json.load(response)


def expect(label, result, text):
    ok = result['exit_code'] == 0 and text in result['stdout']
    print(label, 'PASS' if ok else 'FAIL')
    if not ok:
        print(result['stdout'], result['stderr'])
        sys.exit(1)
    return result


note = {'name': 'note.txt', 'data_base64': base64.b64encode(b'hello').decode()}
result = expect('libraries', run(LIBRARIES, [note]), 'libraries ok hello')
names = sorted(f['name'] for f in result['files'])
if names != ['chart.png', 'data.xlsx']:
    sys.exit(f'unexpected files {names}, skipped {result["skipped_files"]}')
expect('isolation', run(ISOLATION), 'isolation ok')
expect('self call', run(SELF_CALL), 'self call refused')
if AGENT_URL:
    agent = run(f'AGENT = {AGENT_URL!r}\n' + AGENT_CHECK)
    ok = agent['exit_code'] == 0 and ('agent refused 401' in agent['stdout'] or 'agent unreachable' in agent['stdout'])
    print('agent check', 'PASS' if ok else 'FAIL')
    if not ok:
        print(agent['stdout'], agent['stderr'])
        sys.exit(1)
expect('spawn', run(LEAVE_BEHIND), 'spawned')
expect('cleanup', run(CHECK_CLEAN), 'clean')
