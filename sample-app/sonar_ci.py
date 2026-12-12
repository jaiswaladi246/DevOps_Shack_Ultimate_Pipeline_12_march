"""Bounded, build-specific SonarQube checks for the trusted local agent."""
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import time
from urllib.parse import urlencode
import xml.etree.ElementTree as ET

OUT = Path('reports')
PROBE = os.getenv('PROBE', 'normal')
PROJECT = 'devops-shack-flask' + ('-fixture' if PROBE == 'gate' else '')
HOST = 'http://127.0.0.1:19000'


def token():
    name = 'fixture' if PROBE in ('gate', 'badToken') else 'analysis'
    return (Path(os.environ['SHACK_CREDENTIALS']) / name).read_text().strip()


def write(name, data):
    (OUT / name).write_text(json.dumps(data, indent=2))


def api(path, **query):
    conn = http.client.HTTPConnection('127.0.0.1', 19000, timeout=10)
    try:
        conn.request('GET', '/api/' + path + '?' + urlencode(query),
                     headers={'Authorization': 'Bearer ' + token()})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f'{path} HTTP {response.status}')
        return json.load(response)
    finally:
        conn.close()


def analysis():
    report = OUT / ('absent.xml' if PROBE == 'missingCoverage' else 'coverage.xml')
    if not report.is_file() or ET.parse(report).getroot().tag != 'coverage':
        raise RuntimeError('Missing or invalid coverage report')
    revision = os.environ['SHACK_REVISION']
    task = Path('.scannerwork/report-task.txt')
    if task.exists():
        raise RuntimeError('Stale scanner metadata')
    args = ['sonar-scanner', '-Dsonar.host.url=' + HOST, '-Dsonar.projectKey=' + PROJECT,
            '-Dsonar.scm.revision=' + revision, '-Dsonar.scanner.skipJreProvisioning=true',
            '-Dsonar.buildString=jenkins-' + os.environ['BUILD_NUMBER']]
    if PROBE == 'badConfig':
        args.append('-Dsonar.sources=absent-source-directory')
    if PROBE == 'unavailable':
        # Reserve a closed loopback port. No real credential leaves the agent.
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1', 0))
            args[1] = '-Dsonar.host.url=http://127.0.0.1:' + str(reserved.getsockname()[1])
            scan(args, '')
    else:
        scan(args, token())
    data = dict(line.split('=', 1) for line in task.read_text().splitlines() if '=' in line)
    if data['projectKey'] != PROJECT or data['serverUrl'] != HOST or not data['ceTaskId']:
        raise RuntimeError('Unexpected scanner target')
    write('sonar-task.json', dict(task=data['ceTaskId'], project=PROJECT, revision=revision,
                                  build=os.environ['BUILD_NUMBER']))


def scan(args, secret):
    result = subprocess.run(args, env=dict(os.environ, SONAR_TOKEN=secret),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, timeout=300)
    log = result.stdout.replace(secret, '[redacted]') if secret else result.stdout
    safe = [line for line in log.splitlines()
            if any(k in line for k in ('ERROR', 'WARN', 'coverage', 'indexed', 'Scanner CLI'))
            and not any(k in line.lower() for k in ('token', 'password', 'authorization'))]
    (OUT / 'scanner.txt').write_text('\n'.join(safe))
    if result.returncode:
        raise RuntimeError('Scanner failed, see scanner.txt')


def quality():
    meta = json.loads((OUT / 'sonar-task.json').read_text())
    deadline = time.monotonic() + (0.1 if PROBE == 'timeout' else 180)
    while True:
        time.sleep(1)
        if time.monotonic() >= deadline:
            raise RuntimeError('Quality Gate deadline expired')
        task = api('ce/task', id=meta['task'])['task']
        if task['id'] != meta['task'] or task['componentKey'] != PROJECT:
            raise RuntimeError('Analysis task mismatch')
        if task['status'] not in ('PENDING', 'IN_PROGRESS'):
            break
    if task['status'] != 'SUCCESS':
        raise RuntimeError('Analysis ' + task['status'])
    status = api('qualitygates/project_status', analysisId=task['analysisId'])['projectStatus']
    write('sonar-gate.json', dict(analysis=task['analysisId'], status=status))
    if time.monotonic() >= deadline or status['status'] != 'OK' or not status.get('conditions'):
        raise RuntimeError('Quality Gate incomplete or rejected')
