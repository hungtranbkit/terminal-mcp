import sys
sys.argv=['node_upgrade.py','--activate','nodes/rbtest.json']
sys.path.insert(0,'.')
import node_upgrade as nu
calls={'n':0}
real=nu.preserved
def failing(before,a,b):
    calls['n']+=1
    if calls['n']==1: raise AssertionError('INJECTED_POST_RESTART_FAILURE')
    return real(before,a,b)
nu.preserved=failing
s=nu.load_spec(nu.HERE/'nodes/rbtest.json')
try: nu.activate(s)
except AssertionError as e: print('ACTIVATE_RAISED',e)
