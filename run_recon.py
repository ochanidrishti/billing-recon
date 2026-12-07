"""Run the existing Billing Recon pipeline and write its dashboard and audit CSVs."""
import argparse
import base64
import csv
import gzip
import os
import re
import subprocess
import sys
import json
from pathlib import Path
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256

from close_period import CURRENT_LABEL, CURRENT_MONTH, DEMO_MONTH, NEXT_MONTH, OCT
from recon import sample_files, scan, unpack
from source_set import audit_refs, compact

HERE = Path(__file__).resolve().parent
DECISION_FIELDS = ['finding_id','decision','reviewer','date','note','fingerprint','status']


def all_findings(snapshot):
    return [*snapshot['close_actions']['findings'],*snapshot['close_report']['extra_findings']]


def decisions_for(snapshot, rows):
    by_id = {r.get('finding_id'): r for r in rows if r.get('decision') in {'Approve','Reject','Request info'}}
    result = []
    for item in all_findings(snapshot):
        key = item['finding_id']
        fingerprint = snapshot['close_report']['panels'][key]['fingerprint']
        old = by_id.get(key)
        if old:
            row = {field:old.get(field,'') for field in DECISION_FIELDS}
            row['status'] = 'Stale: re-review' if old.get('fingerprint')!=fingerprint else 'Current'
        else:
            row = {'finding_id':key,'fingerprint':fingerprint,'status':'Pending'}
        result.append(row)
    current = {r['finding_id'] for r in result}
    result.extend({**old,'status':'Stale: finding absent from this run'} for key,old in by_id.items() if key not in current)
    return result


def snapshot_from(files, previous=()):
    supplied = list(unpack(files))
    snapshot = scan((name,data) for name,data in supplied if Path(name).name.lower()!='decisions.csv')
    imported = list(previous)
    for name,data in supplied:
        if Path(name).name.lower()=='decisions.csv':
            imported.extend(csv.DictReader(data.decode('utf-8-sig').splitlines(keepends=True)))
    snapshot['period'] = {'month':OCT,'label':CURRENT_LABEL,'name':CURRENT_MONTH,'next_name':NEXT_MONTH}
    if OCT != DEMO_MONTH:
        for panel in snapshot['close_report']['panels'].values():
            panel['fingerprint'] = sha256((OCT+':'+panel['fingerprint']).encode()).hexdigest()
    snapshot['decisions'] = decisions_for(snapshot, imported)
    for row in snapshot['decisions']:
        if row['finding_id'] not in snapshot['close_report']['panels']:
            continue
        state = row['decision'] if row['status'] == 'Current' else 'PENDING'
        snapshot['close_report']['controls'].append({'finding_id':row['finding_id'],'control':'Correction approved',
            'status':{'Approve':'PASS','Reject':'REJECTED','Request info':'NEEDS INFO'}.get(state,state),'detail':state})
    return snapshot


def csv_rows(path, rows, columns=None):
    rows = list(rows)
    columns = columns or list(dict.fromkeys(key for row in rows for key in row))
    with path.open('w',encoding='utf-8',newline='') as stream:
        if columns:
            writer = csv.DictWriter(stream,columns,extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)


def regress_sample(snapshot):
    expected = json.loads((HERE/'sample_regression.json').read_text())
    close = snapshot['close_actions']['totals']
    variance = snapshot['variance']['comparison']
    observed = {'revenue':close['october_revenue'],'debit':close['debit'],'credit':close['credit'],
                'under':variance['short'],'over':variance['over']}
    entries = defaultdict(lambda: [Decimal(0),Decimal(0)])
    for row in snapshot['close_actions']['entries']:
        f = row['fields']
        entries[f['entry_id']][0] += Decimal(f['debit'])
        entries[f['entry_id']][1] += Decimal(f['credit'])
    observed['entries'] = len(entries)
    if observed != expected or any(debit != credit for debit,credit in entries.values()):
        raise SystemExit(f'Sample regression FAILURE: expected {expected}, got {observed}')
    print('Sample regression PASS')


def write_run(snapshot, folder, previous_refs=None, baseline_path=None):
    folder.mkdir(parents=True,exist_ok=True)
    csv_rows(folder/'findings.csv',({**r['fields'],'detail':r['detail']} for r in all_findings(snapshot)))
    entry_rows = [r['fields'] for r in snapshot['close_actions']['entries']]
    with_entries = {row['finding_id'] for row in entry_rows}
    csv_rows(folder/'journal_entries.csv', [*entry_rows, *[
        {'finding_id':row['finding_id'],'status':f'No {CURRENT_MONTH} entry','customer_name':row['fields']['customer_name'],
         'document_id':row['fields']['document_id'],'calculation':row['fields']['revenue_impact']+' · '+row['fields']['correction_status'],
         'approval_status':row['fields']['approval_status']}
        for row in all_findings(snapshot) if row['finding_id'] not in with_entries
    ]])
    csv_rows(folder/'billing_corrections.csv',snapshot['close_report']['corrections'])
    csv_rows(folder/'controls.csv',({k:v for k,v in r.items() if k!='reference'} for r in snapshot['close_report']['controls']))
    csv_rows(folder/'decisions.csv',snapshot['decisions'],DECISION_FIELDS)
    packed = compact(snapshot)
    trace = audit_refs(snapshot,packed)
    (folder/'source_refs.json').write_text(json.dumps(trace,indent=2)+'\n')
    diff = {} if previous_refs is None else {key:{'before':previous_refs.get(key,[]),'after':trace.get(key,[])}
        for key in sorted(previous_refs.keys() | trace.keys()) if previous_refs.get(key)!=trace.get(key)}
    if previous_refs is not None:
        (folder/'source_refs_before.json').write_text(json.dumps(previous_refs,indent=2)+'\n')
        (folder/'source_trace_diff.json').write_text(json.dumps(diff,indent=2)+'\n')
    payload = json.dumps(packed,ensure_ascii=False,separators=(',',':')).encode()
    encoded = base64.b64encode(gzip.compress(payload,mtime=0)).decode()
    template = (HERE/'dashboard.html').read_text()
    html = template.replace('<!-- SAVED_RUN -->',
        '<script type="application/octet-stream" id="savedRun">'+encoded+'</script>',1)
    start = html.index('<script>\n')
    end = html.index('</script>',start)
    javascript = html[start + len('<script>\n'):end]
    compressed = base64.b64encode(gzip.compress(javascript.encode(),mtime=0)).decode()
    loader = ('<script>(async()=>{const bytes=Uint8Array.from(atob("'+compressed+'"),c=>c.charCodeAt(0));'
              'const script=document.createElement("script");'
              'script.textContent=await new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"))).text();'
              'document.body.append(script)})().catch(e=>document.getElementById("notice").textContent=e.message)</script>')
    html = html[:start]+loader+html[end+len('</script>'):]
    path = folder/'Billing Recon.html'
    path.write_text(html)
    (folder/'Billing_Recon_1.html').write_text(html)
    baseline = {}
    if baseline_path:
        prior_html = baseline_path.read_text()
        prior_json = prior_html.split('id="savedRun">',1)[1].split('</script>',1)[0]
        try:
            baseline = json.loads(prior_json)
        except json.JSONDecodeError:
            baseline = json.loads(gzip.decompress(base64.b64decode(prior_json)))
    sizes = {'before_html_bytes':baseline_path.stat().st_size if baseline_path else None,
             'after_html_bytes':path.stat().st_size,
             'template_bytes':len(template.encode()), 'compressed_script_bytes':len(compressed),
             'compressed_base64_payload_bytes':len(encoded),
             'sections':{key:{'before_json_bytes':len(json.dumps(baseline[key],ensure_ascii=True,separators=(',',':')).encode()) if key in baseline else None,
                              'after_compact_json_bytes':len(json.dumps(packed[key],ensure_ascii=False,separators=(',',':')).encode()) if key in packed else 0,
                              'after_section_gzip_bytes':len(gzip.compress(json.dumps(packed[key],ensure_ascii=False,separators=(',',':')).encode(),mtime=0)) if key in packed else 0}
                         for key in sorted(baseline.keys() | packed.keys())}}
    (folder/'size_breakdown.json').write_text(json.dumps(sizes,indent=2)+'\n')
    if baseline_path and path.stat().st_size > baseline_path.stat().st_size:
        raise SystemExit('Size regression FAILURE: standalone HTML grew.')
    if previous_refs is not None and diff:
        raise SystemExit(f'Trace regression FAILURE: {len(diff)} finding IDs differ.')
    if previous_refs is not None:
        print(f'Trace regression PASS: {len(trace)} finding reference lists unchanged')
    print(f'{path} · {path.stat().st_size:,} bytes')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--month', help='Close month as YYYY-MM (default: October 2026 for the demo)')
    parser.add_argument('--inputs',type=Path,help='Directory of exports or a ZIP (defaults to Billing Battle sample)')
    parser.add_argument('--out',type=Path,default=HERE)
    parser.add_argument('--decisions',type=Path,help='Previously exported decisions.csv')
    parser.add_argument('--trace-baseline',type=Path)
    parser.add_argument('--size-baseline',type=Path)
    options = parser.parse_args()
    if options.month and not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',options.month):
        parser.error('Use YYYY-MM for --month.')
    if options.month and options.month != OCT:
        result = subprocess.run([sys.executable,'-B',__file__,*sys.argv[1:]],
                                env={**os.environ,'BILLING_RECON_MONTH':options.month})
        raise SystemExit(result.returncode)
    sample = options.inputs is None and OCT == DEMO_MONTH
    if options.inputs is None and not sample:
        parser.error('Supply --inputs for a close month other than the demo.')
    source = options.inputs
    if sample:
        files = sample_files()
    elif source.is_file():
        files = [(source.name,source.read_bytes())]
    else:
        files = [(str(path.relative_to(source)),path.read_bytes()) for path in sorted(source.rglob('*'))
                 if path.is_file() and not path.name.startswith('.')]
    existing = options.decisions or options.out/'decisions.csv'
    previous = []
    if existing.is_file():
        with existing.open(encoding='utf-8-sig',newline='') as stream:
            previous = list(csv.DictReader(stream))
    snapshot = snapshot_from(files,previous)
    if sample:
        regress_sample(snapshot)
    if snapshot['input_checks']['blocked']:
        print('Totals withheld · ' + ' · '.join(snapshot['input_checks']['messages']))
    write_run(snapshot,options.out,json.loads(options.trace_baseline.read_text()) if options.trace_baseline else None,
              options.size_baseline)


if __name__=='__main__':
    main()
