"""Persistent, owned manual workspace. Never uses the ordinary business configuration.
Usage from any directory: project/.venv/Scripts/python.exe <this file> run
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from time import monotonic,sleep
from uuid import uuid4
ROOT=Path(__file__).resolve().parents[1]
PYTHON=ROOT/'.venv/Scripts/python.exe'
sys.path.insert(0,str(ROOT))
WORKSPACE=ROOT/'.local/daily-workspace'
PASSWORD = os.environ["ORDERFLOW_DEMO_PASSWORD"]
DEFAULT_PORTS={'api':18800,'frontend':15173,'mcp':18801,'mysql':13306,'redis':16379,'qdrant':16333}


def read_json(path):return json.loads(path.read_text(encoding='utf-8'))
def write_json(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix('.tmp');temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8');temporary.replace(path)


def owned_config(*,create=False,ports=None):
    path=WORKSPACE/'owner.json'
    if not path.exists():
        if not create:raise RuntimeError('工作区尚未初始化，请运行 run')
        if WORKSPACE.exists() and any(WORKSPACE.iterdir()):raise RuntimeError('工作区目录已有未知内容，拒绝接管')
        WORKSPACE.mkdir(parents=True,exist_ok=True)
        suffix=uuid4().hex[:12]
        config={'schema':1,'owner':str(uuid4()),'root':str(ROOT),'database':'orderflow_l45_'+suffix,
            'collection':'orderflow_demo_'+suffix,'suffix':suffix,'ports':ports or DEFAULT_PORTS}
        write_json(path,config)
        from integrations.accio.credentials import _crypt
        payload={key:secrets.token_urlsafe(48) for key in ['mysql_root','mysql_password','jwt','mcp']}
        (WORKSPACE/'secrets.dpapi').write_bytes(_crypt(json.dumps(payload).encode(),True))
    config=read_json(path)
    if config['root']!=str(ROOT) or config['schema']!=1:raise RuntimeError('工作区归属不匹配')
    if ports and config['ports']!=ports:raise RuntimeError('已存在工作区端口不同；使用原端口，勿接管其他服务')
    return config


def checkpoint_metadata(config, *, create=False):
    """Identity and DPAPI secret for this workspace's own persistent checkpointer."""
    path=WORKSPACE/'checkpoint.json';secret_path=WORKSPACE/'checkpoint.dpapi'
    if not path.exists():
        if not create:return None
        if secret_path.exists():raise RuntimeError('检查点配置不完整，拒绝接管')
        from scripts.run_l40_review_acceptance import docker
        name='orderflow-daily-'+config['suffix']+'-checkpoint'
        if docker('container','inspect',name,check=False).returncode==0 or docker('volume','inspect',name+'-data',check=False).returncode==0:
            raise RuntimeError('发现无配置的检查点资源，拒绝接管')
        with socket.socket() as probe:
            probe.bind(('127.0.0.1',0));port=probe.getsockname()[1]
        from integrations.accio.credentials import _crypt
        payload={'password':secrets.token_urlsafe(48)}
        secret_path.write_bytes(_crypt(json.dumps(payload).encode(),True))
        metadata={'schema':1,'owner':config['owner'],'port':port,'dbname':'orderflow_checkpoint_'+config['suffix'],
                  'user':'orderflow_checkpoint','legacy_max_proposal_id':None}
        write_json(path,metadata)
    metadata=read_json(path)
    if (metadata.get('schema')!=1 or metadata.get('owner')!=config['owner'] or not secret_path.exists()
        or type(metadata.get('port')) is not int or not 1024<=metadata['port']<=65535
        or metadata.get('dbname')!='orderflow_checkpoint_'+config['suffix'] or metadata.get('user')!='orderflow_checkpoint'):
        raise RuntimeError('检查点资源归属不匹配')
    return metadata


def workspace_env(config):
    from integrations.accio.credentials import _crypt
    values=json.loads(_crypt((WORKSPACE/'secrets.dpapi').read_bytes(),False))
    ports=config['ports'];broker=f"redis://127.0.0.1:{ports['redis']}"
    env=dict(os.environ,PYTHONIOENCODING='utf-8',LANGSMITH_TRACING='false',ORDERFLOW_OBSERVABILITY_ENABLED='0',
        ORDERFLOW_DB_HOST='127.0.0.1',ORDERFLOW_DB_PORT=str(ports['mysql']),ORDERFLOW_DB_USER='orderflow_demo',
        ORDERFLOW_DB_PASSWORD=values['mysql_password'],ORDERFLOW_DB_NAME=config['database'],
        ORDERFLOW_JWT_SECRET=values['jwt'],ORDERFLOW_MCP_SECRET_KEY=values['mcp'],
        ORDERFLOW_CELERY_BROKER_URL=broker+'/0',ORDERFLOW_CELERY_RESULT_BACKEND=broker+'/1',
        ORDERFLOW_REPORT_QUEUE='daily_reports_'+config['suffix'],ORDERFLOW_TASK_QUEUE='daily_documents_'+config['suffix'],
        ORDERFLOW_REPORT_ROOT=str(WORKSPACE/'reports'),ORDERFLOW_DOCUMENT_ROOT=str(WORKSPACE/'documents'),
        ORDERFLOW_DOCUMENT_RESULT_ROOT=str(WORKSPACE/'parse_results'),ORDERFLOW_RAG_COLLECTION=config['collection'],
        ORDERFLOW_QDRANT_URL=f"http://127.0.0.1:{ports['qdrant']}",ORDERFLOW_MCP_RESOURCE_URL=f"http://127.0.0.1:{ports['mcp']}/mcp",
        ORDERFLOW_L45_API=f"http://127.0.0.1:{ports['api']}",ORDERFLOW_L45_OUTPUT=str(WORKSPACE/'logs'),
        ORDERFLOW_INTERVIEW_DEMO='1',ORDERFLOW_INTERVIEW_FIXTURE='1',ORDERFLOW_DAILY_WORKSPACE_OWNER=config['owner'],
        ORDERFLOW_MODEL_TIMEOUT_SECONDS='30',ORDERFLOW_CORS_ORIGINS=f"http://127.0.0.1:{ports['frontend']}",VITE_API_BASE_URL=f"http://127.0.0.1:{ports['api']}",VITE_DEMO_WORKSPACE='1')
    env['ORDERFLOW_INSTANCE_ID']=config['owner']
    # Never fall back to an inherited course/shared checkpoint for this workspace.
    for key in list(env):
        if key.startswith('ORDERFLOW_CHECKPOINT_'):env.pop(key)
    checkpoint=checkpoint_metadata(config)
    if checkpoint:
        pg_secret=json.loads(_crypt((WORKSPACE/'checkpoint.dpapi').read_bytes(),False))['password']
        env.update(ORDERFLOW_CHECKPOINT_HOST='127.0.0.1',ORDERFLOW_CHECKPOINT_PORT=str(checkpoint['port']),
            ORDERFLOW_CHECKPOINT_DB=checkpoint['dbname'],ORDERFLOW_CHECKPOINT_USER=checkpoint['user'],
            ORDERFLOW_CHECKPOINT_PASSWORD=pg_secret,POSTGRES_USER=checkpoint['user'],
            POSTGRES_DB=checkpoint['dbname'],POSTGRES_PASSWORD=pg_secret)
        if checkpoint.get('legacy_max_proposal_id') is not None:
            env['ORDERFLOW_CHECKPOINT_LEGACY_MAX_PROPOSAL_ID']=str(checkpoint['legacy_max_proposal_id'])
    env.pop('ORDERFLOW_OKKI_PROFILE',None)
    # Generic CRM is unavailable until explicitly configured; never inherit another enterprise.
    for key in list(env):
        if key.startswith('ORDERFLOW_CRM_'):env.pop(key)
    env.update(MYSQL_ROOT_PASSWORD=values['mysql_root'],MYSQL_PASSWORD=values['mysql_password'],MYSQL_DATABASE=config['database'],MYSQL_USER='orderflow_demo')
    return env


@contextmanager
def controller_lock():
    import msvcrt
    WORKSPACE.mkdir(parents=True,exist_ok=True)
    stream=(WORKSPACE/'controller.lock').open('a+b');stream.seek(0)
    if stream.read(1)==b'':stream.write(b'0');stream.flush()
    stream.seek(0)
    try:msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        stream.close();raise RuntimeError('本工作区已有控制进程；请使用 stop，勿重复启动') from None
    try:yield
    finally:stream.seek(0);msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1);stream.close()


def resource_names(config):return {key:'orderflow-daily-'+config['suffix']+'-'+key for key in ['mysql','redis','qdrant','checkpoint']}

def container_specs(config):
    return {'mysql':('mysql:8.0',3306,'/var/lib/mysql'), 'redis':('redis:7-alpine',6379,'/data'), 'qdrant':('qdrant/qdrant:v1.20.0',6333,'/qdrant/storage'), 'checkpoint':('postgres:17-alpine',5432,'/var/lib/postgresql/data')}


def containers(config,env,owned=None):
    from scripts.run_l40_review_acceptance import docker
    names=resource_names(config)
    if owned is None:owned=[]
    for key,(image,target,mount) in container_specs(config).items():
        name=names[key];volume=name+'-data'
        port=checkpoint_metadata(config)['port'] if key=='checkpoint' else config['ports'][key]
        existing=docker('container','inspect',name,check=False)
        if existing.returncode==0:
            item=json.loads(existing.stdout)[0]
            if item['Config'].get('Labels',{}).get('orderflow.owner')!=config['owner'] or item['Config']['Image']!=image:
                raise RuntimeError('容器归属或镜像不匹配：'+name)
            if not any(m['Type']=='volume' and m['Name']==volume and m['Destination']==mount for m in item['Mounts']):raise RuntimeError('卷映射不匹配')
            bindings=item['HostConfig']['PortBindings'].get(str(target)+'/tcp',[])
            if bindings!=[{'HostIp':'127.0.0.1','HostPort':str(port)}]:raise RuntimeError('回环端口不匹配')
            if not item['State']['Running']:docker('start',name)
        else:
            with socket.socket() as sock:
                try:sock.bind(('127.0.0.1',port))
                except OSError:raise RuntimeError('端口被占用，未停止任何进程：'+str(port)) from None
            prior=docker('volume','inspect',volume,check=False)
            if prior.returncode==0:
                if json.loads(prior.stdout)[0].get('Labels',{}).get('orderflow.owner')!=config['owner']:raise RuntimeError('数据卷归属不匹配')
            else:docker('volume','create','--label','orderflow.owner='+config['owner'],volume)
            command=['run','-d','--pull','never','--name',name,'--label','orderflow.owner='+config['owner'],
                '-p',f"127.0.0.1:{port}:{target}",'-v',volume+':'+mount]
            if key=='mysql':
                for var in ['MYSQL_ROOT_PASSWORD','MYSQL_PASSWORD','MYSQL_DATABASE','MYSQL_USER']:command+=['--env',var]
            if key=='checkpoint':
                for var in ['POSTGRES_USER','POSTGRES_PASSWORD','POSTGRES_DB']:command+=['--env',var]
            command+=[image]
            if key=='redis':command+=['redis-server','--appendonly','yes']
            docker(*command,env=env)
        owned.append(name)
    return owned


def wait_storage(env):
    import pymysql,httpx,redis,psycopg
    deadline=monotonic()+80
    while True:
        try:
            with pymysql.connect(host='127.0.0.1',port=int(env['ORDERFLOW_DB_PORT']),user=env['ORDERFLOW_DB_USER'],password=env['ORDERFLOW_DB_PASSWORD'],database=env['ORDERFLOW_DB_NAME'],connect_timeout=2):pass
            assert redis.Redis.from_url(env['ORDERFLOW_CELERY_BROKER_URL'],socket_timeout=2).ping()
            assert httpx.get(env['ORDERFLOW_QDRANT_URL']+'/healthz',timeout=2,trust_env=False).status_code==200
            from scripts.checkpoint_config import checkpoint_config
            with psycopg.connect(**checkpoint_config(env=env)) as connection:
                with connection.cursor() as cursor:
                    cursor.execute('select current_database(), current_user')
                    assert cursor.fetchone()==(env['ORDERFLOW_CHECKPOINT_DB'],env['ORDERFLOW_CHECKPOINT_USER'])
            return
        except (pymysql.MySQLError,httpx.HTTPError,psycopg.Error,redis.RedisError,AssertionError):
            if monotonic()>deadline:raise RuntimeError('工作区存储未就绪（MySQL/Redis/Qdrant/审批检查点）；数据保留') from None
            sleep(.4)


def initialize_checkpoint(config,env):
    """Initialize only the owned database and record pre-existing proposal provenance."""
    import pymysql
    metadata=checkpoint_metadata(config)
    if metadata['legacy_max_proposal_id'] is None:
        with pymysql.connect(host='127.0.0.1',port=int(env['ORDERFLOW_DB_PORT']),user=env['ORDERFLOW_DB_USER'],
                password=env['ORDERFLOW_DB_PASSWORD'],database=env['ORDERFLOW_DB_NAME'],connect_timeout=3) as connection:
            with connection.cursor() as cursor:
                cursor.execute('SELECT COALESCE(MAX(id),0) FROM order_action_proposals')
                legacy_max=cursor.fetchone()[0]
        metadata['legacy_max_proposal_id']=int(legacy_max)
        write_json(WORKSPACE/'checkpoint.json',metadata)
    env['ORDERFLOW_CHECKPOINT_LEGACY_MAX_PROPOSAL_ID']=str(metadata['legacy_max_proposal_id'])
    from scripts.checkpoint_config import checkpoint_config
    from app.checkpoint_runtime import postgres_saver
    with postgres_saver(checkpoint_config(env=env)) as saver:
        saver.setup()
        with saver.conn.cursor() as cursor:
            cursor.execute("SELECT to_regclass('public.checkpoints') IS NOT NULL AS present")
            if not cursor.fetchone()['present']:raise RuntimeError('审批检查点初始化失败')


def run_workspace(args):
    config=owned_config(create=True,ports=args.ports)
    from scripts.run_l45_report_acceptance import stop_owned_process
    from scripts.run_l40_review_acceptance import docker
    processes=[];handles=[];names=[]
    logs=WORKSPACE/'logs';logs.mkdir(exist_ok=True)
    with controller_lock():
        checkpoint_metadata(config,create=True)
        env=workspace_env(config)
        if args.okki_profile:
            from app.okki_connector import read_okki_profile
            profile=read_okki_profile(args.okki_profile)
            if profile.instance_id!=config['owner']:raise RuntimeError('OKKI绑定属于其他实例，拒绝使用')
            env['ORDERFLOW_OKKI_PROFILE']=str(args.okki_profile.resolve())
        if args.acceptance_report:
            from scripts.fixed_demo_model_budget import validate
            validate(args.acceptance_report,config['owner'])
            ledger=args.acceptance_report.resolve()/'MODEL_LEDGER.json'
            if not ledger.is_file():raise RuntimeError('验收模型账本缺失，拒绝启动')
            env['ORDERFLOW_FIXED_ACCEPTANCE_LEDGER']=str(ledger)
        else:env.pop('ORDERFLOW_FIXED_ACCEPTANCE_LEDGER',None)
        env.pop('ORDERFLOW_DAILY_CONTROLLED_MODEL',None)
        (logs/'stop.json').unlink(missing_ok=True)
        try:
            for key in ['api','frontend','mcp']:
                with socket.socket() as sock:
                    try:sock.bind(('127.0.0.1',config['ports'][key]))
                    except OSError:raise RuntimeError('端口被占用，未停止任何进程：'+str(config['ports'][key])) from None
            containers(config,env,names);wait_storage(env)
            with (logs/'initialize.log').open('w',encoding='utf-8') as log:
                result=subprocess.run([str(PYTHON),'-B','-X','utf8','-m','scripts.daily_workspace_seed'],cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT,timeout=180)
            if result.returncode:raise RuntimeError('初始化失败，查看 .local/daily-workspace/logs/initialize.log；没有重置账号')
            initialize_checkpoint(config,env)
            if args.model_mode=='controlled':env['ORDERFLOW_DAILY_CONTROLLED_MODEL']='1'
            if args.verify_model_budget:env['ORDERFLOW_DAILY_VERIFY_BUDGET']='4'
            worker_module='scripts.fixed_demo_budgeted_worker' if args.acceptance_report else 'celery'
            commands=[('mcp',[str(PYTHON),'-B','-m','scripts.interview_demo_mcp']),
                ('api',[str(PYTHON),'-B','-m','scripts.daily_workspace_api']),
                ('worker',[str(PYTHON),'-B','-m',worker_module,'-A','app.celery_app:celery_app','worker','-P','solo','-c','1','-Q',env['ORDERFLOW_REPORT_QUEUE']+','+env['ORDERFLOW_TASK_QUEUE'],'--hostname','daily-'+config['suffix']+'@%h','--loglevel','INFO','--without-gossip','--without-mingle','--without-heartbeat']),
                ('publisher',[str(PYTHON),'-B','-m','scripts.interview_publisher']),
                ('frontend',['node',str(ROOT/'frontend/node_modules/vite/bin/vite.js'),'--host','127.0.0.1','--port',str(config['ports']['frontend']),'--strictPort'])]
            for name,command in commands:
                log=(logs/(name+'.log')).open('a',encoding='utf-8');handles.append(log)
                process=subprocess.Popen(command,cwd=ROOT/'frontend' if name=='frontend' else ROOT,env=env,stdout=log,stderr=subprocess.STDOUT);processes.append((name,process))
            import httpx
            deadline=monotonic()+40
            with httpx.Client(timeout=3,trust_env=False) as client:
                while True:
                    if any(p.poll() is not None for _,p in processes):raise RuntimeError('服务退出，请查看专用 logs')
                    try:
                        if client.get(env['ORDERFLOW_L45_API']+'/health').status_code==200 and client.get(f"http://127.0.0.1:{config['ports']['frontend']}").status_code==200:break
                    except httpx.HTTPError:pass
                    if monotonic()>deadline:raise RuntimeError('API/前端启动超时')
                    sleep(.3)
                for username in ['demo_admin','demo_staff']:
                    login=client.post(env['ORDERFLOW_L45_API']+'/users/login',json={'username':username,'password':PASSWORD})
                    if login.status_code!=200:raise RuntimeError('真实HTTP登录失败：'+username)
                    headers={'Authorization':'Bearer '+login.json()['access_token']}
                    docs=client.get(env['ORDERFLOW_L45_API']+'/documents',headers=headers);docs.raise_for_status()
                    if not any(d.get('can_search') for d in docs.json()['items']):raise RuntimeError('文档尚不可检索：'+username)
            info={'owner':config['owner'],'api_url':env['ORDERFLOW_L45_API'],'frontend_url':f"http://127.0.0.1:{config['ports']['frontend']}",'mode':args.model_mode,'login_verified':True,'documents_list_verified':True,'retrieval_verified':False,'processes':[{'name':n,'pid':p.pid} for n,p in processes]}
            write_json(logs/'running.json',info)
            try:
                readiness=httpx.get(env['ORDERFLOW_L45_API']+'/ready',timeout=18,trust_env=False)
                info['readiness']=readiness.json()
            except (httpx.HTTPError,ValueError):
                info['readiness']={'ready':False,'capabilities':{},'reason':'就绪检查不可用'}
            write_json(logs/'running.json',info)
            print(json.dumps(info,ensure_ascii=False),flush=True)
            print('合成账号 demo_admin / demo_staff，密码均为 '+PASSWORD+'；保持此终端运行。Ctrl+C 或 stop 仅停止所属服务，保留数据。',flush=True)
            if args.smoke:return 0
            while not (logs/'stop.json').exists():
                if any(p.poll() is not None for _,p in processes):raise RuntimeError('所属服务异常退出，查看 logs')
                sleep(.5)
        except KeyboardInterrupt:pass
        finally:
            for name,process in reversed(processes):stop_owned_process(process)
            for handle in handles:handle.close()
            # Only exact containers started/reused and verified above, never other workspaces.
            for name in reversed(names):docker('stop','--time','5',name,check=False)
            write_json(logs/'stopped.json',{'processes_stopped':all(p.poll() is not None for _,p in processes),'data_preserved':True})
    return 0


def reset_workspace(config,confirmation):
    if confirmation!=config['owner']:raise RuntimeError('重置需 --confirm-owner '+config['owner'])
    from scripts.run_l40_review_acceptance import docker
    import shutil
    with controller_lock():
        for name in resource_names(config).values():
            item=docker('container','inspect',name,check=False)
            if item.returncode==0:
                data=json.loads(item.stdout)[0]
                if data['Config'].get('Labels',{}).get('orderflow.owner')!=config['owner'] or data['State']['Running']:raise RuntimeError('容器未停止或归属不匹配，拒绝重置')
                docker('rm',name)
            volume=name+'-data';item=docker('volume','inspect',volume,check=False)
            if item.returncode==0:
                if json.loads(item.stdout)[0].get('Labels',{}).get('orderflow.owner')!=config['owner']:raise RuntimeError('卷归属不匹配')
                docker('volume','rm',volume)
        for folder in ['documents','parse_results','reports']:
            target=(WORKSPACE/folder).resolve()
            if target.parent!=WORKSPACE.resolve():raise RuntimeError('清理范围不合法')
            if target.exists():shutil.rmtree(target)
        (WORKSPACE/'seed.json').unlink(missing_ok=True)
    print('仅所属演示数据已重置；下次 run 重新初始化。')


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=['run','stop','status','reset'],nargs='?',default='run')
    parser.add_argument('--verify-model-budget',action='store_true',help='Cap this task at four audited physical SDK calls; never retry')
    parser.add_argument('--model-mode',choices=['real','controlled'],default='real');parser.add_argument('--smoke',action='store_true');parser.add_argument('--confirm-owner')
    parser.add_argument('--acceptance-report',type=Path,help='Existing owner-matched fixed acceptance directory and model ledger')
    parser.add_argument('--okki-profile',type=Path,help='Explicit authorized test-enterprise DPAPI profile; never inherited from ordinary app')
    parser.add_argument('--ports-json',help='Only for first initialization: JSON with api/frontend/mcp/mysql/redis/qdrant loopback ports')
    args=parser.parse_args();args.ports=json.loads(args.ports_json) if args.ports_json else None
    if args.ports is not None and (set(args.ports)!=set(DEFAULT_PORTS) or any(type(p) is not int or not 1024<=p<=65535 for p in args.ports.values()) or len(set(args.ports.values()))!=6):raise SystemExit('端口配置不合法')
    try:
        if args.action=='run':return run_workspace(args)
        config=owned_config()
        if args.action=='stop':write_json(WORKSPACE/'logs/stop.json',{});print('已请求所属控制进程停止，数据保留。')
        elif args.action=='status':print(json.dumps(config,ensure_ascii=False,indent=2))
        else:reset_workspace(config,args.confirm_owner)
        return 0
    except (RuntimeError,subprocess.SubprocessError) as error:print(str(error),file=sys.stderr);return 2

if __name__=='__main__':
    if Path(sys.executable).resolve()!=PYTHON.resolve():raise SystemExit(subprocess.call([str(PYTHON),'-X','utf8',str(Path(__file__).resolve()),*sys.argv[1:]],cwd=ROOT))
    raise SystemExit(main())
