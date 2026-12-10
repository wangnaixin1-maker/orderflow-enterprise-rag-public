"""Prepare a fresh immutable run folder; never overwrite prior evidence/data.

Copies the same frozen questions and semantic references. Only the synthetic
prefix changes. Does not connect to services or create a database collection.
"""
from pathlib import Path
from datetime import datetime
from uuid import uuid4
import argparse,hashlib,json

ROOT=Path(__file__).resolve().parents[2]
BASE=ROOT/'docs/acceptance_files/rag_l26_l28'


def prepare(destination=None):
    original=json.loads((BASE/'frozen_protocol.json').read_text(encoding='utf-8'))
    previous=original['prefix']
    prefix='OF-RAG2628-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+uuid4().hex[:6]
    target=Path(destination) if destination else BASE/'runs'/prefix
    target.mkdir(parents=True,exist_ok=False)
    (target/'corpus').mkdir()
    for file in original['corpus']:
        data=(BASE/'corpus'/file['file']).read_bytes()
        assert hashlib.sha256(data).hexdigest()==file['sha256']
        data=data.replace(previous.encode(),prefix.encode())
        (target/'corpus'/file['file']).write_bytes(data)
        file.update(bytes=len(data),sha256=hashlib.sha256(data).hexdigest())
    original['prefix']=prefix
    protocol=target/'frozen_protocol.json'
    protocol.write_text(json.dumps(original,ensure_ascii=False,indent=2),encoding='utf-8')
    (target/'frozen_protocol.sha256').write_text(hashlib.sha256(protocol.read_bytes()).hexdigest(),encoding='ascii')
    (target/'session.json').write_text(json.dumps({'prefix':prefix,'database':'orderflow_learning',
        'collection':'orderflow_rag2628_'+prefix.lower().replace('-','_')},indent=2),encoding='utf-8')
    return target


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--destination',type=Path);args=parser.parse_args()
    print(prepare(args.destination))
