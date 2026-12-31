"""Run the existing catalogue pipeline with a private GitHub handoff and a public, validated feed.
Only the protected main-branch workflow invokes this entry point. No chat secrets or personal tokens.
"""
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, date
from pathlib import Path
from urllib.request import Request, urlopen

import collect_daily as daily
import review_queue as queue
import send_briefing as delivery
from apply_review import day_additions

ROOT = daily.ROOT
PRIVATE = ROOT / 'work/private'
STORE = PRIVATE / 'state'
WORK = daily.STATE_PATH.parent
FEED = ROOT / 'data/briefings.json'
CAT = ROOT / 'data/papers.json'
PUBLIC = ['data/papers.json', 'data/briefings.json', 'research/decisions.json',
          'research/withheld-papers.json', 'research/model-families.json']
SENSITIVE = re.compile(r'/Users/|file://|work/notifications|(?:[?&])(?:api_key|access_token|token)=|app_secret|(?:oc|ou)_[0-9a-f]{32}|gh[pousr]_\w{24,}|PRIVATE KEY-----', re.I)


def now():
    return datetime.now(daily.TIMEZONE).date()


def read(path, default=None):
    if not path.exists() and default is not None:
        return default
    return json.loads(gzip.decompress(path.read_bytes()) if path.suffix == '.gz' else path.read_bytes())


def safe(text):
    secret = os.environ.get('OPENALEX_API_KEY')
    if (secret and secret in text) or SENSITIVE.search(text):
        raise ValueError('检测到私有参数或本机路径，已阻止上传')
    return text


def write(path, data):
    raw = safe(json.dumps(data, ensure_ascii=False, indent=None if path.suffix == '.gz' else 2))+'\n'
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == '.gz':
        path.write_bytes(gzip.compress(raw.encode(), compresslevel=4, mtime=0))
    else:
        path.write_text(raw)


def run(*command, cwd=ROOT, required=True, limit=2700):
    r = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=limit)
    if required and r.returncode:
        # Diagnostics belong in the private work repo, never in public Actions logs.
        raise RuntimeError((r.stderr or r.stdout or str(command[0]))[-1800:])
    return r


def commit(folder, paths, title):
    run('git','add','--',*paths,cwd=folder)
    if run('git','diff','--cached','--quiet',cwd=folder,required=False).returncode:
        run('git','commit','-m',title,cwd=folder)
    if folder == PRIVATE:
        run('git','pull','--rebase','origin','main',cwd=folder)
    run('git','push','origin','HEAD:main',cwd=folder)
    return run('git','rev-parse','HEAD',cwd=folder).stdout.strip()


def state_push(day):
    return commit(PRIVATE,['state','runs','current.json'], 'Research workflow '+day)


def restore(*, refresh=True):
    WORK.mkdir(parents=True,exist_ok=True)
    for f in ['daily-state.json','screening.json']:
        write(WORK/f, read(STORE/f))
    if (STORE/'resume.json').exists():
        old=read(STORE/'resume.json')
        if old:
            write(WORK/'daily'/old['until']/'000000-000000/candidates-fulltext.json',old)
    shards=sorted((STORE/'queue').glob('*.json.gz'))
    if not shards:
        raise ValueError('缺少历史候选，不能以空队列启动')
    entries=[item for f in shards for item in read(f)]
    # collect:daily will merge and rank once after downloading all due channels.
    if refresh:
        entries=queue.refresh(entries,read(queue.SCREENING))
    queue.write(queue.QUEUE, {'items':entries})
    return {fingerprint(v) for v in entries}


def fingerprint(v):
    return (v.get('id') or v.get('url') or v.get('title'),v.get('updated') or v.get('date'),
            v.get('pdf'), v.get('venueReported'), v.get('abstract','') and hashlib.sha256(v['abstract'].encode()).hexdigest())


def persist(items, known, label):
    added=[]
    for item in items:
        if fingerprint(item) in known:
            continue
        # Some sources supply signed PDF links. Retain the primary public landing page.
        if SENSITIVE.search(item.get('pdf') or ''):
            item.pop('pdf')
        added.append(item)
    for i in range(0,len(added),15000):
        write(STORE/'queue'/f'next-{label}-{i:06}.json.gz',added[i:i+15000])


def summary(report):
    return {**{k:report[k] for k in ('since','until','channels','incomplete') if k in report},
            'runs':[{k:v for k,v in u.items() if k in
                     ('source','channel','status','count','scope','family','backfill','pages','query','nextCursor')}
                    for u in report['runs']]}


def packet(day, directory, out, known):
    plan=read(directory/'plan.json')
    write(out/'plan.json',plan)
    results=[]
    for f in sorted(directory.glob('candidates*.json')):
        original=read(f)
        report=summary(original)
        results.append(report)
        write(out/f.name,report)
        if f.name=='candidates-fulltext.json' and 'fulltext' in plan['backfillChannels']:
            write(STORE/'resume.json', {**report,'candidates':[]} if any(u.get('nextCursor') for u in report['runs']) else {})
    if (directory/'families-report.json').exists():
        write(out/'families-report.json',summary(read(directory/'families-report.json')))
        write(out/'families.json',[{k:v for k,v in row.items() if k in ('url','family','status','scope','releaseClues')}
                                   for row in read(directory/'families/fetches.json')])
    items=read(queue.QUEUE)['items']
    persist(items,known,day)
    pack=queue.review_packet(items)
    pack['recentHighlights']=read(STORE/'recent.json',{})
    write(out/'packet.json',pack)
    write(out/'follow-up.json',queue.review_packet(items,8,2,follow_up=True))
    # Fast lookup for the connector. Find the closest predecessor without loading the 800KB catalogue.
    catalog=read(CAT)
    write(out/'topics.json',catalog['categories'])
    for cat in catalog['categories']:
        write(out/f"titles-{cat['id']}.json",[[p['id'],p['title'],p['topicId'],p['url']] for p in catalog['papers']
                                             if p['category']==cat['id']])
    return {'date':day, 'stage':'ready', 'directory':'runs/'+day,'plan':plan['groups'],
            'candidates':pack['selected'],'channels':daily.channel_status(plan,results)}


def collect(day, out):
    known=restore(refresh=False)
    # collect:daily deliberately returns non-zero on incomplete sources. Check each underlying report.
    run('npm','run','collect:daily',required=False,limit=3250)
    plans=sorted((WORK/'daily'/day).glob('*/plan.json'))
    if not plans:
        raise RuntimeError('采集没有生成当日计划')
    directory=plans[-1].parent
    plan=read(plans[-1])
    if any(r['channel']=='families' for r in plan['manual']):
        run('npm','run','fetch:sources','--','--families','--out',str(directory/'families'),required=False)
    if not any(directory.glob('candidates*.json')):
        queue.add([])
    if any(directory.glob('*-error.json')):
        for f in directory.glob('*-error.json'):
            if any(v.get('source')=='queue' for v in read(f)['runs']):
                raise RuntimeError('待审队列导入失败')
    return packet(day,directory,out,known)


def issue(markdown,day,papers,catalog):
    body=delivery.with_site_link(markdown.strip())
    if not body.startswith('# 结构化数据研究小报｜'+day+'\n') or re.search(r'!\[|<at\b|@所有人|work/collection/',body):
        raise ValueError('标题或公开小报格式不正确')
    if re.search(r'^(?:\*\*|### )[^\n]*[?？]',body.split('## 按方向浏览')[0],re.M):
        raise ValueError('标题或公开小报格式不正确')
    if len(body.encode())>25000:
        raise ValueError('请缩短小报以保留富文本格式空间')
    groups={k:[e['paper'] for e in v] for k,v in papers.items()}
    if set(day_additions(catalog,day))!={p['id'] for p in groups['included']}:
        raise ValueError('当天全部新增与小报不符')
    delivery.check_index(body,groups)
    ids=sorted(p['id'] for rows in groups.values() for p in rows)
    if not ids or len(set(ids))!=len(ids):
        raise ValueError('禁止空小报或重复条目')
    return {'date':day,'body':safe(body),'ids':ids,'sha256':hashlib.sha256(body.encode()).hexdigest()}

def manual_reports(data, directory, out, plan):
    import import_consensus
    due={m['channel'] for m in plan['manual']}
    paths=[]
    if 'web' in due and data.get('webReport'):
        report=data['webReport']
        for r in report['runs']:
            if r['channel']!='web' or not r.get('evidence') or not all(str(u).startswith('https://') for u in r['evidence']):
                r['status']='incomplete'
            r['channel']='web'
        paths.append(directory/'web-report.json')
        write(paths[-1],report)
    if 'consensus' in due and data.get('consensus'):
        raw=data['consensus']
        expect={q['id'] for q in read(ROOT/'research/connector-sources.json')['consensus']['queries']}
        if {s['id'] for s in raw['searches']}==expect:
            paths.append(directory/'consensus-candidates.json')
            items,runs=import_consensus.normalize_export(raw)
            write(paths[-1],{'candidates':items,'runs':runs})
    if 'families' in due and (out/'families-report.json').exists():
        report=read(out/'families-report.json')
        checked=set(data.get('checkedFamilies',[]))
        for r in report['runs']:
            if r['source'] not in checked:
                r['status']='incomplete'
        write(directory/'families-report.json',report)
    if paths:
        queue.add(paths)


def validate_bundle(data, day):
    if data.get('date')!=day or data.get('ready') is not True or data.get('withdrawn'):
        raise ValueError('日期、审核状态或操作范围不符')
    safe(json.dumps(data,ensure_ascii=False))
    rows=data.get('included',[])+data.get('corrected',[])
    for row in rows:
        q=row['qualityReview']
        if not isinstance(q.get('sources'),list) or not all(isinstance(u,str) and u.startswith('https://') for u in q['sources']):
            raise ValueError('需要可回查的 HTTPS 正文来源')
        if not isinstance(q.get('readScope'),str) or not q['readScope'].strip():
            raise ValueError('缺少方法和实验正文阅读范围')
        if 'whyNow' in row['paper'] or 'whyNow' in q:
            raise ValueError('看点理由只能出现在私有审核稿')
    return rows


def stage(day,out,data):
    rows=validate_bundle(data,day)
    known=restore()
    directory=WORK/'daily'/day/'090000-000000'
    directory.mkdir(exist_ok=True,parents=True)
    for f in [out/'plan.json',*out.glob('candidates*.json')]:
        write(directory/f.name,read(f))
    plan=read(directory/'plan.json')
    if plan['until']!=day:
        raise ValueError('日期与采集计划不符')
    manual_reports(data,directory,out,plan)
    if data.get('screening'):
        write(directory/'screens.json',data['screening'])
        queue.screen_batch(directory/'screens.json')
    # Only completed inclusions and corrections are eligible for the public decision log.
    bundle={k:data.get(k,[]) for k in ('included','corrected')}
    bundle['date']=day
    path=directory/'review-input.json'
    write(path,bundle)
    if data.get('highlights'):
        (directory/'briefing-highlights.md').write_text(data['highlights'].strip()+'\n')
    if rows:
        run('npm','run','apply:review','--',str(path),'--dry-run')
        run('npm','run','apply:review','--',str(path))
        run('npm','run','record:updates','--','--date',day)
    daily.finish(directory,path,False,[])
    catalog=read(CAT)
    review=read(directory/'review.json')
    if review['briefing']:
        papers=daily.complete_day_entries(daily.briefing_entries(daily.classify_restorations(bundle,catalog,day)),catalog,day,directory.parent)
        e=issue((directory/'briefing.md').read_text(),day,papers,catalog)
        feed=read(FEED)
        if any(v['date']==day for v in feed['issues']):
            raise ValueError('这一天已生成小报，不能重复投递')
        feed['issues']=(feed['issues']+[e])[-20:]
        write(FEED,feed)
        recent=read(STORE/'recent.json',{})
        if headlines:=queue.prior_questions(e['body']):
            recent[day]=headlines
            write(out/'next-recent.json',dict(sorted(recent.items(),reverse=True)[:5]))
        (out/'briefing.md').write_text(e['body']+'\n')
    if rows:
        run('npm','run','check')
        run('node','scripts/cloud_verify.mjs',str(path))
        for name in PUBLIC:
            safe((ROOT/name).read_text())
    write(out/'next-state.json',read(daily.STATE_PATH))
    write(out/'next-screening.json',read(queue.SCREENING))
    persist(read(queue.QUEUE)['items'],known,day+'-manual')
    write(out/'review.json',review)
    return bool(rows)


def pages(commit_sha):
    endpoint='repos/ShirlyJia/paper-library/pages/builds'
    def latest():
        r=run('gh','api',endpoint+'/latest',required=False)
        return json.loads(r.stdout) if not r.returncode else {}
    if latest().get('commit')!=commit_sha:
        run('gh','api','--method','POST',endpoint,required=False)
    for _ in range(36):
        try:
            result=latest()
            if result.get('commit')==commit_sha and result.get('status')=='built':
                for name in ('data/papers.json','data/briefings.json','index.html'):
                    req=Request(daily.SITE+name+'?v='+commit_sha,headers={'Cache-Control':'no-cache'})
                    with urlopen(req,timeout=15) as response:
                        if response.read()!=(ROOT/name).read_bytes():
                            raise ValueError('线上内容尚未匹配')
                return
        except (OSError,ValueError):
            pass
        time.sleep(10)
    raise RuntimeError('Pages 提交或线上文件尚未核实')


def complete(state, out, current):
    review=read(out/'review.json')
    review['publication']['published']=state['changed']
    write(out/'review.json',review)
    for name, dest in [('state','daily-state'),('screening','screening'),('recent','recent')]:
        if (path:=out/('next-'+name+'.json')).exists():
            write(STORE/(dest+'.json'),read(path))
    state.update(stage='done',checkpoint=review['checkpoint'])
    state.pop('error',None)
    state.pop('invalid',None)
    for day in state.get('reconciled', []):
        if day in state.get('unfinished',[]) and re.fullmatch(r'\d{4}-\d\d-\d\d',day):
            write(PRIVATE/'runs'/day/'resolved.json',{'reviewedWith':state['date']})
    write(out/'done.json',state)
    write(current,state)
    state_push(state['date'])


def run_day(day, mode):
    out=PRIVATE/'runs'/day
    current=PRIVATE/'current.json'
    state=read(current,{})
    if mode=='verify':
        run('npm','run','check')
        pages(run('git','rev-parse','HEAD').stdout.strip())
        return 'verified'
    if state.get('stage')=='publishing' and state.get('date')!=day:
        old=PRIVATE/'runs'/state['date']
        if not state['changed'] or not run('git','apply','--reverse','--check',str(old/'catalog.patch'),required=False).returncode:
            if state['changed']:
                state['commit']=run('git','rev-parse','HEAD').stdout.strip()
                pages(state['commit'])
            complete(state,old,current)
        # A never-pushed edition is re-reviewed with today's candidates instead of
        # blocking future runs, editing yesterday's post, or moving checkpoints.
    if state.get('date')!=day:
        if state.get('stage') in ('ready','repair','publishing'):
            write(PRIVATE/'runs'/state['date']/'pending.json',state)
        old=[p.parent.name for p in (PRIVATE/'runs').glob('*/pending.json') if not (p.parent/'done.json').exists() and not (p.parent/'resolved.json').exists()]
        state=collect(day,out)
        state['unfinished']=sorted(old)
        write(current,state)
        state_push(day)
        return 'ready'
    if state.get('stage')=='done':
        return 'done'
    path=out/'submission.json'
    if state.get('stage')!='publishing':
        if not path.is_file():
            return 'waiting'
        fingerprint_=hashlib.sha256(path.read_bytes()).hexdigest()
        if state.get('invalid')==fingerprint_:
            return 'waiting for correction'
        data=read(path)
        if not data.get('ready'):
            return 'waiting'
        if now().isoformat()!=day:
            raise ValueError('跨日暂停发布')
        changed=stage(day,out,data)
        if now().isoformat()!=day:
            raise ValueError('跨日暂停发布')
        # Persist the post-validation checkpoint separately until Pages readback succeeds.
        # Staged files are kept only in the private repo if an interrupted push needs recovery.
        state.update(stage='publishing', changed=changed, reconciled=data.get('reconciledDates',[]), base=run('git','rev-parse','HEAD').stdout.strip())
        if changed:
            diff=run('git','diff','--',*PUBLIC).stdout
            if not diff:
                raise ValueError('审核稿未形成实际变更')
            state['patchSha256']=hashlib.sha256(diff.encode()).hexdigest()
            (out/'catalog.patch').write_text(safe(diff))
        write(current,state)
        state_push(day)
    if state['changed']:
        patch=out/'catalog.patch'
        if hashlib.sha256(patch.read_bytes()).hexdigest()!=state.get('patchSha256'):
            raise ValueError('待发布内容已变化，停止自动重试')
        if run('git','diff','--quiet',required=False).returncode==0:
            if run('git','apply','--reverse','--check',str(patch),required=False).returncode:
                if run('git','rev-parse','HEAD').stdout.strip()!=state['base']:
                    raise RuntimeError('目录已有其他提交，需核对后重审')
                run('git','apply',*['--include='+name for name in PUBLIC],str(patch))
                run('npm','run','check')
        sha=commit(ROOT,PUBLIC,'Update reviewed research '+day)
        pages(sha)
        state['commit']=sha
    complete(state,out,current)
    return 'verified' if state['changed'] else 'no changes'


def main():
    day=now().isoformat()
    if date.fromisoformat(day).weekday()>=5:
        print('Weekend, no work')
        return
    if os.getenv('GITHUB_REPOSITORY')!='ShirlyJia/paper-library' or os.getenv('GITHUB_REF')!='refs/heads/main':
        raise RuntimeError('Only the configured main workflow may publish')
    mode=sys.argv[1] if len(sys.argv)>1 else 'auto'
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status=run_day(day,mode)
        print('Paper workflow:',day,status)
    except Exception as exc:
        if mode!='verify':
            # Discard unvalidated private working changes. Only persist a redacted diagnostic.
            state=read(PRIVATE/'current.json',{})
            out=PRIVATE/'runs'/day
            if state.get('date')==day and state.get('stage') in ('ready','repair') and (out/'submission.json').is_file():
                info=str(exc).replace(str(ROOT),'repo')[:1100]
                if SENSITIVE.search(info) or (os.getenv('OPENALEX_API_KEY') and os.environ['OPENALEX_API_KEY'] in info):
                    info='私有参数校验未通过'
                state.update(stage='repair',error=info,invalid=hashlib.sha256((out/'submission.json').read_bytes()).hexdigest())
                write(PRIVATE/'current.json',state)
                commit(PRIVATE,['current.json'],'Review correction needed '+day)
        import traceback
        print('Stage failed:',type(exc).__name__,[(Path(f.filename).name,f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-5:]])
        sys.exit(1)


if __name__=='__main__':
    main()
