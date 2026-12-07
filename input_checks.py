"""Validate export headers and identify situations outside the active rules."""
import csv
import io
from collections import Counter, defaultdict
from datetime import timedelta

from close_period import START, END

INVOICE_STATUSES = {'paid','open','void','uncollectible','draft'}
CREDIT_STATUSES = {'issued','void'}

COLUMNS = {
    'salesforce_accounts.csv': 'AccountId,AccountName,StripeCustomerId__c,NetSuiteCustomerInternalId__c',
    'product_account_mapping.csv': 'product_account_id,salesforce_account_id,effective_from,effective_to',
    'product_usage.csv': 'record_id,product_account_id,sku,service_date,units,ingested_at,record_status,replaces_record_id,batch_id',
    'usage_batch_controls.csv': 'service_date,batch_id,distinct_active_record_count,active_units_total,extracted_at',
    'stripe_invoices.csv': 'id,number,customer_id,status,created,finalized_at,currency,subtotal,total_discount_amount,total',
    'stripe_invoice_lines.csv': 'id,invoice_id,description,quantity,unit_amount_decimal,amount,discount_amount,period_start,period_end,product_id',
    'stripe_credit_notes.csv': 'id,number,invoice_id,customer_id,status,created,voided_at,currency,amount',
    'stripe_credit_note_lines.csv': 'id,credit_note_id,invoice_line_item_id,amount,quantity,service_start,service_end_exclusive',
    'netsuite_gl_detail.csv': 'Internal ID,Line ID,Transaction Type,Document Number,Date,Posting Period,Account Number,Customer Internal ID,Debit,Credit,Memo,External Source ID,Revenue Plan ID,Created At',
    'netsuite_revenue_plan_detail.csv': 'Revenue Plan ID,Revenue Element ID,Customer Internal ID,Source Document ID,Recognition Start,Recognition End Exclusive,Posting Period,Planned Amount,Recognized Amount,Journal Internal ID',
    'netsuite_opening_balances.csv': 'Customer Internal ID,Account Number,As Of Date,Debit Balance,Credit Balance',
}


def input_guard(sources, register_present, contract_present):
    failures = []
    for name in [*COLUMNS, 'billing_followups.pdf']:
        matches = sources.get(name, [])
        if len(matches) != 1:
            failures.append(f'{"Missing required file" if not matches else "Multiple required files"} · {name}')
        elif name in COLUMNS:
            try:
                reader = csv.DictReader(io.StringIO(matches[0][1].decode('utf-8-sig'), newline=''))
                headers = reader.fieldnames or []
                absent = sorted(set(COLUMNS[name].split(',')) - set(headers))
                failures.extend(f'Missing required column · {name} · {column}' for column in absent)
                if len(headers) != len(set(headers)):
                    failures.append(f'Duplicate columns · {name}')
                if name == 'product_usage.csv' and not absent:
                    dates = [row.get('service_date') or '' for row in reader]
                    if not any(START.isoformat() <= day < END.isoformat() for day in dates):
                        failures.append(f'No usage for the configured close period · {START:%B %Y}')
            except (UnicodeError, csv.Error) as error:
                failures.append(f'Unreadable export · {name} · {error}')
    if not register_present:
        failures.append('Missing usable required file · contract register')
    if not contract_present:
        failures.append('Missing usable required file · executed contracts')
    return failures


def period_warnings(sources):
    matches = sources.get('usage_batch_controls.csv',[])
    if len(matches) != 1:
        return []
    rows = csv.DictReader(io.StringIO(matches[0][1].decode('utf-8-sig'),newline=''))
    dates = {row.get('service_date') for row in rows}
    missing = [(START+timedelta(days=offset)).isoformat() for offset in range((END-START).days)
               if (START+timedelta(days=offset)).isoformat() not in dates]
    return ['Missing daily batch controls for selected month · '+', '.join(missing)] if missing else []


def review_scope(snapshot, tables):
    accounts = tables['salesforce_accounts.csv']
    names = {r['fields']['AccountName'] for r in accounts if r['fields']['AccountName']}
    by_stripe = {r['fields']['StripeCustomerId__c']:r['fields']['AccountName'] for r in accounts}
    models = defaultdict(list)
    for row in snapshot['october']['rows']:
        fields = row['fields']
        models[fields.get('customer_name','')].append(row)
    exceptions = {}

    def flag(key, reason, name='', record=None, hold=False):
        item = exceptions.setdefault((key,reason), {'label':key,'customer':name,'reason':reason,'records':[],'hold':hold})
        if record and len(item['records']) < 3:
            item['records'].append(record)

    for name in names:
        if not any(row['fields'].get('document_id') for row in models[name]):
            flag(name,'Customer has no applicable contract.',name)
    for row in models['']:
        product = row['fields'].get('product_account_id') or 'Blank product ID'
        flag(product,'Product usage has no verified customer mapping.',record=next(iter(row['usage']),None))
    for filename, statuses in [('stripe_invoices.csv',INVOICE_STATUSES),('stripe_credit_notes.csv',CREDIT_STATUSES)]:
        for row in tables[filename]:
            f = row['fields']
            key, name = f.get('number') or f['id'], by_stripe.get(f['customer_id'],'')
            if f['status'] not in statuses:
                flag(key,f'Unknown {filename} status: {f["status"] or "(blank)"}.',name,row,hold=True)
            if f['currency'].lower() != 'usd':
                flag(key,f'Currency {f["currency"] or "(blank)"} is outside USD rules.',name,row,hold=True)
    contracts = [row['contract'] for row in snapshot['rows'] if row['contract']]
    amendments = [row for row in contracts if row['fields'].get('document_type') == 'amendment']
    for row in snapshot['rows']:
        doc, reg = row['contract'], row['register']
        error = (doc or {}).get('error','')
        if 'Unrecognized amendment term' in error:
            fields = (reg or {}).get('fields',{})
            name = next((a['fields']['AccountName'] for a in accounts
                         if a['fields']['AccountId'] == fields.get('salesforce_account_id')), '')
            flag(fields.get('document_id') or doc['fields']['document_filename'],error,name,doc,hold=True)
    terms = defaultdict(list)
    for row in snapshot['rows']:
        contract, register = row['contract'], row['register']
        if contract and register and contract['fields'].get('document_type') == 'order_form':
            terms[register['fields']['salesforce_account_id']].append(contract['fields'])
    account_names = {r['fields']['AccountId']:r['fields']['AccountName'] for r in accounts}
    usage = snapshot['master_usage']['records']
    for row in usage:
        f = row['fields']
        day, product = f['service_date'], f['product_account_id']
        if not START.isoformat() <= day < END.isoformat() or f['disposition'].startswith('Excluded'):
            continue
        if not row['accounts']:
            flag(product or 'Blank product ID','Product usage has no verified customer mapping.',record=row['records'][0])
            continue
        sf = row['accounts'][0]['fields']['AccountId']
        if terms[sf] and not any(t.get('effective_from','') <= day <= t.get('effective_to','') for t in terms[sf]):
            flag(product,'Usage service date is outside the contract term.',account_names[sf],row['records'][0],hold=True)
    coverage = [
        ('Mid-month amendment', any(START.isoformat() < r['fields']['effective_from'] < END.isoformat() for r in amendments)),
        ('Duplicate usage', any(len(r['records']) > 1 and r['fields']['disposition']=='Included' for r in usage)),
        ('Approved credit', any(float(r.get('approved_usage_credit') or 0)>0 for group in models.values() for r in group)),
        ('Void credit', any(r['fields']['status']=='void' for r in tables['stripe_credit_notes.csv'])),
        ('Unverified workspace', bool(models[''])),
        ('Two product accounts per customer', any(', ' in r['fields'].get('product_account_id','') for group in models.values() for r in group)),
        ('Two amendments on one contract', any(n>1 for n in Counter(r['fields'].get('supersedes_document_id') for r in amendments).values())),
        ('Restated usage records', any(r['fields'].get('replaces_record_id') for r in tables['product_usage.csv'])),
        ('Contract ending mid-month', any(START.isoformat() <= r['fields'].get('effective_to','') < END.isoformat() and
                                          r['fields']['effective_to'] != (END-timedelta(days=1)).isoformat() for r in contracts)),
    ]
    lines = {r['fields']['id']:r['fields'] for r in tables['stripe_invoice_lines.csv']}
    issued = {r['fields']['id'] for r in tables['stripe_credit_notes.csv'] if r['fields']['status']=='issued'}
    coverage.append(('Partial credit note',any(
        f['credit_note_id'] in issued and (line := lines.get(f['invoice_line_item_id'])) and
        f['amount'].isdigit() and line['amount'].isdigit() and 0 < int(f['amount']) < int(line['amount'])
        for r in tables['stripe_credit_note_lines.csv'] for f in [r['fields']])))
    return {'customers':sorted(names | {name for name in models if name}), 'exceptions':list(exceptions.values()),
            'coverage':coverage}
