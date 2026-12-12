"""Local ARM64 Jenkins gates. Run from sample-app in a clean checkout."""
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

OUT = Path('reports')
OUT.mkdir(exist_ok=True)
PROBE = os.environ.get('PROBE', 'normal')
BUILD = os.environ['BUILD_NUMBER']
REV = os.environ['SHACK_REVISION']
BASE = 'python:3.11-alpine@sha256:da9a76d02c65b0c36a747267b4fb1947b7809e36fb777451979671f624980db2'
TAG = f'local/devops-shack-flask:ci-{REV}-{BUILD}'
NAME = f'shack4-{REV[:12]}-{BUILD}'
OWNER = f'org.devopsshack.ci={REV}-{BUILD}'


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(*args, **opts):
    return subprocess.check_output(args, text=True, timeout=480, **opts).strip()


def save(name, obj):
    (OUT / name).write_text(json.dumps(obj, indent=2, sort_keys=True) + '\n')


def load(name):
    return json.loads((OUT / name).read_text())


def checkout():
    branch = 'fatima-devops'
    require(run('git', 'rev-parse', 'HEAD') == REV ==
            run('git', 'rev-parse', 'origin/' + branch), 'SCM mismatch')
    tree = run('git', 'rev-parse', 'HEAD^{tree}')
    require(tree == os.environ['SHACK_TREE'], 'Tree mismatch')
    require(not run('git', 'status', '--porcelain'), 'Dirty checkout')
    files = run('git', 'ls-files').splitlines()
    required = {'app.py', 'Dockerfile', 'requirements.txt', 'requirements.lock',
                'requirements-test.txt', '.coveragerc', '.dockerignore',
                'Jenkinsfile', 'ci.py', 'sonar_ci.py', 'sonar-project.properties', 'tests/test_app.py'}
    require(required.issubset(files), 'Missing application inputs')
    hashes = {f: hashlib.sha256(Path(f).read_bytes()).hexdigest() for f in files}
    save('source.json', dict(branch=branch, revision=REV, tree=tree, files=hashes,
                             build=BUILD, probe=PROBE, agent=os.environ['NODE_NAME'],
                             workspace=os.getcwd()))
    print(branch, REV, tree)


def environment():
    require(platform.machine() == 'arm64', 'Expected Apple Silicon')
    require(run('docker', 'context', 'show') == 'desktop-linux', 'Wrong Docker context')
    require(run('docker', 'version', '--format', '{{.Server.Arch}}') == 'arm64', 'Engine architecture')
    require(Path('Dockerfile').read_text().splitlines()[0] == 'FROM ' + BASE, 'Unexpected base')
    commands = ['git --version', 'java -version', 'docker context show', 'docker version',
                'docker buildx version', 'docker compose version', 'trivy --version',
                'python3 -V', 'uname -m', 'sysctl hw.logicalcpu hw.memsize', 'df -h .']
    values = {c: run(*c.split(), stderr=subprocess.STDOUT) for c in commands}
    values['docker_limits'] = run('docker', 'info', '--format', '{{.NCPU}} {{.MemTotal}}')
    require(shutil.disk_usage('.').free > 1024**3, 'Insufficient disk space')
    save('environment.json', values)


def dependencies():
    require(not run('docker', 'image', 'ls', '-q', TAG + '-tests'), 'Test image already exists')
    # Cache dependencies separately. The production build never sees this context.
    with tempfile.TemporaryDirectory() as tmp:
        ctx = Path(tmp)
        for f in ['requirements.lock', 'requirements-test.txt']:
            shutil.copyfile(f, ctx / f)
        (ctx / 'Dockerfile').write_text(f'''FROM {BASE}
WORKDIR /tests
COPY requirements* ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock && \\
    pip install --no-cache-dir -r requirements-test.txt && pip check
COPY . .
USER 10001:10001
''')
        for f in ['app.py', '.coveragerc']:
            shutil.copyfile(f, ctx / f)
        shutil.copytree('tests', ctx / 'tests')
        (ctx / 'Dockerfile').chmod(0o644)
        target = ctx / 'tests/test_app.py'
        if PROBE == 'assertion':
            with target.open('a') as f:
                f.write('\n\ndef test_probe():\n    assert False\n')
        if PROBE == 'coverage':
            target.write_text('def test_import():\n    from app import app\n    assert app\n')
        if PROBE == 'empty':
            target.write_text('')
        for path in ctx.rglob('*'):
            path.chmod(0o755 if path.is_dir() else 0o644)
        docker_build(tmp, 'tests', ['--tag', TAG + '-tests'])


def tests():
    cid = run('docker', 'create', '--name', NAME + '-tests', '--label', OWNER,
              '--network', 'none', '--cap-drop=ALL', '--security-opt=no-new-privileges',
              '--memory=256m', '--cpus=1', TAG + '-tests', 'sh', '-ec', '''
        mkdir /tmp/results
        python -c 'import platform,sys; assert sys.version_info[:2]==(3,11) and platform.machine()=="aarch64"'
        python -V
        pip check
        pip freeze > /tmp/results/test-packages.txt
        export COVERAGE_FILE=/tmp/results/.coverage
        python -m pytest tests -p no:cacheprovider -v --junitxml=/tmp/results/junit.xml \\
          --cov --cov-fail-under=90 --cov-report=term-missing \\
          --cov-report=xml:/tmp/results/coverage.xml --cov-report=html:/tmp/results/htmlcov
        ''')
    try:
        with (OUT / 'pytest.txt').open('w') as log:
            subprocess.run(['docker', 'start', '-a', cid], stdout=log, stderr=subprocess.STDOUT,
                           timeout=150, check=False)
        run('docker', 'cp', cid + ':/tmp/results/.', str(OUT))
        for generated in ['htmlcov/.gitignore', '.coverage']:
            (OUT / generated).unlink(missing_ok=True)
        print((OUT / 'pytest.txt').read_text()[-1600:])
        rc = run('docker', 'inspect', '--format', '{{.State.ExitCode}}', cid)
        require(rc == '0', 'pytest exit ' + rc)
        suite = ET.parse(OUT / 'junit.xml').find('testsuite')
        require(len(suite.findall('testcase')) == 13 and all(suite.get(k) == '0'
                for k in ('errors', 'skipped', 'failures')), 'Test discovery or outcome')
        cov = ET.parse(OUT / 'coverage.xml').getroot()
        metrics = [int(cov.get(k)) for k in ('lines-covered', 'lines-valid',
                                             'branches-covered', 'branches-valid')]
        save('coverage.json', metrics)
        require([x.get('filename') for x in cov.iter('class')] == ['app.py'], 'Coverage scope')
        require(metrics == [7, 7, 2, 2], 'Coverage regression from qualified 100% baseline')
    finally:
        run('docker', 'rm', '-f', cid)


def docker_build(context, role, args):
    with (OUT / (role + '-build.log')).open('w') as log:
        subprocess.run(['docker', 'build', '--platform', 'linux/arm64', '--progress=plain',
                        *args, context], stdout=log, stderr=subprocess.STDOUT, timeout=480, check=True)


def build():
    require(not run('docker', 'image', 'ls', '-q', TAG), 'Build tag already exists')
    docker_build('.', 'production', ['-t', TAG, '--label', 'org.opencontainers.image.revision=' + REV,
                                   '--label', 'org.devopsshack.build=' + BUILD])
    image = json.loads(run('docker', 'image', 'inspect', TAG))[0]
    config = image['Config']
    iid = image['Id']
    require(config['User'] == '10001:10001' and image['Architecture'] == 'arm64'
            and image['Os'] == 'linux' and config['Cmd'][0] == 'gunicorn', 'Image configuration')
    base = json.loads(run('docker', 'image', 'inspect', BASE))[0]['RootFS']['Layers']
    require(base and image['RootFS']['Layers'][:len(base)] == base, 'Incorrect base layers')
    installed = run('docker', 'run', '--rm', '--network', 'none', iid, 'python', '-c',
                    'import importlib.metadata as m; print(*sorted(x.name+"=="+x.version for x in m.distributions()),sep=chr(10))')
    pins = {s.split()[0].lower() for s in Path('requirements.lock').read_text().splitlines() if '==' in s}
    require(set(installed.lower().splitlines()) == pins, 'Production dependencies drifted')
    save('image.json', dict(id=iid, tag=TAG, base=BASE, size=image['Size'], user=config['User'],
                            arch=image['Architecture'], layers=image['RootFS']['Layers'],
                            command=config['Cmd'], packages=installed.splitlines()))
    print(TAG, iid)


def runtime():
    iid = load('image.json')['id']
    cid = run('docker', 'run', '-d', '--name', NAME, '--label', OWNER, '--read-only',
              '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777', '--cap-drop=ALL',
              '--security-opt=no-new-privileges:true', '--memory=128m', '--cpus=0.5',
              '-p', '127.0.0.1::8080', iid)
    state = {'id': iid}
    try:
        binding = run('docker', 'port', cid, '8080/tcp')
        require(re.fullmatch(r'127\.0\.0\.1:\d+', binding), 'Non-loopback binding')
        state['binding'] = binding
        port = int(binding.split(':')[1])
        expected = dict(app='devops-demo', status='ok', message='Hello from the DevOps pipeline!')

        def check(path='/', method='GET', code=200):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.request(method, path)
                response = conn.getresponse()
                data = response.read()
                require(response.status == code, 'Unexpected HTTP status')
                if code == 200:
                    require(response.getheader('Content-Type').startswith('application/json')
                            and json.loads(data) == expected, 'Unexpected application JSON')
                return response.status
            finally:
                conn.close()

        for attempt in range(100):
            try:
                state['home'] = check()
                break
            except (OSError, http.client.HTTPException):
                time.sleep(0.2)
        require('home' in state, 'Startup timeout')
        cfg = json.loads(run('docker', 'inspect', cid))[0]['HostConfig']
        state['limits'] = {k: cfg[k] for k in ['ReadonlyRootfs', 'Tmpfs', 'CapDrop',
                                               'SecurityOpt', 'Memory', 'NanoCpus']}
        require(cfg['ReadonlyRootfs'] and cfg['CapDrop'] == ['ALL']
                and 'no-new-privileges:true' in cfg['SecurityOpt'], 'Missing confinement')
        state['process'] = run('docker', 'exec', cid, 'sh', '-ec', '''
            test "$(id -u):$(id -g)" = 10001:10001
            test ! -w /app
            touch /tmp/check
            grep -E "^CapEff:[[:space:]]+0+$" /proc/1/status
            grep -E "^NoNewPrivs:[[:space:]]+1$" /proc/1/status
            id
        ''')
        if PROBE == 'response':
            expected['status'] = 'deliberately-wrong'
        state['missing'] = check('/missing', code=404)
        state['post'] = check(method='POST', code=405)
        state['repeat'] = [check() for _ in range(5)]
        with ThreadPoolExecutor(8) as pool:
            state['concurrent'] = list(pool.map(check, ['/'] * 40))
        state['usage'] = run('docker', 'stats', '--no-stream', '--format',
                             '{{.MemUsage}} {{.CPUPerc}}', cid)
    finally:
        try:
            run('docker', 'stop', '-t', '15', cid)
            state['exit'] = run('docker', 'inspect', '--format', '{{.State.ExitCode}}', cid)
            logs = run('docker', 'logs', '--tail', '90', cid, stderr=subprocess.STDOUT)
            (OUT / 'gunicorn.log').write_text(logs)
            save('runtime.json', state)
            require(state['exit'] == '0' and 'Handling signal: term' in logs
                    and 'Shutting down: Master' in logs and '[ERROR]' not in logs, 'SIGTERM or logs')
        finally:
            run('docker', 'rm', '-f', cid)


def policy(results):
    counts = Counter(v['Severity'] for r in results for v in r.get('Vulnerabilities', []))
    totals = {k: counts[k] for k in ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'UNKNOWN')}
    print(totals)
    require(not (counts['HIGH'] or counts['CRITICAL']), 'Security threshold exceeded')
    return totals


def security():
    image = load('image.json')
    iid = image['id']
    require(run('docker', 'image', 'inspect', TAG, '--format', '{{.Id}}') == iid, 'Tag changed')
    (OUT / 'trivy-version.txt').write_text(run('trivy', '--version'))
    run('trivy', 'image', '--quiet', '--image-src', 'docker', '--offline-scan', '--skip-db-update',
        '--skip-java-db-update', '--scanners', 'vuln', '--list-all-pkgs', '--format', 'json',
        '-o', 'reports/trivy.json', TAG)
    report = load('trivy.json')
    require(report['Metadata']['ImageID'] == iid, 'Trivy image mismatch')
    run('trivy', 'convert', '--scanners', 'vuln', '--format', 'table',
        '--output', 'reports/trivy.txt', 'reports/trivy.json')
    results = report['Results']
    require({'alpine', 'python-pkg'} <= {r['Type'] for r in results if r.get('Packages')},
            'Missing vulnerability coverage')
    counts = Counter(v['Severity'] for r in results for v in r.get('Vulnerabilities', []))
    save('severity.json', {k: counts[k] for k in ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'UNKNOWN')})
    policy(results)
    if PROBE == 'security':
        save('synthetic.json', [{'Vulnerabilities': [{'Severity': 'HIGH', 'VulnerabilityID': 'FIXTURE'}]}])
        policy(load('synthetic.json'))


def sbom():
    iid = load('image.json')['id']
    for fmt, name in [('spdx-json', 'spdx.json'), ('cyclonedx', 'cyclonedx.json')]:
        run('trivy', 'convert', '--scanners', 'vuln', '--format', fmt, '--output', 'reports/' + name, 'reports/trivy.json')
    for name in ['spdx.json', 'cyclonedx.json']:
        doc = load(name)
        require(iid in str(doc) and TAG in str(doc) and
                len(doc.get('packages', doc.get('components', []))) > 0, 'SBOM image mismatch')


def verify():
    files = ['sonar-task.json', 'sonar-gate.json', 'source.json', 'environment.json', 'junit.xml', 'coverage.xml', 'htmlcov/index.html',
             'coverage.json', 'image.json', 'runtime.json', 'trivy.json', 'trivy.txt', 'severity.json',
             'spdx.json', 'cyclonedx.json', 'trivy-version.txt']
    if PROBE == 'report':
        files.append('deliberately-missing.xml')
    for name in files:
        require((OUT / name).is_file() and (OUT / name).stat().st_size, 'Missing report ' + name)
    require(PROBE == 'normal', 'Probe unexpectedly reached the end')


if __name__ == '__main__':
    stage = sys.argv[1]
    start = time.time()
    result = 'FAIL'
    try:
        from sonar_ci import analysis, quality
        gates = (checkout, environment, dependencies, tests, analysis, quality,
                 build, runtime, security, sbom, verify)
        next(gate for gate in gates if gate.__name__ == stage)()
        result = 'PASS'
    finally:
        save('gate-' + stage + '.json', dict(result=result, seconds=round(time.time() - start, 3)))
