"""Compact, traceable source references for the offline and live viewers."""
from collections import Counter
from pathlib import Path

ID_FIELDS = {
    'product_usage.csv': ('record_id',),
    'stripe_invoices.csv': ('id',),
    'stripe_invoice_lines.csv': ('id',),
    'stripe_credit_notes.csv': ('id',),
    'stripe_credit_note_lines.csv': ('id',),
    'netsuite_gl_detail.csv': ('Internal ID', 'Line ID'),
    'netsuite_revenue_plan_detail.csv': ('Revenue Plan ID','Revenue Element ID','Posting Period','Source Document ID'),
    'contract_register.csv': ('document_id',),
    'salesforce_accounts.csv': ('AccountId',),
    'product_account_mapping.csv': ('product_account_id','effective_from'),
    'usage_batch_controls.csv': ('batch_id', 'service_date'),
    'netsuite_opening_balances.csv': ('Customer Internal ID','Account Number','As Of Date'),
}


def record_key(asset, row):
    filename = asset['filename']
    fields = row['fields']
    if 'line' not in row:
        return f'{filename} . {fields.get("document_id") or filename} . page 1'
    columns = ID_FIELDS.get(filename, ())
    primary = ' / '.join(str(fields.get(field,'') or '') for field in columns)
    return f'{filename} . {primary}' if columns and all(fields.get(f) for f in columns) else (
        f'{filename} : {row["line"]}' + (f' ({row["tab"]})' if row.get('tab') else ''))


def compact(snapshot):
    assets = snapshot['assets']
    references, docs, non_csv = {}, {}, {}
    pointers = {}

    def reference(row):
        sid = row['source']
        line = row.get('line')
        tab = row.get('tab','')
        token = (sid,line,tab)
        if token not in pointers:
            index = len(references)
            pointers[token] = index
            key = record_key(assets[sid], row)
            references[index] = [sid,line,key,tab] if tab else [sid,line,key]
            if line is None:
                docs[index] = row
            elif not assets[sid]['filename'].lower().endswith('.csv'):
                non_csv[index] = row['fields']
        return pointers[token]

    def visit(value):
        if isinstance(value, dict):
            if {'source','fields'} <= value.keys() and ('line' in value or 'inherited' in value):
                return {'$':reference(value)}
            return {key:visit(item) for key,item in value.items()}
        if isinstance(value,(list,tuple)):
            return [visit(item) for item in value]
        return value

    plain = {k:v for k,v in snapshot.items() if k not in {'assets','master_usage'}}
    usage = dict(snapshot['master_usage'])
    clean, flagged = [], []
    for row in usage['records']:
        if row['status']=='Pass' and row['fields']['disposition']=='Included':
            clean.append([reference(row['records'][0]),reference(row['mapping'][0]),reference(row['accounts'][0])])
        else:
            flagged.append(row)
    usage['records'] = flagged
    usage['clean'] = clean
    plain['master_usage'] = usage
    result = visit(plain)
    result['assets'] = assets
    result['source_refs'] = list(references.values())
    result['source_id_fields'] = ID_FIELDS
    result['documents'] = docs
    result['non_csv_rows'] = non_csv
    return result


def audit_refs(snapshot, compacted=None):
    """Emit ordered unique evidence references for each close finding."""
    assets = snapshot['assets']
    messages = snapshot['messages']
    output = {}

    def collect(item, seen):
        if isinstance(item, dict):
            if '$' in item and compacted is not None:
                source, line, key, *rest = compacted['source_refs'][item['$']]
                seen[(key,line)] = None
                return
            if 'source' in item and 'fields' in item and ('line' in item or 'inherited' in item):
                seen[(record_key(assets[item['source']],item),item.get('line'))] = None
                return
            for key,value in item.items():
                if key == 'context':
                    for ref in value:
                        message = messages.get(ref)
                        if message:
                            filename = assets[message['source']]['filename']
                            seen[(f'{filename} . {ref} . page {message["page"]}',None)] = None
                else:
                    collect(value,seen)
        elif isinstance(item,(list,tuple)):
            for value in item:
                collect(value,seen)

    findings = (compacted or snapshot)['close_actions']['findings']
    for finding in findings:
        refs = {}
        collect(finding,refs)
        output[finding['key']] = [f'{key} [row {line}]' if line is not None else key for key,line in refs]
    return output
