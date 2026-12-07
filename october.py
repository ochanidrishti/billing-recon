"""Salesforce validation and viewer-facing October billing calculations."""
import csv
import io
import re
from collections import Counter, defaultdict
from close_period import OCT as MONTH, START, END, CURRENT_MONTH
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from pypdf import PdfReader
from invoice import STRIPE, invoice_master
from actual import ACTUAL_SOURCES, october_actual
from review_context import workspace_leads
from posted_billing import posted_billing
from master_usage import master_usage
from input_checks import review_scope
from rules_trail import rules_trail
from close_actions import prepare_close
from close_report import report

DAYS = (END - START).days
CENT = Decimal('.01')
SOURCE_NAMES = {'salesforce_accounts.csv', 'product_account_mapping.csv', 'product_usage.csv',
                'usage_batch_controls.csv', 'billing_followups.pdf', 'start_here.pdf'} | STRIPE | ACTUAL_SOURCES


def rounded(value, unit=CENT):
    return value.quantize(unit, rounding=ROUND_HALF_UP)


def asset(snapshot, name, data):
    import base64
    index = len(snapshot['assets'])
    snapshot['assets'].append({'id': index, 'name': name, 'filename': name.rsplit('/', 1)[-1],
                               'data': base64.b64encode(data).decode()})
    return index


def read_sources(snapshot, sources):
    tables, messages = {}, {}
    for filename in sorted(SOURCE_NAMES):
        matches = sources.get(filename, [])
        if len(matches) != 1:
            if matches:
                snapshot['errors'].append(f'Ambiguous source — multiple {filename} files.')
            continue
        name, data = matches[0]
        source = asset(snapshot, name, data)
        try:
            if filename.endswith('.csv'):
                reader = csv.DictReader(io.StringIO(data.decode('utf-8-sig'), newline=''))
                tables[filename] = [{'fields': fields, 'source': source, 'line': line}
                                    for line, fields in enumerate(reader, 2)]
            elif filename == 'billing_followups.pdf':
                pages = [page.extract_text() for page in PdfReader(io.BytesIO(data)).pages]
                text = re.sub(r'RelayCloud \| Fictional challenge material \| Page \d+ of \d+', '', '\n'.join(pages))
                for match in re.finditer(r'(?ms)^(MSG-\d{4}-\d+)\s*\|.*?(?=^MSG-\d{4}-\d+\s*\||\Z)', text):
                    page = next((i for i, page_text in enumerate(pages, 1) if match[1] in page_text), 1)
                    messages[match[1]] = {'source': source, 'page': page, 'text': match[0].strip()}
        except (ValueError, OSError, csv.Error) as error:
            snapshot['errors'].append(f'{name} — {error}')
    return tables, messages


def group(records, key):
    indexed = defaultdict(list)
    for record in records:
        indexed[record['fields'].get(key, '')].append(record)
    return indexed


def message_context(messages, account='', product=''):
    short = account.split(',')[0].strip().casefold()
    return [key for key, message in messages.items()
            if short and short in message['text'].casefold() or product and product in message['text']]


def check_salesforce(snapshot, accounts, messages):
    for row in snapshot['rows']:
        contract, register = row['contract'], row['register']
        fields = register['fields'] if register else {}
        ident = fields.get('salesforce_account_id', '')
        hits = accounts.get(ident, []) if ident else []
        row['salesforce'] = hits[0] if len(hits) == 1 else None
        pdf_name = contract['fields'].get('customer_name', '') if contract else ''
        if register and len(hits) != 1:
            row['checks'].append('Salesforce account ID has no unique Salesforce account detail')
        elif contract and register and pdf_name != hits[0]['fields'].get('AccountName'):
            row['checks'].append('Contract account name differs from Salesforce account detail')
        refs = re.findall(r'MSG-\d{4}-\d+', fields.get('approval_reference', ''))
        row['context'] = message_context(messages, pdf_name)
        row['approvals'] = [key for key in refs if key in messages]
        if fields.get('approval_reference') and (
            not refs or any(key not in messages or key not in row['context'] for key in refs)
        ):
            row['checks'].append('Register approval reference does not resolve to a follow-up for this account')
        row['status'] = 'Fail' if row['checks'] else 'Pass'


def billing_usage(validated, tables, messages):
    """Select the period's billable usage from the shared usage checks."""
    maps = group(tables.get('product_account_mapping.csv', []), 'product_account_id')
    accepted, held = defaultdict(list), defaultdict(list)
    issues = [{'detail':detail,'records':[],'context':[]} for detail in validated['issues']]
    for row in sorted(validated['records'],key=lambda row:(row['records'][0]['source'],row['records'][0]['line'])):
        fields = row['fields']
        day, product = fields['service_date'], fields['product_account_id']
        if not day.startswith(MONTH):
            continue
        disposition = fields['disposition']
        if disposition.startswith('Excluded'):
            continue
        owner = row['accounts']
        if disposition == 'Included' and row['valid_batch_id'] and len(owner) == 1:
            accepted[owner[0]['fields']['AccountId']].append(row['records'][0])
        else:
            held[product].extend(row['records'][:1] if disposition == 'Included' else row['records'])
        for detail in row['checks']:
            issue = {
                'detail':f'{product} · {detail}', 'records':row['records'], 'product':product,
                'context':message_context(messages,fields['customer_name'],product),
            }
            if owner or disposition != 'Included' or not row['valid_batch_id']:
                issues.append(issue)
    for row in validated['batches']:
        fields = row['fields']
        if not fields['service_date'].startswith(MONTH) or row['tied']:
            continue
        issues.append({
            'detail':f'{fields["batch_id"]} · '+ ' '.join(row['checks']),
            'records':row['controls'] or row['records'][:1],
            'service_date':fields['service_date'], 'context':[],
        })
    for product in held:
        if not any(r['fields'].get('salesforce_account_id') for r in maps[product]):
            issues.append({'detail':f'{product} has no verified Salesforce account','records':maps[product],
                           'product':product,'context':message_context(messages,product=product)})
    return maps, accepted, held, issues


def billing(snapshot, tables, accounts, messages):
    maps, usage, held, issues = billing_usage(snapshot['master_usage'], tables, messages)
    originals, amendments = [], defaultdict(list)
    for row in snapshot['rows']:
        fields = (row['contract'] or {}).get('fields', {})
        if not fields or not row['register']:
            continue
        if fields.get('document_type') == 'amendment':
            amendments[fields.get('supersedes_document_id')].append(row)
        elif fields.get('document_type') == 'order_form':
            originals.append(row)
    active_accounts = Counter((row['register']['fields'].get('salesforce_account_id','')
                               for row in originals if row['contract']['fields']['effective_from'] < END.isoformat()
                               and row['contract']['fields']['effective_to'] >= START.isoformat()))
    result = []
    for row in originals:
        base = row['contract']['fields']
        name, doc = base['customer_name'], base['document_id']
        sf = row['register']['fields'].get('salesforce_account_id','')
        context = message_context(messages, name)
        first = max(START, date.fromisoformat(base['effective_from']))
        end = min(END, date.fromisoformat(base['effective_to']) + timedelta(days=1))
        if first >= end:
            continue
        days = [first + timedelta(days=i) for i in range((end-first).days)]
        changes = [change for change in amendments[doc]
                   if change['contract']['fields']['effective_from'] < END.isoformat()
                   and change['contract']['fields']['effective_to'] >= START.isoformat()]
        changes.sort(key=lambda change: change['contract']['fields']['effective_from'])
        documents = [row['contract'], *(change['contract'] for change in changes)]
        eligible_ids = {product for product, records in maps.items() for record in records
                        if product and record['fields'].get('salesforce_account_id') == sf and sf
                        and record['fields'].get('effective_from','') < end.isoformat()
                        and (not record['fields'].get('effective_to') or first.isoformat() < record['fields']['effective_to'])}
        mapping = [r for product in sorted(eligible_ids) for r in maps[product]]
        records = [r for r in usage[sf] if first.isoformat() <= r['fields']['service_date'] < end.isoformat()]
        for r in usage[sf]:
            if r not in records:
                issues.append({'detail': f'{name} has usage outside its {CURRENT_MONTH} contract service days.',
                               'records':[r], 'context': context})
        approval = list(dict.fromkeys(key for line in [row,*changes] for key in line['approvals']))
        credit = Decimal(0)
        for key in context:
            message = messages[key]['text']
            authorized = re.search(fr'Approved:\s*reduce .*?{CURRENT_MONTH} usage consideration by USD ([\d,]+(?:\.\d+)?)',
                                   message, re.S | re.I)
            if authorized:
                credit += Decimal(authorized[1].replace(',',''))
                approval.append(key)
        fields = {'customer_name':name, 'document_id':doc, 'product_account_id':', '.join(sorted(eligible_ids)),
                  'month':MONTH,'Billing_type':base.get('Billing_type',''),'approval_reference':', '.join(approval)}
        notes = []
        if not eligible_ids:
            notes.append('No active product account ID ties back to this Salesforce customer. Usage and total billing are undetermined.')
        if 'product_usage.csv' not in tables:
            notes.append('Product usage source is missing.')
        if eligible_ids and not records and 'product_usage.csv' in tables:
            notes.append(f'No eligible {CURRENT_MONTH} usage records were found. Usage and total billing are undetermined.')
        if any(held.get(product) for product in eligible_ids):
            notes.append('One or more usage records for this customer are held for review.')
        blocked = (row['status'] != 'Pass' or any(change['status'] != 'Pass' for change in changes)
                   or active_accounts[sf] > 1)
        if blocked:
            notes.append('Contract or Salesforce linkage requires review before billing this customer.')
        formulas = {}
        if not blocked:
            selected = [next((d['fields'] for d in reversed(documents[1:])
                              if d['fields']['effective_from'] <= day.isoformat() <= d['fields']['effective_to']),
                             base) for day in days]
            allowance_terms = Counter(int(f['included_runs']) for f in selected)
            annual_terms = Counter(Decimal(f['subscription_fee']) for f in selected)
            rates = set(Decimal(f['overage_fee_per_run']) for f in selected)
            included = int(rounded(Decimal(sum(r*n for r,n in allowance_terms.items())) / DAYS, Decimal(1)))
            subscription = rounded(sum((r*n for r,n in annual_terms.items()), Decimal(0)) / 365)
            fields.update(included_runs=str(included), subscription_fee=f'{subscription:.2f}')
            formulas['included_runs'] = f'ROUND_HALF_UP(({terms_expression(allowance_terms)}) ÷ {DAYS}, 0) = {included}'
            formulas['subscription_fee'] = f'ROUND_HALF_UP(({terms_expression(annual_terms)}) ÷ 365, 2) = USD {subscription:.2f}'
            if len(rates) == 1:
                rate = next(iter(rates))
                fields['overage_fee_per_run'] = str(rate)
            else:
                notes.append(f'{CURRENT_MONTH} spans multiple overage rates. Overage billing is undetermined.')
            if records:
                total_units = sum(int(r['fields']['units']) for r in records)
                excess = max(total_units - included, 0)
                fields.update(total_usage=str(total_units), excess_runs=str(excess))
                formulas['total_usage'] = f'SUM(eligible {CURRENT_MONTH} units across verified product accounts) = {total_units:,} from {len(records)} records'
                formulas['excess_runs'] = f'MAX({total_units} total usage − {included} included runs, 0) = {excess}'
                if len(rates) == 1:
                    overage = rounded(excess * rate)
                    fields['overage_billing'] = f'{overage:.2f}'
                    formulas['overage_billing'] = f'ROUND_HALF_UP({excess} × USD {rate}, 2) = USD {overage:.2f}'
                    if not notes:
                        monthly = base['Billing_type'] == 'Monthly'
                        total = (subscription if monthly else Decimal(0)) + overage - credit
                        fields['total_billing'] = f'{total:.2f}'
                        base_term = f'USD {subscription:.2f} monthly subscription + ' if monthly else ''
                        credit_term = f' − USD {credit:.2f} approved usage credit' if credit else ''
                        formulas['total_billing'] = f'{base_term}USD {overage:.2f} overage{credit_term} = USD {total:.2f}'
                        if not monthly:
                            formulas['total_billing'] += ' · annual subscription prepaid'
        row_issues = [item for item in issues if item.get('product') in eligible_ids or
                      item.get('service_date') and any(r['fields']['service_date'] == item['service_date'] for r in records)]
        result.append({'status':'Fail' if notes or row_issues else 'Pass', 'flags':row_issues, 'fields':fields,'formulas':formulas,'contracts':documents,'register':row['register'],
                       'salesforce':row['salesforce'],'mapping':mapping,'usage':records,
                       'approvals':approval,'context':context,'notes':notes,'approved_usage_credit':str(credit)})
        for note in notes:
            issues.append({'detail': f'{name} · {note}', 'records': mapping, 'context':context})
    unassigned = []
    for product, records in sorted(held.items()):
        units = sum(int(r['fields']['units']) for r in records if re.fullmatch(r'\d+',r['fields'].get('units','')))
        context = message_context(messages, product=product)
        issues.append({'detail': f'{product or "Blank product ID"} · {len(records)} held {CURRENT_MONTH} records, {units:,} reported units.',
                       'records': [*maps[product],*records], 'context':context})
        unassigned.append(product)
    for product in unassigned:
        records = held[product]
        mappings = maps[product]
        context = message_context(messages, product=product)
        owner_verified = bool(product and any(
            row['fields'].get('salesforce_account_id') in accounts
            for row in mappings if row['fields'].get('salesforce_account_id')))
        if owner_verified:
            continue
        units = sum(int(r['fields']['units']) for r in records if re.fullmatch(r'\d+',r['fields'].get('units','')))
        flags = [item for item in issues if item['detail'].startswith(product)] if product else []
        result.append({'status':'Fail','flags':flags,'fields':{'product_account_id':product,'month':MONTH,
                       'total_usage':str(units)},'formulas':{'total_usage':f'SUM(held {CURRENT_MONTH} usage units) = {units:,}. Ownership unverified.'},
                       'contracts':[],'register':None,'salesforce':None,'mapping':mappings,'usage':records,
                       'approvals':[],'context':context,'notes':['No verified customer account or contract document ID. Usage held outside customer billings.']})
    for sf, records in usage.items():
        if not records or active_accounts[sf]:
            continue
        customer = accounts[sf][0]['fields']['AccountName']
        product_ids = sorted({r['fields']['product_account_id'] for r in records})
        context = message_context(messages, customer)
        units = sum(int(r['fields']['units']) for r in records)
        note = f'No active {CURRENT_MONTH} contract document ID. Usage held outside customer billings.'
        mappings = [record for product in product_ids for record in maps[product]]
        issue = {'detail':f'{customer} · {note}', 'records':[*mappings,*records],'context':context}
        issues.append(issue)
        result.append({'status':'Fail','flags':[issue],'fields':{'customer_name':customer,
                       'product_account_id':', '.join(product_ids),'month':MONTH,'total_usage':str(units)},
                       'formulas':{'total_usage':f'SUM({CURRENT_MONTH} units without an active contract) = {units:,}.'},
                       'contracts':[],'register':None,'salesforce':accounts[sf][0],'mapping':mappings,
                       'usage':records,'approvals':[],'context':context,'notes':[note]})
    supported = sum((Decimal(row['fields']['total_billing']) for row in result
                     if 'total_billing' in row['fields']), Decimal(0))
    return {'rows':result,'issues':issues,'supported_total':f'{supported:.2f}','held_workspaces':unassigned}


def terms_expression(terms):
    return ' + '.join(f'{rate} × {days} days' for rate, days in terms.items())


def enrich(snapshot, sources):
    guard = snapshot.get('input_checks',{})
    controls = [{'finding_id':'input:'+str(index),'control':'Input guard','status':'FAIL','detail':detail}
                for index,detail in enumerate(guard.get('messages',[]),1)]
    if guard.get('blocked'):
        snapshot.update(messages={}, master_usage={'records':[],'batches':[]}, october={'rows':[],'issues':[]},
                        invoice_master={'rows':[],'issues':[]}, actual={'rows':[],'issues':[]},
                        variance={'rows':[],'issues':[],'comparison':None}, workspace_leads=[],
                        rules_trail=rules_trail(), close_actions={'findings':[],'entries':[],'totals':{}},
                        close_report={'panels':{},'corrections':[],'controls':controls,'extra_findings':[]})
        return snapshot
    tables, messages = read_sources(snapshot, sources)
    accounts = group(tables.get('salesforce_accounts.csv',[]), 'AccountId')
    check_salesforce(snapshot, accounts, messages)
    snapshot['messages'] = messages
    snapshot['master_usage'] = master_usage(tables)
    snapshot['rules_trail'] = rules_trail()
    snapshot['october'] = billing(snapshot, tables, accounts, messages)
    snapshot['invoice_master'] = invoice_master(snapshot, tables, accounts, messages)
    snapshot['actual'] = posted_billing(tables, messages, snapshot['invoice_master'])
    snapshot['review_scope'] = review_scope(snapshot, tables)
    snapshot['variance'] = october_actual(snapshot, tables, messages)
    snapshot['workspace_leads'] = workspace_leads(snapshot, tables, messages)
    snapshot['close_actions'] = prepare_close(snapshot, tables, messages)
    snapshot['close_report'] = report(snapshot, tables, sources)
    snapshot['close_report']['controls'].extend(controls)
    return snapshot
