"""Run with PYTHONPATH=<client source>. argv: endpoint token name cwd mode(old|new)"""
import json,sys,time
from terminal_mcp.node_client import RemoteNodeClient
import terminal_mcp
ep,tok,name,cwd,mode=sys.argv[1:6]
c=RemoteNodeClient(ep,tok,timeout=10)
R={'client_source':terminal_mcp.__file__,'mode':mode}
R['health']=c.health().get('status')
cr=c.create_session(name,'shell',cwd)
R['create']={k:cr.get(k) for k in ('error','created','name','session')}
time.sleep(1)
ls=c.list_sessions()
names=[s.get('name') for s in ls.get('sessions',[])]
R['listed_after_create']=name in names
st=c.status(name)
R['status']={k:st.get(k) for k in ('state','error')}
if mode=='new':
    rc=c.resolve_cwd()
    R['resolve_cwd']={'resolved':rc.get('resolved'),'cwd_present':bool(rc.get('cwd'))}
    ev=c.repo_evidence(cwd)
    tv=ev
    R['valid_probe']=(isinstance(tv,dict) and tv.get('exists') is True and tv.get('readable') is True and tv.get('cwd')==cwd
        and isinstance(tv.get('device'),int) and not isinstance(tv.get('device'),bool)
        and isinstance(tv.get('statvfs_free_bytes'),int) and tv['statvfs_free_bytes']>=1<<30
        and isinstance(tv.get('statvfs_free_inodes'),int) and tv['statvfs_free_inodes']>0)
else:
    ev=c.repo_evidence(cwd)
    R['old_repo_evidence_ok']=ev.get('exists') is True and ev.get('readable') is True
dl=c.delete_session(name,confirm=True)
R['delete']={k:dl.get(k) for k in ('error','deleted','killed')}
time.sleep(1)
R['absent_after_delete']=name not in [s.get('name') for s in c.list_sessions().get('sessions',[])]
print(json.dumps(R))
