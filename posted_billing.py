"""Build the Stripe-to-NetSuite posting worklist directly from the exports."""
from collections import defaultdict
from close_period import OCT, NOV, END, CURRENT_LABEL, NEXT_LABEL, CURRENT_MONTH
from decimal import Decimal

from actual import GL, amount, dec, fmt, keyed, timestamp_ok, unique
from invoice import STRIPE
from input_checks import INVOICE_STATUSES, CREDIT_STATUSES


def posted_billing(tables, messages, validated):
    required = STRIPE | {GL, 'salesforce_accounts.csv'}
    missing = sorted(required - tables.keys())
    if missing:
        return {'rows': [], 'issues': ['Missing ' + name for name in missing]}

    headers = keyed(tables['stripe_invoices.csv'], 'id')
    validated_invoices = defaultdict(list)
    validated_credits = defaultdict(list)
    credit_flags = defaultdict(list)
    for item in validated['rows']:
        if not item.get('invoice'):
            continue
        validated_invoices[item['fields']['invoice_id']].append(item)
        for credit in item.get('credits',[]):
            validated_credits[credit['note']['fields']['id']].append((item,credit))
        for issue in item.get('source_flags',[]):
            for record in issue['records']:
                if record['fields'].get('id','').startswith('cn_'):
                    credit_flags[record['fields']['id']].append(issue['detail'])
    notes = keyed(tables['stripe_credit_notes.csv'], 'id')
    accounts = keyed(tables['salesforce_accounts.csv'], 'StripeCustomerId__c')
    accounts_ns = keyed(tables['salesforce_accounts.csv'], 'NetSuiteCustomerInternalId__c')
    gl = [r for r in tables[GL] if timestamp_ok(r['fields'].get('Created At'))
          and r['fields']['Posting Period'] in {CURRENT_LABEL,NEXT_LABEL}]
    postings = keyed(gl, 'External Source ID')
    comparison, scoped, scoped_offsets = [], {}, {}
    consumed = set()

    def add(name, number, activity, stripe, gl_amount, date, records, checks, basis, context=(), source_id=''):
        delta = stripe-gl_amount if stripe is not None and gl_amount is not None else None
        status = 'Fail' if checks or delta else 'Unresolved' if delta is None else 'Pass'
        if delta and not checks:
            checks = [f'Stripe and NetSuite receivables differ by USD {fmt(delta)}.']
        comparison.append({'status':status,'source_id':source_id,
            'fields':{'status':status,'customer_name':name,'number':number,'activity':activity,
                      'posting_date':date,'stripe_amount':fmt(stripe),'gl_amount':fmt(gl_amount),'difference':fmt(delta)},
            'checks':checks,'records':unique(records),'basis':basis,'context':list(context)})

    def identity(customer):
        rows = accounts.get(customer,[])
        if len(rows) != 1:
            return '', '', None
        account = rows[0]
        return account['fields']['AccountName'], account['fields']['NetSuiteCustomerInternalId__c'], account

    def followup(name, identifier):
        return [ref for ref, message in messages.items() if
                identifier and identifier in message['text'] or
                name and name.split(',')[0].casefold() in message['text'].casefold()]

    def in_scope_november(children):
        return any(r['fields'].get('period_start','')[:7] == OCT and
                   r['fields'].get('period_end','')[:10] <= END.isoformat() for r in children)

    def posting_check(identifier, ns, kind, period, offsets, stripe_total):
        source_gl = postings.get(identifier,[])
        eligible = [r for r in source_gl if r['fields']['Transaction Type'] == kind
                    and r['fields']['Posting Period'] == period]
        consumed.update((r['source'],r['line']) for r in source_gl)
        errors = []
        if not eligible and stripe_total:
            errors.append('No matching NetSuite receivable posted for this Stripe source ID and period.')
        if source_gl != eligible:
            errors.append('The Stripe source ID also appears in a different GL period or transaction type.')
        if not ns or any(r['fields']['Customer Internal ID'] != ns for r in eligible):
            errors.append('The Stripe customer does not tie to a unique NetSuite customer on the posting.')
        is_invoice = kind == 'Invoice'
        for code, target in offsets.items():
            recorded = amount(eligible,code,not is_invoice)
            if recorded != target:
                errors.append(f'GL account {code} records USD {fmt(recorded)}; Stripe lines support USD {fmt(target)}.')
        if any(r['fields']['Account Number'] not in {'1100',*offsets} for r in eligible):
            errors.append('The posting contains an unexpected offset account.')
        return amount(eligible,'1100',is_invoice), source_gl, errors

    for identifier, records in headers.items():
        item = records[0]
        h = item['fields']
        finalized = h.get('finalized_at','')
        month = finalized[:7]
        checked = validated_invoices[identifier]
        children = unique(r['line'] for r in checked if r.get('line'))
        if not timestamp_ok(finalized) or not (month == OCT or month == NOV and in_scope_november(children)):
            continue
        name, ns, account = identity(h['customer_id'])
        if h.get('status') not in INVOICE_STATUSES or h.get('currency','').lower() != 'usd':
            refs = postings.get(identifier,[])
            consumed.update((r['source'],r['line']) for r in refs)
            add(name,h['number'],'Stripe invoice to GL',None,None,finalized[:10],
                [*records,*children,*refs,account],['Unknown Stripe invoice status or non-USD currency.'],
                'Needs review: no rule',source_id=identifier)
            continue
        pending_status = h.get('status') in {'draft','void'}
        if pending_status and not postings.get(identifier):
            continue
        total = Decimal(0) if pending_status else dec(h['total'])/100
        offsets = defaultdict(Decimal)
        line_accounts = {}
        for child in children:
            f = child['fields']
            code = '2200' if f['product_id'] == 'prod_platform' else (
                '4010' if month == OCT and f['period_start'][:7] == OCT else '1150')
            if f['product_id'] not in {'prod_platform','prod_workflow_run'}:
                code = ''
            offsets[code] += Decimal(0) if pending_status else (dec(f['amount'])-dec(f['discount_amount']))/100
            line_accounts[f['id']] = code
        scoped[identifier] = item
        scoped_offsets[identifier] = line_accounts
        posted, gl_rows, errors = posting_check(identifier,ns,'Invoice',CURRENT_LABEL if month == OCT else NEXT_LABEL,offsets,total)
        errors.extend(dict.fromkeys(issue['detail'] for row in checked for issue in row.get('source_flags',[])))
        if '' in offsets:
            errors.append('Stripe invoice line has an unknown product.')
        if pending_status and gl_rows:
            errors.append(f'Stripe status is {h["status"]} but NetSuite contains a posting.')
        add(name,h['number'],'Stripe invoice to GL',total,posted,finalized[:10],
            [*records,*children,*gl_rows,account],errors,
            'Match Stripe invoice ID to GL External Source ID. Compare the Stripe invoice total to the NetSuite 1100 receivable debit and verify the offset by Stripe line product and service period.',
            followup(name,identifier) if errors else (),source_id=identifier)

    for identifier, records in notes.items():
        note = records[0]['fields']
        invoice_id = note['invoice_id']
        if invoice_id not in scoped or not timestamp_ok(note.get('created')):
            continue
        name, ns, account = identity(note['customer_id'])
        created = note['created']
        if created[:7] not in {OCT,NOV}:
            continue
        if note.get('status') not in CREDIT_STATUSES or note.get('currency','').lower() != 'usd':
            refs = postings.get(identifier,[])
            consumed.update((r['source'],r['line']) for r in refs)
            add(name,note['number'],'Stripe credit note to GL',None,None,created[:10],
                [*records,*refs,account],['Unknown Stripe credit status or non-USD currency.'],
                'Needs review: no rule',source_id=identifier)
            continue
        void_at_cutoff = note['status']=='void' and (not note['voided_at'] or timestamp_ok(note['voided_at']))
        issued = note['status']=='issued' or note['status']=='void' and not void_at_cutoff
        total = dec(note['amount'])/100 if issued else Decimal(0)
        errors = list(dict.fromkeys(credit_flags[identifier]))
        links = validated_credits[identifier]
        offsets = defaultdict(Decimal)
        originals, children = [], []
        for item, credit in links:
            original = item['line']
            code = scoped_offsets[invoice_id].get(original['fields']['id'],'')
            children.append(credit['line'])
            originals.append(original)
            if code and credit['valid'] and issued:
                offsets[code] += dec(credit['line']['fields']['amount'])/100
        if not links:
            errors.append('No validated original invoice line for this Stripe credit.')
        posted, gl_rows, posting_errors = posting_check(identifier,ns,'Credit Memo',
            CURRENT_LABEL if created[:7] == OCT else NEXT_LABEL,offsets,total)
        if void_at_cutoff and gl_rows:
            posting_errors.append('The voided Stripe credit has a NetSuite posting.')
        add(name,note['number'],'Stripe credit note to GL',-total,-posted,created[:10],
            [*records,*children,scoped[invoice_id],*originals,*gl_rows,account],errors+posting_errors,
            'Match Stripe credit-note ID to GL External Source ID and verify links to the original invoice lines. Issued credits reduce receivables; a voided credit is zero.',
            followup(name,identifier),source_id=identifier)

    remaining = defaultdict(list)
    for r in gl:
        f = r['fields']
        if (r['source'],r['line']) in consumed or f['Transaction Type'] not in {'Invoice','Credit Memo'}:
            continue
        if (f['Posting Period']==CURRENT_LABEL or
                f['Posting Period']==NEXT_LABEL and
                (f['Document Number'].startswith(f'RC-{END:%y%m%d}-') and f['Document Number'].endswith('-U')
                 or f'{CURRENT_MONTH}-service' in f['Memo'])):
            remaining[f['Internal ID']].append(r)
    for records in remaining.values():
        f = records[0]['fields']
        is_invoice = f['Transaction Type']=='Invoice'
        sf = accounts_ns.get(f['Customer Internal ID'],[])
        name = sf[0]['fields']['AccountName'] if len(sf)==1 else f['Customer Internal ID']
        add(name,f['Document Number'],'NetSuite posting without matched Stripe source',Decimal(),amount(records,'1100'),
            f['Date'],[*records,*sf],['No in-scope Stripe source matched this GL transaction.'],
            'NetSuite invoice or credit memo is visible in the GL export. Its External Source ID has no in-scope Stripe match.',
            followup(name,f['External Source ID']))
    return {'rows':comparison,'issues':[i['detail'] for i in validated['issues']],
            'invoice_checks':{
                key: list(dict.fromkeys(issue['detail'] for r in items for issue in r.get('contract_flags',[])))
                for key,items in validated_invoices.items()
                if any(r.get('contract_flags') for r in items)
            }}
