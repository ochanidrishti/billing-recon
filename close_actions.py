"""Read-only proposed October entries and close disposition controls."""
from collections import defaultdict
from close_period import OCT, END, FOLLOWING_END, OPENING_DATE, CURRENT_LABEL, NEXT_LABEL, CURRENT_MONTH, NEXT_MONTH
from decimal import Decimal
from datetime import date

from actual import GL, amount, dec, fmt, money, timestamp_ok, unique, messages_with

ACCOUNTS = {'1150':'Unbilled usage receivable','1160':'Platform contract asset',
            '2200':'Deferred platform revenue','4000':'Platform revenue','4010':'Usage revenue'}
PENDING = 'Pending Controller review'


def prepare_close(snapshot, tables, messages):
    findings, entries = [], []
    variances = snapshot['variance']['rows']
    october = {r['fields'].get('document_id'): r for r in snapshot['october']['rows'] if r['contracts']}
    by_document = defaultdict(dict)
    for row in variances:
        f = row['fields']
        by_document[f['document_id']][f['activity']] = row
    gl = [r for r in tables.get(GL, []) if timestamp_ok(r['fields'].get('Created At'))]
    gl_oct = [r for r in gl if r['fields']['Posting Period']==CURRENT_LABEL]
    invoices = snapshot['invoice_master']['rows']

    def finding(key, customer, document, classification, team, approval, correction, revenue, detail, action,
                *, records=(), context=(), related=(), contracts=(), state='Open'):
        item = {'key':key, 'finding_id':key, 'status':state,
                'fields':{'finding_id':key,'status':state,'customer_name':customer,'document_id':document,
                          'classification':classification,'owning_team':team,'approval_status':approval,
                          'correction_status':correction,'revenue_impact':revenue,'action':action},
                'detail':detail,'records':unique(records),'context':list(dict.fromkeys(ref for ref in context if ref in messages)),
                'related':list(related),'contracts':list(contracts)}
        findings.append(item)
        return item

    def proposal(key, finding_id, customer, doc, memo, debit, credit, signed_amount, support):
        if not signed_amount:
            return
        if signed_amount < 0:
            debit, credit = credit, debit
        total = abs(money(signed_amount))
        for account, dr, cr in [(debit,total,Decimal()),(credit,Decimal(),total)]:
            entries.append({'key':key,'finding_id':finding_id,'status':'Draft',
                'fields':{'finding_id':finding_id,'status':'Draft','entry_id':key,'calculation':support,'customer_name':customer,'document_id':doc,
                          'posting_date':date.fromordinal(END.toordinal()-1).isoformat(),'account':account+' '+ACCOUNTS[account],
                          'debit':fmt(dr),'credit':fmt(cr),'memo':memo,'approval_status':PENDING},
                'support':support})

    def related_rows(*rows):
        return tuple(row for row in rows if row)

    def invoice_records(*items):
        return [r for i in items for r in [i.get('invoice'),i.get('line'),i.get('account'),
            *[part for credit in i.get('credits',[]) for part in (credit['note'],credit['line'])]] if r]

    def additional_usage(customer_id, baseline):
        baseline_keys = {(r['source'],r['line']) for r in baseline}
        candidates = [r for r in gl_oct if r['fields']['Customer Internal ID']==customer_id and
                      r['fields']['Transaction Type']=='Journal' and r['fields']['Account Number'] in {'1150','4010'}
                      and (r['source'],r['line']) not in baseline_keys]
        groups = defaultdict(list)
        for r in candidates:
            groups[r['fields']['Internal ID']].append(r)
        posted = Decimal()
        uncertain = False
        for group in groups.values():
            debit = amount(group,'1150')
            credit = amount(group,'4010',False)
            if debit == credit and {r['fields']['Account Number'] for r in group} == {'1150','4010'}:
                posted += credit
            else:
                uncertain = True
        return candidates,posted,uncertain

    def existing_usage_correction(billing, expected_row):
        if not billing or billing['status']!='Pass' or not billing['fields']['expected']:
            return []
        invoice_ids = {r['fields']['id'] for r in billing['records']
                       if snapshot['assets'][r['source']]['filename']=='stripe_invoices.csv'}
        ordered = sorted([item for item in invoices if item.get('invoice') and item.get('line')
                          and item['fields']['invoice_id'] in invoice_ids
                          and all(flag['detail'].startswith(('Finalized date does not match the line period',
                                    'Finalized date does not match the line exclusive period end'))
                                  for flag in item['flags'])],
                         key=lambda item:item['invoice']['fields']['finalized_at'])
        target = dec(billing['fields']['expected'])
        gross = sum((dec(i['fields']['amount'])-dec(i['line']['fields']['discount_amount'])/100 for i in ordered),Decimal())
        approved = dec(expected_row.get('approved_usage_credit'))
        if len(invoice_ids)>1:
            primary = next((i for i in ordered if i['invoice']['fields']['finalized_at'][:10]==END.isoformat()),None)
            if primary:
                same_day = [i for i in ordered if i['invoice']['fields']['finalized_at'][:10]==END.isoformat()]
                if len({i['fields']['invoice_id'] for i in same_day}) == 1:
                    first_total = sum((dec(i['fields']['amount'])-dec(i['line']['fields']['discount_amount'])/100 for i in same_day),Decimal())
                    if abs((gross-first_total)-(target+approved-first_total))<=Decimal('.01') and target+approved>first_total:
                        return invoice_records(*ordered)
        applied = [credit for i in ordered for credit in i['credits'] if credit['applied']<0]
        for credit in applied:
            correction = -dec(credit['applied'])/100
            if correction and abs(correction-(gross-approved-target))<=Decimal('.01'):
                return invoice_records(*ordered)
        return []

    for doc, activity in by_document.items():
        expected = october.get(doc)
        if not expected:
            continue
        f = expected['fields']
        name = f['customer_name']
        sf = (expected['salesforce'] or {}).get('fields',{})
        ns = sf.get('NetSuiteCustomerInternalId__c','')
        billing = activity.get(f'{CURRENT_MONTH} usage billing')
        accrual = activity.get(f'{CURRENT_MONTH} usage accrual')
        release = activity.get(f'{NEXT_MONTH} release of {CURRENT_MONTH} accrual')
        existing_billing = existing_usage_correction(billing,expected)
        if billing and accrual and existing_billing and accrual['status']=='Pass':
            item = finding('usage:'+doc,name,doc,'Billing error','Billing Operations','Correction visible in extracts',
                           'Already corrected',f'No additional {CURRENT_MONTH} entry',
                           f'The in-scope Stripe adjustment and posted {CURRENT_MONTH} accrual now tie to verified {CURRENT_MONTH} usage.',
                           'Verify the source IDs and retain the existing posting. No repeat correction is proposed.',
                           records=existing_billing,related=related_rows(billing,accrual,release),state='Closed · verified')
            item['billing_already'] = True
        elif billing and accrual and (billing['status']=='Fail' or accrual['status']=='Fail'):
            baseline = [r for r in accrual['records'] if r['fields'].get('Transaction Type')=='Journal']
            extras, prior_adjustments, uncertain = additional_usage(ns,baseline)
            target = dec(accrual['fields']['expected'])
            posted = dec(accrual['fields']['recorded'])+prior_adjustments
            difference = money(target-posted)
            if extras and not uncertain and abs(difference) <= Decimal('.01'):
                difference = Decimal()
            billing_diff = dec(billing['fields']['difference'])
            credit_refs = []
            for item in invoices:
                if item['fields']['customer_id']==sf.get('StripeCustomerId__c') and item.get('credits'):
                    credit_refs.extend(key for credit in item['credits'] for key in credit['context'])
            classification = 'Billing error' if billing['status']=='Fail' else 'Accounting error'
            team = ('Revenue Accounting' if billing['status']=='Pass' else
                    'Billing Operations / Revenue Accounting' if difference else 'Billing Operations')
            approval = PENDING
            if uncertain:
                correction = 'Possible prior journal · hold draft'
                revenue = 'Undetermined pending GL review'
            elif extras and not difference:
                correction = f'{CURRENT_MONTH} GL correction already in export'
                revenue = f'No additional {CURRENT_MONTH} entry'
            elif difference:
                correction = f'{CURRENT_MONTH} GL correction not in export'
                if extras:
                    correction = 'Partial correction in export · draft residual only'
                revenue = ('Increase ' if difference>0 else 'Decrease ') + f'USD {fmt(abs(difference))}'
            else:
                correction = f'{CURRENT_MONTH} accrual already correct · billing gap remains'
                revenue = f'No {CURRENT_MONTH} change'
            evidence = [*extras]
            detail = billing['insight'] or f'{CURRENT_MONTH} usage on the invoice differs from the verified service amount.'
            action = ('Verify the billed quantity or rate before requesting approval for a supplemental invoice or credit. '
                      'Refresh the GL and Stripe extracts before action to confirm it is still open.' if billing['status']=='Fail' else
                      f'Verify the GL accrual against supported {CURRENT_MONTH} usage and refresh the GL extract before requesting approval.')
            context = [*billing['context'],*credit_refs,*messages_with(messages,'Recommend supported corrections for Controller approval')]
            if difference and not uncertain:
                key = 'JE-USAGE-' + doc
                proposal(key,'usage:'+doc,name,doc,f'{CURRENT_MONTH} usage accrual correction','1150','4010',difference,
                         f'Target {CURRENT_MONTH} accrual USD {fmt(target)} less total posted USD {fmt(posted)}. '
                         'Release the remaining 1150 balance through the eventual invoice or credit. Do not duplicate the release with a blanket reversal.')
            if not difference and billing_diff and release:
                action += f' Trace the remaining 1150 balance to the later invoice or credit; the {CURRENT_MONTH} accrual already ties.'
            if billing_diff>0 and not difference and not uncertain:
                customer_invoices = [i for i in invoices if i['fields'].get('customer_id')==sf.get('StripeCustomerId__c')
                                     and i.get('line') and i['line']['fields'].get('period_start','')[:7]==OCT
                                     and i['line']['fields'].get('product_id')=='prod_workflow_run']
                customer_credits = [c for item in customer_invoices for c in item['credits']]
                matching_credit_invoices = [i for i in invoices if i['fields'].get('customer_id')!=sf.get('StripeCustomerId__c')
                    and any(dec(c['applied'])/-100 == billing_diff and any(
                        'do not apply a second concession' in messages.get(ref,{}).get('text','').casefold()
                        for ref in c['context']) for c in i.get('credits',[]))]
                if matching_credit_invoices:
                    hit = matching_credit_invoices[0]
                    detail += (f' The issued USD {fmt(billing_diff)} credit traces to {hit["fields"]["customer_name"]} invoice '
                               f'{hit["fields"]["number"]} / {hit["fields"]["invoice_id"]}.')
                    evidence.extend(invoice_records(*matching_credit_invoices))
                    context.extend(ref for i in matching_credit_invoices for c in i['credits'] for ref in c['context']
                                   if 'do not apply a second concession' in messages.get(ref,{}).get('text','').casefold())
                if customer_invoices and not customer_credits:
                    discount = sum(dec(i['line']['fields']['discount_amount']) for i in customer_invoices)
                    actual_runs = sum(int(i['line']['fields']['quantity']) for i in customer_invoices)
                    missed = int(f.get('excess_runs') or 0)-actual_runs
                    if not discount and missed > 0:
                        detail += (' The supplied customer line shows zero discount and has no linked credit note. '
                                   f'The USD {fmt(billing_diff)} difference is in billed quantity, not a credit visible in Stripe.')
                        action = (f'Ask Billing Operations to check the usage-to-invoice calculation and invoice creation history for the missing {missed:,} runs. '
                                  'Verify whether any concession was embedded in quantity upstream. The exported credit note does not support a second or misapplied credit.')
                    evidence.extend(invoice_records(*customer_invoices))
            item = finding('usage:'+doc,name,doc,classification,team,approval,correction,revenue,detail,action,
                    records=[*evidence,*existing_billing],context=context,related=related_rows(billing,accrual,release),
                    state='Closed · verified' if not difference and not uncertain and billing['status']=='Pass' else 'Open')
            if existing_billing:
                item['billing_already'] = True
        elif billing and billing['status']=='Unresolved':
            finding('ownership:'+doc,name,doc,'Needs evidence','Product Operations',PENDING,
                    'Unassigned · awaiting verified mapping','Undetermined',
                    f'{CURRENT_MONTH} usage ownership is unverified. The supplied sources do not support assigning the workspace or estimating an {CURRENT_MONTH} entry.',
                    'Obtain the authoritative workspace mapping and effective date. Recheck approval evidence before attributing any runs.',
                    context=[*billing['context'],*messages_with(messages,'no verified billing owner')],related=related_rows(billing,accrual))

        recognition = activity.get(f'{CURRENT_MONTH} amendment recognition')
        catchup = activity.get(f'{CURRENT_MONTH} amendment billing catch-up')
        reclass = activity.get('Platform contract asset presentation')
        if recognition and (recognition['status']=='Fail' or catchup and catchup['status']=='Fail'):
            incremental = dec(recognition['fields']['difference'])
            # Detect already-posted linked amendment journals outside the regular revenue-plan join.
            amendment_ids = {r['fields']['document_id'] for r in recognition['contracts'][1:]}
            already = [r for r in gl_oct if r['fields']['Customer Internal ID']==ns
                       and r['fields']['Transaction Type']=='Journal' and r['fields']['Account Number'] in {'2200','4000'}
                       and any(amendment_id in ' '.join(r['fields'].get(k,'') for k in
                               ('Document Number','Memo','External Source ID')) for amendment_id in amendment_ids)
                       and not any((r['source'],r['line'])==(base['source'],base['line']) for base in recognition['records'])]
            additional = amount(already,'4000',False)
            uncertain = amount(already,'2200') != additional
            identified = {(r['source'],r['line']) for r in [*recognition['records'],*(reclass or {}).get('records',[]),*already]}
            unexplained = [r for r in gl_oct if r['fields']['Customer Internal ID']==ns
                           and r['fields']['Transaction Type']=='Journal'
                           and r['fields']['Account Number'] in {'2200','4000'}
                           and (r['source'],r['line']) not in identified]
            uncertain = uncertain or bool(unexplained)
            incremental = money(incremental-additional)
            if already and not uncertain and abs(incremental) <= Decimal('.01'):
                incremental = Decimal()
            key = 'JE-PLATFORM-' + doc
            if not uncertain:
                proposal(key,'amendment:'+doc,name,doc,f'{CURRENT_MONTH} amendment recognition','2200','4000',incremental,recognition['basis'])
                # The baseline presentation check already includes every posted 2200 recognition debit.
                if reclass and reclass['fields']['expected']!='' and reclass['fields']['recorded']!='':
                    records = reclass['records']
                    net_before = Decimal()
                    for record in records:
                        f = record['fields']
                        if f.get('Account Number')!='2200':
                            continue
                        if f.get('As Of Date'):
                            net_before += dec(f['Credit Balance'])-dec(f['Debit Balance'])
                        elif f.get('Memo')!='Period-end platform contract asset presentation':
                            net_before += dec(f['Credit'])-dec(f['Debit'])
                    delta = money(max(Decimal(),-net_before+incremental)-dec(reclass['fields']['recorded']))
                    proposal('JE-ASSET-'+doc,'amendment:'+doc,name,doc,f'Incremental {CURRENT_MONTH} contract asset presentation',
                             '1160','2200',delta,
                             f'Net deferred balance before presentation USD {fmt(net_before)} less amendment recognition USD {fmt(incremental)}. '
                             f'Target platform contract asset less posted reclass USD {reclass["fields"]["recorded"]}.')
            correction = ('Unmatched GL activity · hold drafts' if uncertain else
                          'Amendment recognition not in export' if incremental else
                          f'{CURRENT_MONTH} amendment recognition already in export')
            revenue = ('Undetermined pending GL review' if uncertain else
                       ('Increase ' if incremental>0 else 'Decrease ') + f'USD {fmt(abs(incremental))}' if incremental else
                       f'No additional {CURRENT_MONTH} entry')
            item = finding('amendment:'+doc,name,doc,'Billing error','Billing Operations / Revenue Accounting',
                    'Signed amendment · Controller review pending',correction,revenue,
                    f'{CURRENT_MONTH} scope includes the signed platform uplift and the separate supplemental billing check. Base recognition has already posted.',
                    f'Verify the signed amendment, remaining {CURRENT_MONTH} GL recognition, presentation reclass and unissued supplemental invoice. Obtain approval before processing.',
                    records=[*already,*unexplained],context=[*recognition['context'],*messages_with(messages,'Recommend supported corrections for Controller approval')],
                    related=related_rows(recognition,catchup,reclass))
            if catchup and catchup['status']=='Pass' and dec(catchup['fields']['recorded']):
                item['billing_already'] = True

        if expected['contracts'][1:] and snapshot['variance']['comparison']:
            for amendment in expected['contracts'][1:]:
                change = amendment['fields']
                if (change['Billing_type']!='Monthly' or
                    f'from {END:%B %Y}' not in (amendment.get('text') or '') or
                    dec(change['platform_fee'])==dec(expected['contracts'][0]['fields']['platform_fee'])):
                    continue
                active = [i for i in invoices if i['fields'].get('customer_id')==sf.get('StripeCustomerId__c')
                          and i['status']=='Pass' and i.get('line') and i['invoice']['fields']['status'] not in {'draft','void'}
                          and timestamp_ok(i['invoice']['fields'].get('finalized_at'))
                          and i['line']['fields']['product_id']=='prod_platform'
                          and i['line']['fields']['period_start'][:10]==END.isoformat()
                          and i['line']['fields']['period_end'][:10]==FOLLOWING_END.isoformat()]
                billed = sum((dec(i['fields']['amount']) - dec(i['line']['fields']['discount_amount'])/100 +
                              dec(i['fields']['adjustment_amount']) for i in active),Decimal())
                expected_fee = dec(change['platform_fee'])
                if billed==expected_fee:
                    continue
                gap = abs(expected_fee-billed)
                label = 'below' if billed<expected_fee else 'above'
                followup = finding('november:'+doc,name,doc,'Billing error','Billing Operations',
                        'Signed amendment · Controller review pending',f'{NEXT_MONTH} variance remains in export',
                        f'No {CURRENT_MONTH} change · {NEXT_MONTH} service',
                        f'{NEXT_MONTH} platform billing is USD {fmt(gap)} {label} the signed fee of USD {fmt(expected_fee)}. Stripe shows USD {fmt(billed)}.',
                        f'Verify the recurring Stripe rate and any later supplemental invoice before approving a {NEXT_MONTH} billing correction.',
                        records=[*invoice_records(*active),*[r for r in gl if r['fields']['Posting Period']==NEXT_LABEL
                                 and r['fields']['External Source ID'] in {i['fields']['invoice_id'] for i in active}]],
                        context=[*expected['context'],*messages_with(messages,'Sales has flagged an amendment')],contracts=[amendment])
                followup['billing_amounts'] = {'expected':fmt(expected_fee),'recorded':fmt(billed),'difference':fmt(expected_fee-billed)}

    for item in invoices:
        for credit in item.get('credits',[]):
            credit_id = credit['note']['fields'].get('id')
            status = credit['note']['fields'].get('status')
            matching_refs = [ref for ref in credit['context'] if
                 (status=='issued' and 'approved:' in messages.get(ref,{}).get('text','').casefold()) or
                 (status=='void' and credit_id and credit_id in messages.get(ref,{}).get('text',''))]
            if not matching_refs:
                continue
            key = 'valid:' + item['fields']['customer_name'].split()[0].casefold()
            posting = next((r for r in snapshot['actual']['rows'] if any(
                snapshot['assets'][record['source']]['filename']=='stripe_credit_notes.csv'
                and record['fields'].get('id')==credit_id for record in r['records'])),None)
            if not posting or posting['status']!='Pass':
                continue
            name = item['fields']['customer_name']
            is_issued = credit['note']['fields']['status']=='issued'
            credit_amount = dec(credit['note']['fields']['amount'])/100
            expected_row = next((r for r in october.values() if r['fields']['customer_name']==name),None)
            doc = (expected_row or {}).get('fields',{}).get('document_id','')
            accrued = by_document[doc].get(f'{CURRENT_MONTH} usage accrual')
            if not accrued or accrued['status']!='Pass':
                continue
            if is_issued and dec((expected_row or {}).get('approved_usage_credit')) != credit_amount:
                continue
            finding(key,name,doc,'Valid difference','Billing Operations',
                    ('Approval documented in ' if is_issued else 'Void documented in ') + ', '.join(matching_refs),
                    f'Issued and posted · already reflected in {CURRENT_MONTH} accrual' if is_issued else 'Voided · no GL posting in export',
                    f'No additional {CURRENT_MONTH} entry',
                    f'USD {fmt(credit_amount)} credit is linked to {item["fields"]["number"]}. '
                    + (f'Stripe issuance and NetSuite credit memo tie; the {CURRENT_MONTH} accrual already reflects the concession.' if is_issued
                       else 'The credit was voided and has no NetSuite posting.'),
                    'Retain the approval or void evidence. Verify no duplicate credit or accrual change.',
                    records=posting['records'],context=credit['context'],related=[accrued],
                    state='Closed · verified')

    for day in snapshot['master_usage']['batches']:
        for line in day['checks']:
            if day['tied'] and 'duplicate source row(s) excluded' in line:
                row = next((r for r in snapshot['master_usage']['records'] if r['fields']['record_id'] and
                            line.startswith(r['fields']['record_id']+' ')),None)
                if row:
                    duplicate = row['fields']
                    finding('dedup:'+duplicate['record_id'],duplicate['customer_name'],'','Valid difference','Product Operations',
                            'Pending reviewer confirmation','One copy already counted · source untouched',
                            f'No {CURRENT_MONTH} revenue change from the duplicate',
                            line,'Verify that the repeated rows are identical and retain the single counted record.',
                            records=[*row['records'],*day['controls']])
    for missing in snapshot['variance']['issues']:
        finding('missing:'+missing,'Source completeness','','Needs evidence','Revenue Accounting',PENDING,
                'Reconciliation incomplete','Undetermined',missing,'Obtain the missing extract and rerun the checks before approving any entry.')

    debit = sum((dec(row['fields']['debit']) for row in entries),Decimal())
    credit = sum((dec(row['fields']['credit']) for row in entries),Decimal())
    revenue = sum((dec(r['fields']['credit'])-dec(r['fields']['debit']) for r in entries
                   if r['fields']['account'].split()[0] in {'4000','4010'}),Decimal())
    return {'findings':findings,'entries':entries,'totals':{'debit':fmt(debit),'credit':fmt(credit),
            'october_revenue':fmt(revenue),'open':sum(r['status']=='Open' for r in findings)}}
