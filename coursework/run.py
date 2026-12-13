import argparse
import csv
import io
import json
import os
from pathlib import Path
import platform
import re
import subprocess as sp
import tempfile
import time
from urllib.request import build_opener, ProxyHandler
import secrets
from datetime import datetime

ROOT = Path(__file__).resolve().parents[1]
BASE = '3453be6'
OPT = '8e89aa1'
DB_IMAGE = 'postgres:16-alpine@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d'
PROXY_IMAGE = 'nginx:alpine@sha256:15306c4d74667b1bc983f3683fd35331b2eceb1325c860df6905b568b3a0ebbb'
S3_IMAGE = 'pgsty/silo:RELEASE.2026-11-12T00-00-00Z'
IMAGE = 'oksp-coursework-runtime'
OPEN = build_opener(ProxyHandler({})).open


def nginx_config(aliases):
    servers = ''.join(f'    server {name}:8000;\n' for name in aliases)
    return '''upstream library {
    zone library 64k;
''' + servers + '''    keepalive 32;
}
server {
    listen 8080;
    location / {
        proxy_pass http://library;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_next_upstream off;
        add_header X-Backend $upstream_addr always;
    }
}
'''


def call(*cmd, **kwargs):
    return sp.check_output(cmd, cwd=ROOT, **kwargs).decode().strip()


def wait(fn):
    for _ in range(120):
        try:
            return fn()
        except (OSError, sp.CalledProcessError):
            time.sleep(.5)
    return fn()


def http(url, route):
    with OPEN(url + route, timeout=5) as response:
        return json.load(response), response.headers.get('X-Backend')


def archive(rev, path):
    import tarfile
    data = sp.check_output(['git', 'archive', rev], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(path, filter='data')


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--seconds', type=int, default=20)
    p.add_argument('--rounds', type=int, choices=(1, 2), default=2)
    p.add_argument('--rates', nargs='+', type=int, default=[16, 96])
    p.add_argument('--s3-tests', action='store_true')
    args = p.parse_args()
    if args.seconds < 2 or any(r < 1 for r in args.rates) or len(set(args.rates)) != len(args.rates):
        p.error('Positive unique rates and at least 2 seconds required')
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    token = 'oksp-' + secrets.token_hex(4)
    launched = []
    password = secrets.token_hex(16)
    db_env = ['-e', f'DATABASE_URL=postgresql://library:{password}@db/library']
    k6env = {k: v for k, v in os.environ.items() if not k.lower().endswith('_proxy')}
    k6env['NO_PROXY'] = '*'

    def launch(alias, *opts):
        name = f'{token}-{alias}'
        call('docker', 'run', '-d', '--name', name, '--network', token, '--network-alias', alias, *opts)
        launched.append(name)
        return name

    def remove(name):
        call('docker', 'rm', '-fv', name)
        launched.remove(name)

    def disposable(src, *argv, extra=()):
        return call('docker', 'run', '--rm', '--network', token, *db_env, '-v', f'{src}:/app:ro', *extra, IMAGE, *argv)

    with tempfile.TemporaryDirectory() as td:
        temp = Path(td)
        old, new = temp/'old', temp/'new'
        archive(BASE, old)
        archive(OPT, new)
        sql = lambda text: call('docker', 'exec', db, 'psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-U', 'library', '-d', 'library', '-c', text)
        call('docker', 'network', 'create', token)
        try:
            db = launch('db', '--cpus', '2', '-e', f'POSTGRES_PASSWORD={password}', '-e', 'POSTGRES_USER=library', '-e', 'POSTGRES_DB=library', '-v', f'{new}/database/schema.sql:/docker-entrypoint-initdb.d/01.sql:ro', '-v', f'{new}/database/media.sql:/docker-entrypoint-initdb.d/02.sql:ro', DB_IMAGE)
            wait(lambda: call('docker', 'exec', db, 'pg_isready', '-h', '127.0.0.1', '-U', 'library', '-d', 'library', stderr=sp.DEVNULL))
            test_env = []
            if args.s3_tests:
                s3_key, s3_secret = secrets.token_hex(10), secrets.token_hex(16)
                launch('store', '-e', f'MINIO_ROOT_USER={s3_key}', '-e', f'MINIO_ROOT_PASSWORD={s3_secret}', S3_IMAGE, 'server', '/data')
                values = {'MEDIA_ENABLED': '1', 'S3_ENDPOINT_URL': 'http://store:9000', 'S3_BUCKET': 'coursework-tests', 'AWS_DEFAULT_REGION': 'us-east-1', 'AWS_ACCESS_KEY_ID': s3_key, 'AWS_SECRET_ACCESS_KEY': s3_secret, 'AWS_EC2_METADATA_DISABLED': 'true'}
                test_env = [item for k, v in values.items() for item in ('-e', f'{k}={v}')]
                bootstrap = "from backend.media import s3_client, bucket_name; s3_client().create_bucket(Bucket=bucket_name())"
                wait(lambda: disposable(new, 'python', '-c', bootstrap, extra=test_env))
            else:
                test_env = ['-e', 'MEDIA_ENABLED=0']
            (out/'tests.txt').write_text(disposable(new, 'python', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'tests', extra=test_env) + '\n')
            (out/'seed.txt').write_text(disposable(new, 'python', 'database/fill_db.py', '--size', 'working') + '\n')
            sql('ANALYZE;')
            counts = {table: int(sql(f'SELECT count(*) FROM oleg_gusev.{table}')) for table in ('readers', 'books', 'copies', 'checkouts')}
            assert list(counts.values()) == [3000, 10000, 30000, 50000], counts
            expected_counts = [int(x) for x in sql('SELECT count(*), count(*) FILTER (WHERE due_date < CURRENT_DATE) FROM oleg_gusev.checkouts WHERE return_date IS NULL;').split('|')]
            metadata = dict(started=datetime.now().astimezone().isoformat(), host=platform.platform(), cpu_count=os.cpu_count(), cpu_model=next((x.split(':',1)[1].strip() for x in Path('/proc/cpuinfo').read_text().splitlines() if x.startswith('model name')), 'unknown'), seconds=args.seconds, rounds=args.rounds, rates=args.rates, dataset=counts, database_date=sql('SELECT CURRENT_DATE'), docker=call('docker','version','--format','{{.Server.Version}}'), postgres=sql('SHOW server_version'), nginx_image=PROXY_IMAGE, db_image=DB_IMAGE, python=disposable(new, 'python','--version'), requirements=disposable(new, 'pip','freeze').splitlines(), k6=call('k6','version'), api_cpus=.5, db_cpus=2, proxy_cpus=1, baseline=call('git','rev-parse',BASE), optimized=call('git','rev-parse',OPT))
            (out/'stand.json').write_text(json.dumps(metadata, indent=2, ensure_ascii=False)+'\n')
            modes = [('before1',old,1),('after1',new,1),('after2',new,2)]
            reference = None
            rows = []
            for round_idx in range(1, args.rounds+1):
                for label, src, replicas in (modes if round_idx == 1 else reversed(modes)):
                    api = []
                    for i in range(1, replicas+1):
                        api.append(launch(f'api{i}', '--cpus', '.5', *db_env, '-e', 'MEDIA_ENABLED=0', '-v', f'{src}:/app:ro', '--log-driver', 'none', IMAGE, 'uvicorn','backend.main:app','--host','0.0.0.0','--port','8000','--workers','1','--no-access-log'))
                    conf = temp/'library.conf'
                    conf.write_text(nginx_config([f'api{i+1}' for i in range(replicas)]))
                    proxy = launch('proxy','--cpus','1','-p','127.0.0.1::8080','-e','NGINX_ENTRYPOINT_QUIET_LOGS=1','--log-driver','none','-v',f'{conf}:/etc/nginx/conf.d/default.conf:ro',PROXY_IMAGE)
                    port = call('docker','port',proxy,'8080/tcp').rsplit(':',1)[1]
                    url = f'http://127.0.0.1:{port}'
                    ips = [call('docker','inspect','--format','{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}',name)+':8000' for name in api]
                    wait(lambda: http(url,'/api/books?size=5'))
                    for rate in (args.rates if round_idx == 1 else reversed(args.rates)):
                        observed = []
                        for _ in range(12):
                            data, backend = http(url,'/api/summary')
                            if reference is None:
                                reference = data
                            assert data == reference and [data['copies_on_hand'],data['copies_overdue']] == expected_counts and len(data['popular_books']) == 5, data
                            observed.append(backend)
                        assert sorted(set(observed)) == sorted(ips), observed
                        key = f'r{round_idx}-{label}-{rate}'
                        (out/f'{key}-check.json').write_text(json.dumps({'body': reference,'warmup_backends': observed}, ensure_ascii=False, indent=2)+'\n')
                        names = [db,*api,proxy]
                        def cpu():
                            return {n.rsplit('-',1)[1]: {k:int(v) for k,v in (line.split() for line in call('docker','exec',n,'cat','/sys/fs/cgroup/cpu.stat').splitlines())} for n in names}
                        start_cpu = cpu()
                        output = out/f'{key}.json'
                        env = dict(k6env, BASE_URL=url, RATE=str(rate), DURATION=f'{args.seconds}s', API1=ips[0], API2=ips[1] if replicas == 2 else '-')
                        env['K6_NO_USAGE_REPORT'] = 'true'
                        with (out/f'{key}.log').open('w') as log:
                            sp.run(['k6','run','--quiet','--summary-export',str(output),str(ROOT/'coursework/summary.js')], env=env, cwd=ROOT, stdout=log, stderr=sp.STDOUT, check=True)
                        end_cpu = cpu()
                        delta = {n:{k:end_cpu[n][k]-start_cpu[n][k] for k in ('usage_usec','nr_periods','nr_throttled')} for n in start_cpu}
                        (out/f'{key}-cpu.json').write_text(json.dumps(delta,indent=2)+'\n')
                        m = json.loads(output.read_text())['metrics']
                        n = int(m['http_reqs']['count'])
                        okay1, okay2 = (int(m[k]['count']) for k in ('api1_ok','api2_ok'))
                        bad = int(m['unexpected_response']['count'])
                        drops = int(m.get('dropped_iterations', {}).get('count', 0))
                        assert okay1 + okay2 + bad == n
                        assert abs(n + drops - rate * args.seconds) <= 1, (n,drops)
                        if replicas == 2:
                            assert okay1 > 0 and okay2 > 0
                        t = m['http_req_duration']
                        row = dict(round=round_idx,mode=label,target=rate,actual=m['http_reqs']['rate'],p50_ms=t['med'],p95_ms=t['p(95)'],max_ms=t['max'],errors=bad,drops=drops,requests=n,api1=okay1,api2=okay2,passed=t['p(95)']<500 and bad/n<.01 and drops==0 and n>=rate*args.seconds-1)
                        rows.append(row)
                        with (out/'results.csv').open('w',newline='') as stream:
                            writer = csv.DictWriter(stream, row.keys()); writer.writeheader(); writer.writerows(rows)
                        print(row, flush=True)
                    for name in [proxy,*api]:
                        remove(name)
            assert len(rows) == args.rounds*len(args.rates)*len(modes)
        finally:
            for n in reversed(launched):
                sp.run(['docker','rm','-fv',n],check=False,stdout=sp.DEVNULL)
            call('docker','network','rm',token)


if __name__ == '__main__':
    main()
