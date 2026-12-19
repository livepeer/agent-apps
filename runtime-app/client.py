"""Private in-cluster acceptance client; print redacted, reproducible results."""
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from secrets import token_hex

def request(url, method='GET', value=None, timeout=30, *, job_id=None):
    data = None if value is None else json.dumps(value).encode()
    req = urllib.request.Request(url, method=method, data=data, headers=({'Content-Type':'application/json'} if data is not None else {}))
    if job_id is not None:
        req.add_unredirected_header('App-Job-Id', job_id)
    try:
        with urllib.request.urlopen(req,timeout=timeout) as r:
            body=r.read(16*1024*1024+1)
            if len(body)>16*1024*1024:raise RuntimeError('oversized response')
            return r.status,body,r.headers.get('Content-Type','')
    except urllib.error.HTTPError as e:return e.code,e.read(1024*1024),e.headers.get('Content-Type','')
def get_json(url,method='GET',value=None, *, job_id=None):
    status,body,_=request(url,method,value,job_id=job_id)
    if status not in (200,202):raise RuntimeError(f'{method} failed ({status})')
    return json.loads(body)

def run(app, endpoint, payload):
    session=get_json(app['url'],'POST',{})
    job_id = token_hex(32)
    started=time.monotonic()
    try:
        # This is the persistent protocol used by the Agent's SDK hop.
        get_json(session['app_url']+'/heartbeat','POST',{},job_id=job_id)
        status,body,_=request(session['app_url']+endpoint,'POST',payload,job_id=job_id)
        if status!=202:raise RuntimeError(f'submit failed ({status}): '+body.decode()[:600])
        while time.monotonic()-started<180:
            get_json(session['app_url']+'/heartbeat','POST',{},job_id=job_id)
            status,body,_=request(session['app_url']+'/result',job_id=job_id)
            if status==200:
                result=json.loads(body)
                for artifact in result.get('data',{}).get('artifacts',[]):
                    path=artifact['url']
                    if not path.startswith('/artifacts/') or '/' in path.removeprefix('/artifacts/'):
                        raise RuntimeError('invalid artifact URL')
                    status,data,content=request(session['app_url']+path,job_id=job_id)
                    if status!=200 or len(data)!=artifact['size_bytes']:
                        raise RuntimeError('artifact download failed')
                    artifact['sha256']=hashlib.sha256(data).hexdigest()
                return result,round(time.monotonic()-started,3)
            if status!=202:raise RuntimeError(f'result failed ({status}): '+body.decode()[:600])
            time.sleep(1)
        raise RuntimeError('job deadline expired')
    finally:request(session['control_url']+'/stop','POST',{})

if __name__=='__main__':
    node = os.environ["NODE_URL"].rstrip("/")
    listing=get_json(node+'/discovery')
    runners={r['app']:r for entry in listing for r in entry['runners']}
    assert 'session_tokens' not in json.dumps(listing)
    print(json.dumps({'check':'discovery','count':len(runners),'fal':sum(name.startswith('storyboard/fal-') for name in runners),'tools':sum(not name.startswith('storyboard/fal-') for name in runners)}),flush=True)
    # Cheap text call and a small real image call; no provider doubles.
    text,elapsed=run(runners['storyboard/fal-gemini-text'],'/generate',{'model_id':'fal-ai/any-llm','prompt':'Reply with exactly runtime-poc-ok.','max_tokens':20,'temperature':0})
    print(json.dumps({'check':'live-fal-text','elapsed_s':elapsed,'text':text.get('text'),'model_id':text.get('model_id')}),flush=True)
    image,elapsed=run(runners['storyboard/fal-flux-schnell'],'/generate',{'model_id':'fal-ai/flux/schnell','prompt':'A blue cube on a white background.','image_size':{'width':256,'height':256},'num_inference_steps':1,'num_images':1})
    status,data,content=request(image['url'])
    assert status==200 and len(data)>100
    print(json.dumps({'check':'live-fal-image','elapsed_s':elapsed,'bytes':len(data),'content_type':content,'sha256':hashlib.sha256(data).hexdigest()}),flush=True)
    source=os.environ.get('SOURCE_URL')
    if source:
        for capability,params in [('ffprobe-info',{'source_url':source}),('ffmpeg-trim',{'source_url':source,'start_sec':0.5,'duration_sec':1})]:
            result,elapsed=run(runners[capability],'/'+capability,params)
            artifact,=result['data']['artifacts']
            assert artifact['size_bytes']>50
            print(json.dumps({'check':'live-tool','capability':capability,'elapsed_s':elapsed,'bytes':artifact['size_bytes'],'content_type':artifact['content_type'],'metadata':result['data'].get('metadata'),'sha256':artifact['sha256']}),flush=True)
