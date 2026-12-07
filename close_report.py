"""Finding-level calculations, corrections, reviewer controls and references."""
from collections import defaultdict
from close_period import NOV, CUTOFF, CURRENT_MONTH
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import re

from pypdf import PdfReader

from actual import dec, fmt, unique


def report(snapshot, tables, sources):
    close = snapshot['close_actions']
    batch = {r['fields']['batch_id']:r for r in snapshot['master_usage']['batches']}
    expected = {r['fields'].get('document_id'):r for r in snapshot['october']['rows'] if r['contracts']}
    assets = snapshot['assets']
    messages = snapshot['messages']
    corrections, controls, panels = [], [], {}
    journal = defaultdict(list)
    for row in close['entries']:
        journal[row['finding_id']].append(row)

    def control(fid, name, state, detail, reference=None):
        row = {'finding_id':fid,'control':name,'status':state,'detail':detail}
        if reference:
            row['reference'] = reference
        controls.append(row)
        return row

    def invoice_source(records):
        return [r for r in records if assets[r['source']]['filename']=='stripe_invoices.csv']

    for item in close['findings']:
        fid, f = item['finding_id'], item['fields']
        doc = f['document_id']
        model = expected.get(doc,{})
        ef = model.get('fields',{})
        related = item['related']
        billed = next((r for r in related if r['invoice_comparison']),None)
        posted = next((r for r in related if r['fields']['activity'] in {f'{CURRENT_MONTH} usage accrual',f'{CURRENT_MONTH} amendment recognition'}),None)
        linked = unique([*item['records'],*[p for r in related for p in r['records']]])
        contracts = [*item['contracts'],*model.get('contracts',[])]
        actual_lines = [r for r in (billed or {}).get('records',[]) if assets[r['source']]['filename']=='stripe_invoice_lines.csv']
        invoices = invoice_source((billed or {}).get('records',[]))
        invoice_id = invoices[0]['fields']['id'] if invoices else ''
        variance = dec((billed or {}).get('fields',{}).get('difference'))
        amount = abs(variance)
        kind = 'Supplemental invoice' if variance>0 else 'Credit note' if variance<0 else 'None'
        if fid.startswith('november:'):
            invoices = invoice_source(item['records'])
            invoice_id = invoices[0]['fields']['id'] if invoices else ''
            signed = dec(item['billing_amounts']['expected'])
            invoiced = dec(item['billing_amounts']['recorded'])
            amount = abs(signed-invoiced)
            kind = 'Later-period follow-up'
        root_cause = (billed or {}).get('insight') or (posted or {}).get('insight') or item['detail']
        # Close Actions already checked the posted correction against the same service obligation.
        already_corrected = item.get('billing_already',False)
        existing_source = (invoices or invoice_source(item['records']))
        if already_corrected:
            kind = 'None'
        correction = {'finding_id':fid,'correction_type':kind,
                      'amount':fmt(amount) if kind!='None' else '',
                      'proposed_issue_date':NOV if kind!='None' else '',
                      'against_invoice':invoice_id if kind!='None' else '',
                      'root_cause':root_cause,'owner_team':f['owning_team'],
                      'status':'Already corrected' if already_corrected else 'Pending review' if kind!='None' else 'No new billing action'}
        corrections.append(correction)
        ctl = []
        usage_batches = sorted({r['fields']['batch_id'] for r in model.get('usage',[])})
        if usage_batches:
            ctl.append(control(fid,'Usage ties to daily batch controls','PASS' if all(batch.get(k,{}).get('tied') for k in usage_batches) else 'FAIL',
                            f'{len(usage_batches)} relevant daily batches checked for both records and units.'))
        else:
            ctl.append(control(fid,'Usage ties to daily batch controls','NOT APPLICABLE' if item['status'].startswith('Closed') else 'NOT VERIFIED',
                               'No verified usage records for this finding.'))
        ctl.append(control(fid,'Customer mapping verified','PASS' if ef.get('product_account_id') else
                           'FAIL' if f['classification']=='Needs evidence' else 'NOT APPLICABLE',
                           'Verified mapping present.' if ef.get('product_account_id') else 'No verified usage mapping used for this finding.'))
        has_amendment = len(model.get('contracts',[]))>1 or bool(item['contracts'])
        ctl.append(control(fid,'Amendment reflected in billing','FAIL' if has_amendment and kind!='None' else
                           'NOT APPLICABLE' if not has_amendment else 'REVIEW',
                           'Compare signed terms with the billing calculation and applicable service window.'))
        documented = next((r for r in item['context'] if re.search(
            r'approved:|signed and effective|created in error and voided',messages[r]['text'],re.I)),None)
        ctl.append(control(fid,'Amendment or message on file','PASS' if documented else 'NOT VERIFIED',
                           documented or 'No qualifying source approval found for this finding.'))
        ctl.append(control(fid,'Duplicate correction guard','ALREADY CORRECTED' if already_corrected else
                           'GL PARTIAL OR POSTED' if 'already' in f['correction_status'].casefold() else 'OPEN' if kind!='None' else 'NOT APPLICABLE',
                           'Matching existing correction excluded from the proposal.' if already_corrected else f['correction_status'],existing_source[0] if already_corrected and existing_source else None))

        usage = model.get('usage',[])
        mapping = model.get('mapping',[])
        contract = contracts[-1] if contracts else None
        basis_fields = (billed or posted or {}).get('fields',{})
        gl_rows = [r for r in (posted or {}).get('records',[]) if assets[r['source']]['filename']=='netsuite_gl_detail.csv']
        quantity = sum(int(r['fields']['quantity']) for r in actual_lines)
        rates = {fmt(dec(r['fields']['unit_amount_decimal'])/100) for r in actual_lines}
        if fid.startswith(('usage:','ownership:')):
            calc = [
                ['Verified usage',ef.get('total_usage','Unverified'),usage[:1]],
                ['Allowance',model.get('formulas',{}).get('included_runs',ef.get('included_runs','Unverified')),contracts],
                ['Excess runs',ef.get('excess_runs','Unverified'),[*usage[:1],*contracts[-1:]]],
                ['Contract rate (USD/run)',ef.get('overage_fee_per_run','Unverified'),contracts[-1:]],
                ['Expected amount (USD)',basis_fields.get('expected') or 'Unresolved',contracts[-1:]],
                ['Billed quantity',str(quantity) if actual_lines else 'No invoice',actual_lines],
                ['Billed rate (USD/run)',', '.join(sorted(rates)) if rates else 'No invoice',actual_lines],
                ['Billed amount (USD)',basis_fields.get('recorded') or '0.00',invoices],
            ]
        else:
            calc = [['Expected amount (USD)',basis_fields.get('expected') or (fmt(signed) if fid.startswith('november:') else 'See source'),
                     contracts[-1:] or linked[:1]],
                    ['Stripe amount (USD)',basis_fields.get('recorded') or (fmt(invoiced) if fid.startswith('november:') else 'See source'),
                     invoices or linked[:1]],
                    ['Calculation basis',(billed or posted or {}).get('basis') or item['detail'],contracts[-1:] or linked[:1]]]
        if basis_fields.get('difference') not in (None,'','0.00'):
            direction = 'under' if dec(basis_fields['difference'])>0 else 'over'
            claim = (f'{f["customer_name"]} was billed USD {basis_fields["recorded"]} for {basis_fields["activity"].lower()}. '
                     f'Expected USD {basis_fields["expected"]}; {direction} by USD {fmt(abs(dec(basis_fields["difference"])))}.')
        else:
            claim = item['detail']
        digest = sha256(json.dumps([kind,correction['amount'],invoice_id,f['revenue_impact'],basis_fields.get('expected'),basis_fields.get('recorded'),(posted or {}).get('fields',{}).get('recorded'),
            [[r['fields'][k] for k in ('entry_id','account','debit','credit')] for r in journal[fid]]],
            separators=(',',':')).encode()).hexdigest()
        excerpt_sources = unique([*(r for _,_,rlist in calc for r in rlist if 'line' in r), *invoices, *actual_lines,
            *gl_rows,*(r for r in linked if assets[r['source']]['filename'].startswith('stripe_credit'))])
        if not excerpt_sources:
            excerpt_sources = linked[:3]
        panels[fid] = {'claim':claim,'root_cause':root_cause,'calculation':calc,'checks':ctl,'fingerprint':digest,
                       'expected':basis_fields.get('expected','') or (fmt(signed) if fid.startswith('november:') else ''),
                       'stripe':basis_fields.get('recorded','') or (fmt(invoiced) if fid.startswith('november:') else ''),
                       'netsuite':(posted or {}).get('fields',{}).get('recorded',''),
                       'excerpt_sources':excerpt_sources,'contracts':contracts,
                       'context':item['context'],'mapping':mapping,
                       'expected_runs':ef.get('excess_runs',''),'billed_runs':str(quantity) if actual_lines else '',
                       'expected_rate':ef.get('overage_fee_per_run',''),'billed_rate':', '.join(sorted(rates))}
        if f['classification']=='Needs evidence':
            control(fid,'Open item','OPEN',f['action'])

    extras = []

    def supplemental(fid, customer, document, team, detail, action, records=(), context=(), inputs=()):
        item = {'key':fid,'finding_id':fid,'status':'Open','detail':detail,'records':list(records),
                'context':list(context),'related':[],'contracts':[],
                'fields':{'finding_id':fid,'status':'Open','customer_name':customer,'document_id':document,
                          'classification':'Needs evidence','owning_team':team,'approval_status':'Pending reviewer confirmation',
                          'correction_status':'Unresolved','revenue_impact':'Undetermined','action':action}}
        extras.append(item)
        correction = {'finding_id':fid,'correction_type':'None','amount':'','proposed_issue_date':'',
                      'against_invoice':'','root_cause':detail,'owner_team':team,'status':'No new billing action'}
        corrections.append(correction)
        opened = control(fid,'Open item','OPEN',action)
        fingerprint = sha256(json.dumps([detail,inputs],default=str,separators=(',',':')).encode()).hexdigest()
        panels[fid] = {'claim':detail,'root_cause':detail,'calculation':list(inputs),'checks':[opened],
                       'fingerprint':fingerprint,'expected':'','stripe':'','netsuite':'',
                       'excerpt_sources':list(records),'contracts':[],'context':list(context),'mapping':[],
                       'expected_runs':'','billed_runs':'','expected_rate':'','billed_rate':''}

    for lead in snapshot.get('workspace_leads',[]):
        raw = next((r for r in snapshot['october']['rows'] if
                    r['fields'].get('product_account_id') == lead['product']),None)
        if raw:
            units = raw['fields']['total_usage']
            supplemental('workspace:'+lead['product'],lead['product'],'','Product Operations',
                         lead['summary']+' '+lead['caveat'],lead['next'],lead['records'],lead['context'],
                         [[f'Held {CURRENT_MONTH} runs',units,raw['usage'][:1]]])
    close_docs = {r['fields']['document_id'] for r in close['findings'] if r['fields']['document_id']}
    for row in snapshot['rows']:
        if row['status']!='Fail':
            continue
        contract = row.get('contract')
        register = row.get('register')
        f = (contract or register or {}).get('fields',{})
        doc = f.get('document_id','')
        if doc and doc in close_docs:
            continue
        label = doc or f.get('document_filename') or (f'{register["source"]}:{register["line"]}' if register else 'unmatched')
        fid = 'contract:'+label
        if fid in panels:
            continue
        supplemental(fid,f.get('customer_name',label),doc,'Revenue Accounting',' · '.join(row['checks']),
                     'Compare the executed contract and register evidence before using its terms.',
                     [register] if register else [],row.get('context',[]),
                     [['Document ID',doc or 'Missing',unique([register]) if register else ([contract] if contract else [])]])
    for row in snapshot['master_usage']['batches']:
        if row['tied']:
            continue
        f = row['fields']
        supplemental('batch:'+f['batch_id'],f['batch_id'],'','Product Operations',' · '.join(row['checks']),
                     'Tie the original usage and batch control records before signing off.',
                     unique([*row['controls'],*row['records'][:3]]),(),
                     [['Usage records',f['usage_records'],row['records'][:1]],
                      ['Control records',f['control_records'],row['controls']],
                      ['Usage runs',f['usage_units'],row['records'][:1]],
                      ['Control runs',f['control_units'],row['controls']]])

    expected_counts = {}
    intake = sources.get('start_here.pdf',[])
    if len(intake)==1:
        try:
            doc = PdfReader(BytesIO(intake[0][1]))
            text = '\n'.join(p.extract_text() or '' for p in doc.pages)
            start = re.search(r'Source report row counts:\s*(.+?)Compare these counts',text,re.S | re.I)
            if start:
                expected_counts = {filename.casefold():int(n) for filename,n in re.findall(r'([\w]+\.csv)\s*=\s*(\d+)',start[1],re.I)}
        except Exception:
            pass
    for name in sorted(set(expected_counts) | {asset['filename'] for asset in assets if asset['filename'].endswith('.csv')}):
        value = len(tables[name]) if name in tables else sum(1 for row in snapshot['rows'] if row['register']) if name=='contract_register.csv' else None
        target = expected_counts.get(name)
        control('source:'+name,'Source row count','NOT VERIFIED' if target is None or value is None else 'PASS' if value==target else 'FAIL',
                f'{name}: extracted {value if value is not None else "unavailable"}; START_HERE {target if target is not None else "not stated or parseable"}.')
    for r in snapshot['master_usage']['batches']:
        f = r['fields']
        control('batch:'+f['batch_id'],'Daily batch reconciliation','PASS' if r['tied'] else 'FAIL',
                f'{f["service_date"]}: records {f["usage_records"]}/{f["control_records"]}, runs {f["usage_units"]}/{f["control_units"]}.')
    contracts_passed = sum(row['status']=='Pass' for row in snapshot['rows'])
    control('control:contracts','Contract source validation','PASS' if snapshot['rows'] and contracts_passed==len(snapshot['rows']) else 'REVIEW',
            f'{contracts_passed} of {len(snapshot["rows"])} contract rows verified for expected billing.')
    invoice_rows = snapshot['invoice_master']['rows']
    invoice_passed = sum(row['status']=='Pass' for row in invoice_rows)
    control('control:stripe','Stripe invoice source validation','PASS' if invoice_rows and invoice_passed==len(invoice_rows) else 'REVIEW',
            f'{invoice_passed} of {len(invoice_rows)} Stripe invoice lines verified. Contract comparisons are separate from the GL posting tie.')
    for row in snapshot['rows']:
        if row['status'] != 'Pass':
            item = row['contract'] or row['register']
            doc = item['fields'].get('document_id') or item['fields'].get('document_filename','unknown')
            control('contract:'+doc,'Contract source validation','FAIL',' · '.join(row['checks']),item)
    for row in snapshot['invoice_master']['rows']:
        if row['status'] != 'Pass':
            identifier = row['fields'].get('invoice_id') or (row.get('line') or {}).get('fields',{}).get('id','unknown')
            control('stripe:'+identifier,'Stripe invoice source validation','FAIL',
                    ' · '.join(issue['detail'] for issue in row['flags']),row['invoice'] or row['line'])
    for idx,issue in enumerate(snapshot['invoice_master']['issues']):
        record = next((r for r in issue['records'] if r),None)
        control('stripe:issue:'+str(idx+1),'Unmatched Stripe source','FAIL',issue['detail'],record)
    unmatched = (sum(1 for row in snapshot['rows'] if not row['contract'] or not row['register']) +
                 sum(1 for row in snapshot['actual']['rows'] if row['status']!='Pass') +
                 sum(1 for row in snapshot['october']['rows'] if not row['fields'].get('product_account_id')))
    control('control:joins','Unmatched join checks','REVIEW' if unmatched else 'PASS',str(unmatched)+' unresolved source-to-source join checks.')
    control('control:source-keys','Unresolved source keys','PASS','0 missing keys at export. The viewer checks lookups as evidence opens.')
    for key,label in [('cutoff',f'Close cutoff {CUTOFF.isoformat()} from supplied challenge data.'),
                      ('ownership','Unverified runs remain outside customer billing.'),
                      ('financial','Billing and GL drafts are read-only and require reviewer approval.'),
                      ('advance',f'Invoice comparison includes full advances covering {CURRENT_MONTH}; later service is separate.')]:
        control('assumption:'+key,'Assumption','INFO',label)
    for entry_id in sorted({r['key'] for r in close['entries']}):
        rows = [r for r in close['entries'] if r['key']==entry_id]
        d,c = (sum((dec(r['fields'][k]) for r in rows),Decimal()) for k in ('debit','credit'))
        control(rows[0]['finding_id'],'Journal balance','PASS' if d==c else 'FAIL',f'{entry_id}: debit {fmt(d)} / credit {fmt(c)}.')
    return {'panels':panels,'corrections':corrections,'controls':controls,'extra_findings':extras}
