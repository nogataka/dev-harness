"""Compare recorded trials without inventing unavailable measurements."""
import json,sys,statistics

def summarize(trials):
    groups={}
    for t in trials:
        if type(t['passed']) is not bool or t['seconds']<0: raise ValueError('invalid trial')
        groups.setdefault(t['variant'],[]).append(t)
    return {k:{'trials':len(v),'pass_rate':sum(t['passed'] for t in v)/len(v),'mean_seconds':statistics.mean(t['seconds'] for t in v),'mean_cost':statistics.mean(t['cost'] for t in v) if all(t.get('cost') is not None for t in v) else None} for k,v in groups.items()}
if __name__=='__main__': print(json.dumps(summarize(json.load(open(sys.argv[1]))),indent=2))
