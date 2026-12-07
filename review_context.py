"""Attach source-backed review explanations without changing reconciliation results."""
from close_period import CURRENT_MONTH, PRIOR_MONTH, SEP
import re


def workspace_leads(snapshot, tables, messages):
    """Recognize the documented onboarding pattern as a lead for owner verification."""
    october = snapshot['october']['rows']
    usage = tables.get('product_usage.csv', [])
    leads = []
    for customer in october:
        fields = customer['fields']
        if not customer['contracts'] or fields.get('product_account_id'):
            continue
        detail = next((messages[key] for key in customer['context']
                       if re.search(fr'No metered production runs are\s+expected during {PRIOR_MONTH} onboarding',
                                    messages[key]['text'], re.I)), None)
        if not detail:
            continue
        start = customer['contracts'][0]['fields']['effective_from']
        if not start.startswith(f'{SEP}'):
            continue
        for row in october:
            f = row['fields']
            product = f.get('product_account_id','')
            if row['contracts'] or f.get('customer_name') or not product or not row['usage']:
                continue
            ownership = next((key for key in row['context']
                              if product in messages[key]['text'] and
                              'no verified billing owner' in messages[key]['text']),None)
            if not ownership:
                continue
            sep = [r for r in usage if r['fields']['product_account_id']==product
                   and r['fields']['record_status']=='active' and r['fields']['service_date'].startswith(f'{SEP}')]
            if not sep or min(r['fields']['service_date'] for r in sep)!=start or any(r['fields']['units']!='0' for r in sep):
                continue
            lead = {'customer':fields['customer_name'],'document_id':fields['document_id'],'product':product,
                    'summary':f'{fields["customer_name"]} is a candidate owner for {product}. {start} is both the contract start and the first workspace activity date. '
                    f'The onboarding note says {PRIOR_MONTH} subscription service was chargeable and no metered runs were expected. The workspace has {len(sep)} zero-run {PRIOR_MONTH} records '
                    f'followed by {int(f["total_usage"]):,} {CURRENT_MONTH} runs.',
                    'next':'Ask Product Operations for an authoritative workspace-to-Salesforce mapping and its effective date. '
                    'Have the reviewer verify the link against the signed order form and usage export before any attribution or billing change.',
                    'caveat':f'{ownership} says ownership is unverified. The pattern is a lead to investigate; the {CURRENT_MONTH} runs remain unassigned.',
                    'records':[*sep,*row['usage'],*row['mapping'],customer['salesforce'],customer['register']],
                    'context':list(dict.fromkeys([*customer['context'],*row['context']]))}
            lead['records'] = [r for r in lead['records'] if r]
            leads.append(lead)
    return leads
