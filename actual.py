"""Read-only October checks across billing, opening balances, plans and GL."""
from calendar import monthrange
from collections import Counter, defaultdict
from close_period import OCT, NOV, SEP, START, END, CUTOFF, CURRENT_LABEL, NEXT_LABEL, OPENING_DATE, CURRENT_MONTH, NEXT_MONTH, PRIOR_MONTH
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from invoice import STRIPE

GL = 'netsuite_gl_detail.csv'
OPENING = 'netsuite_opening_balances.csv'
PLAN = 'netsuite_revenue_plan_detail.csv'
ACTUAL_SOURCES = {GL, OPENING, PLAN}
CENT = Decimal('.01')


def dec(value):
    return Decimal(value or 0)


def money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt(value):
    return '' if value is None else f'{money(value) or Decimal(0):.2f}'


def amount(records, account, debit=True):
    return sum((dec(r['fields']['Debit']) - dec(r['fields']['Credit'])
                for r in records if r['fields']['Account Number'] == account), Decimal()) * (1 if debit else -1)


def keyed(records, field):
    result = defaultdict(list)
    for record in records:
        result[record['fields'].get(field, '')].append(record)
    return result


def unique(records):
    return list({(r['source'], r['line']): r for r in records if r}.values())


def timestamp_ok(value):
    try:
        return datetime.fromisoformat(value) <= CUTOFF
    except (ValueError, TypeError):
        return False


def messages_with(messages, phrase):
    return [key for key, value in messages.items() if phrase.casefold() in ' '.join(value['text'].split()).casefold()]


def keyed_by_customer(rows):
    result = defaultdict(list)
    for row in rows:
        result[row['fields']['customer_name']].append(row)
    return result


def october_actual(snapshot, tables, messages):
    missing = sorted((ACTUAL_SOURCES | STRIPE) - tables.keys())
    if missing:
        return {'rows': [], 'issues': ['Missing ' + name for name in missing], 'opening_date': '', 'comparison': None}
    gl = [r for r in tables[GL] if timestamp_ok(r['fields'].get('Created At'))]
    october = [r for r in gl if r['fields']['Posting Period'] == CURRENT_LABEL]
    november = [r for r in gl if r['fields']['Posting Period'] == NEXT_LABEL]
    openings = [r for r in tables[OPENING] if r['fields']['As Of Date'] == OPENING_DATE.isoformat()]
    plans = [r for r in tables[PLAN] if r['fields']['Posting Period'] == CURRENT_LABEL]
    gl_customer = keyed(october, 'Customer Internal ID')
    openings_customer = keyed(openings, 'Customer Internal ID')
    plans_customer = keyed(plans, 'Customer Internal ID')
    gl_invoice = keyed([*october,*november], 'External Source ID')
    invoice_customer = defaultdict(list)
    for item in snapshot['invoice_master']['rows']:
        if item['invoice'] and item['line']:
            invoice_customer[item['fields']['customer_id']].append(item)
    postings_customer = keyed_by_customer(snapshot['actual']['rows'])
    rows, covered, covered_plans = [], set(), set()
    amendments = defaultdict(list)
    for record in snapshot['rows']:
        fields = (record['contract'] or {}).get('fields', {})
        if fields.get('document_type') == 'amendment':
            amendments[fields['supersedes_document_id']].append(record['contract'])

    def cover(records):
        covered.update((r['source'],r['line']) for r in records)

    def add(name, doc, category, expected, posted, basis, *, records=(), contracts=(),
            checks=(), context=(), next_action='', force=None, invoice_comparison=False, insight=''):
        delta = None if expected is None or posted is None else money(expected-posted)
        status = force or ('Unresolved' if expected is None or posted is None else
                           'Fail' if delta or checks else 'Pass')
        fields = {'status':status,'customer_name':name,'document_id':doc,'activity':category,
                  'expected':fmt(expected),'recorded':fmt(posted),'difference':fmt(delta)}
        if status != 'Pass' and not checks:
            if delta is not None:
                checks = [f'Expected USD {fmt(expected)} vs recorded USD {fmt(posted)}. Difference USD {fmt(delta)}.']
            else:
                checks = ['The source evidence is insufficient to conclude on the amount.']
        rows.append({'status':status,'fields':fields,'basis':basis,'checks':list(checks),
                     'records':unique(records),'contracts':list(contracts),
                     'context':list(dict.fromkeys(k for k in context if k in messages)),
                     'next':next_action,'invoice_comparison':invoice_comparison,'insight':insight})

    # The P/U amount and credit lineage have already been validated by Invoice Master.
    def invoice_evidence(items):
        return [record for item in items for record in
                [item['invoice'],item['line'],*[piece for cr in item['credits'] for piece in [cr['note'],cr['line']]]]]

    def in_scope(item):
        header = item['invoice']['fields']
        return header['status'] not in {'void','draft'} and timestamp_ok(header.get('finalized_at'))

    def stripe_amount(items, net=False):
        return sum((dec(item['fields']['amount']) -
                    dec(item['line']['fields']['discount_amount'])/100 +
                    (sum((dec(credit['applied']) for credit in item['credits']
                         if timestamp_ok(credit['note']['fields'].get('created'))), Decimal()) / 100 if net else 0)
                    for item in items), Decimal())

    outside = defaultdict(list)
    for issue in snapshot.get('review_scope',{}).get('exceptions',[]):
        if issue['hold'] and issue['customer']:
            outside[issue['customer']].append(issue)

    for result in snapshot['october']['rows']:
        f = result['fields']
        if not result['contracts']:
            continue
        name, doc = f['customer_name'], f['document_id']
        if outside[name]:
            add(name,doc,'Outside billing rules',None,None,'Calculation held pending source review.',
                checks=[item['reason'] for item in outside[name]],
                records=[ref for item in outside[name] for ref in item['records']],
                next_action='Resolve the unsupported source records and rerun.',invoice_comparison=True)
            continue
        account = (result['salesforce'] or {}).get('fields', {})
        ns = account.get('NetSuiteCustomerInternalId__c','')
        stripe = account.get('StripeCustomerId__c','')
        context = result['context']
        contracts = result['contracts']
        base = contracts[0]['fields']
        if not ns or not stripe:
            add(name,doc,'Customer mapping',None,None,'Salesforce connects the customer to Stripe and NetSuite.',
                checks=['Missing verified Stripe or NetSuite customer ID.'],context=context,
                records=[result['salesforce']],contracts=contracts,
                next_action='Verify the Stripe and NetSuite IDs on the Salesforce customer record.')
            continue
        customer_oct = gl_customer[ns]
        opening = [r for r in openings_customer[ns] if r['fields']['Account Number'] == '1150']
        opening_value = (dec(opening[0]['fields']['Debit Balance']) -
                         dec(opening[0]['fields']['Credit Balance'])) if len(opening) == 1 else None
        activity = [item for item in invoice_customer[stripe] if in_scope(item)]
        usage = [item for item in activity if item['line']['fields']['product_id'] == 'prod_workflow_run']
        relevant_usage = [item for item in usage if item['line']['fields']['period_start'][:7] == OCT]
        sept_billed = [item for item in usage if item['fields']['final_date'][:7] == OCT
                       and item['line']['fields']['period_end'][:10] == START.isoformat()
                       and item['line']['fields']['period_start'][:7] == SEP]
        oct_posted = [item for item in relevant_usage if item['fields']['final_date'][:7] == OCT]
        platform_oct = [item for item in activity if item['line']['fields']['product_id'] == 'prod_platform'
                        and item['fields']['final_date'][:7] == OCT]
        later_catchup = [item for item in activity if item['line']['fields']['product_id'] == 'prod_platform'
                         and item['fields']['final_date'][:7] == NOV
                         and item['line']['fields']['period_start'][:7] == OCT
                         and item['line']['fields']['period_end'][:10] == END.isoformat()]

        invoice_ids = {item['fields']['invoice_id'] for item in [*sept_billed,*relevant_usage,*platform_oct,*later_catchup]}
        credit_ids = {credit['note']['fields']['id'] for item in activity if item['fields']['invoice_id'] in invoice_ids
                      for credit in item['credits']}
        posting_ids = invoice_ids | credit_ids
        for posting in postings_customer.get(name,[]):
            if posting['source_id'] not in posting_ids:
                continue
            f_posted = posting['fields']
            is_credit = f_posted['activity'] == 'Stripe credit note to GL'
            period = f_posted['posting_date'][:7]
            posted_gl = [r for r in gl_invoice[posting['source_id']] if r['fields']['Customer Internal ID']==ns
                         and r['fields']['Date'][:7]==period
                         and r['fields']['Transaction Type']==('Credit Memo' if is_credit else 'Invoice')]
            cover(posted_gl)
            sign = -1 if is_credit else 1
            add(name,doc,'Credit note to GL' if is_credit else
                (f'{START:%b}' if period == OCT else f'{END:%b}') + ' invoice to GL',
                sign*dec(f_posted['stripe_amount']),sign*dec(f_posted['gl_amount']),
                f_posted['number']+' · '+posting['basis'],checks=posting['checks'],
                records=posting['records'],context=posting['context'],
                next_action='Trace the Stripe record to the NetSuite receivable and offset account.')

        sept_gl = [r for i in sept_billed for r in gl_invoice[i['fields']['invoice_id']]
                   if r['fields']['Customer Internal ID'] == ns and r['fields']['Posting Period'] == CURRENT_LABEL
                   and r['fields']['Transaction Type'] == 'Invoice']
        sept_gl = unique(sept_gl)
        sept_release = amount(sept_gl,'1150',False)
        sept_ar = amount(sept_gl,'1100')
        opening_checks = [] if sept_ar == sept_release else [f'The {CURRENT_MONTH} 1100 receivable differs from the 1150 release.']
        add(name,doc,f'{PRIOR_MONTH} accrual release',opening_value,sept_release,
            f'{OPENING_DATE:%B %-d} account 1150 debit balance → {CURRENT_MONTH} invoice credit to 1150 and debit to 1100.',
            records=[*opening,*invoice_evidence(sept_billed),*sept_gl],checks=opening_checks,
            context=context,next_action=f'Trace the {PRIOR_MONTH} unbilled balance to the {START:%B %-d} invoice and release.')

        gross = dec(f['overage_billing']) if f.get('overage_billing') is not None else None
        approved = dec(result.get('approved_usage_credit'))
        expected_usage = gross-approved if gross is not None and not result['notes'] else None
        billed = stripe_amount(relevant_usage,net=True)
        usage_check = []
        if expected_usage is None:
            usage_check = ['Verified ownership or eligible usage is incomplete. Actual invoices cannot establish the missing billable quantity.']
        elif expected_usage and not relevant_usage:
            usage_check = [f'Expected {CURRENT_MONTH}-service usage invoice is absent at the extract cutoff.']
        elif billed != expected_usage:
            usage_check = [f'{CURRENT_MONTH}-service Stripe usage billed differs from the contract and verified usage calculation.']
        usage_insight = ''
        if expected_usage is not None and billed != expected_usage:
            expected_units = int(f['excess_runs'])
            billed_units = sum(int(item['fields']['units']) for item in relevant_usage)
            expected_rate = dec(f['overage_fee_per_run'])
            actual_rates = {dec(item['line']['fields']['unit_amount_decimal'])/100 for item in relevant_usage}
            if not relevant_usage:
                usage_insight = (f'Verified {CURRENT_MONTH} usage exceeds the allowance by {expected_units:,} runs at '
                                 f'${expected_rate:.2f} per run. Stripe contains no {CURRENT_MONTH}-service usage invoice for this customer.')
            else:
                if billed_units != expected_units:
                    usage_insight = (f'Stripe billed {billed_units:,} runs; the signed allowance leaves '
                                     f'{expected_units:,} billable runs.')
                    base_allowance = int(base['included_runs'])
                    if int(f['included_runs']) != base_allowance and int(f['total_usage']) - billed_units == base_allowance:
                        usage_insight += (f' The billed quantity implies the original {base_allowance:,}-run allowance. '
                                          f'The signed amendment produces a weighted {CURRENT_MONTH} allowance of {int(f["included_runs"]):,}; '
                                          'the reviewer should verify whether Stripe applied the amendment.')
                if len(actual_rates) == 1 and expected_rate not in actual_rates:
                    stripe_rate = next(iter(actual_rates))
                    usage_insight += (f' Stripe used ${stripe_rate:.2f} per run versus the signed '
                                      f'${expected_rate:.2f} rate on {expected_units:,} expected excess runs.')
                if not usage_insight:
                    usage_insight = 'The net invoice amount differs after applying the verified quantities, signed rate and approved credit.'
                usage_insight = usage_insight.strip()
        billing_context = [*context, *(messages_with(messages,'Sales has flagged an amendment') if usage_check else [])]
        add(name,doc,f'{CURRENT_MONTH} usage billing',expected_usage,billed,
            f'Verified {CURRENT_MONTH} excess runs × signed overage fee, less the approved credit, vs {CURRENT_MONTH}-service Stripe invoices through {CUTOFF:%B %-d}.',
            checks=usage_check,records=[*invoice_evidence(relevant_usage),*result['mapping'],*result['usage']],
            contracts=contracts,context=billing_context,
            invoice_comparison=True, insight=usage_insight, next_action=(f'Trace the missing {CURRENT_MONTH}-service invoice in Stripe.' if expected_usage and not relevant_usage else
                         f'Compare the billed quantity and rate with the {CURRENT_MONTH} contract and usage evidence.'))

        accrued = [r for r in customer_oct if r['fields']['Transaction Type'] == 'Journal' and
                   (r['fields']['Document Number'].startswith('USG-OCT-') or
                    r['fields']['Memo'] == f'{CURRENT_MONTH} usage accrual') and r['fields']['Account Number'] in {'1150','4010'}]
        cover(accrued)
        usage_gl = amount(accrued,'4010',False)
        usage_asset = amount(accrued,'1150')
        oct_direct = stripe_amount(oct_posted,net=True)
        target = (expected_usage-oct_direct) if expected_usage is not None else None
        accrual_checks = [] if usage_gl == usage_asset else [f'{CURRENT_MONTH} usage revenue credit and unbilled receivable debit differ.']
        accrual_insight = ''
        if target is not None and target != usage_gl:
            if not accrued:
                accrual_insight = f'The {CURRENT_MONTH} GL contains no usage accrual for this customer.'
            elif relevant_usage and usage_gl == billed and not oct_direct:
                accrual_insight = (f'The {CURRENT_MONTH} usage accrual matches the Stripe amount rather than the contract-based {CURRENT_MONTH} amount. '
                                   'Review whether the same billing variance was carried into the accrual.')
            else:
                accrual_insight = f'The {CURRENT_MONTH} GL contains a usage accrual that differs from the verified {CURRENT_MONTH} service amount.'
        if usage_insight and target is not None and target == usage_gl and usage_check:
            rows[-1]['insight'] += (f' The {CURRENT_MONTH} accrual already matches the expected amount. '
                                    'Review the invoice shortfall separately from accrual recognition.')
        add(name,doc,f'{CURRENT_MONTH} usage accrual',target,usage_gl,
            f'{CURRENT_MONTH} net usage less USD {fmt(oct_direct)} billed directly in {CURRENT_MONTH} for {CURRENT_MONTH} service = expected {CURRENT_MONTH} 4010 credit and 1150 debit. {NEXT_MONTH} invoicing releases that accrual.',
            checks=accrual_checks,insight=accrual_insight,records=[*accrued,*invoice_evidence(relevant_usage),*result['mapping']],
            contracts=contracts,context=[*context,*messages_with(messages,'The extract contains the usage accruals')] if target != usage_gl or accrual_checks else context,
            next_action=f'Trace the difference to the {CURRENT_MONTH} accrual and {CURRENT_MONTH}-service invoices.')

        november_usage = [item for item in relevant_usage if item['fields']['final_date'][:7] == NOV]
        november_ids = {item['fields']['invoice_id'] for item in november_usage}
        credit_ids = {credit['note']['fields']['id'] for item in november_usage for credit in item['credits']
                      if timestamp_ok(credit['note']['fields'].get('created'))}
        november_gl = [r for ident in sorted(november_ids | credit_ids) for r in gl_invoice[ident]
                       if r['fields']['Customer Internal ID'] == ns and r['fields']['Posting Period'] == NEXT_LABEL]
        released = amount(november_gl,'1150',False)
        add(name,doc,f'{NEXT_MONTH} release of {CURRENT_MONTH} accrual',stripe_amount(november_usage,net=True),released,
            f'{NEXT_MONTH} 1150 invoice credits less issued credit-memo debits. {CURRENT_MONTH} 1150 accrual USD {fmt(usage_asset)} less net release USD {fmt(released)} leaves USD {fmt(usage_asset-released)} from {CURRENT_MONTH}-service activity.',
            records=[*accrued,*november_gl,*invoice_evidence(november_usage)],context=context,
            next_action=f'Trace the {NEXT_MONTH} receivable and credit memo to the {CURRENT_MONTH} accrual release.')

        service_start = max(START,date.fromisoformat(base['effective_from']))
        service_end = min(END,date.fromisoformat(base['effective_to'])+timedelta(days=1))
        base_recognition = money(dec(base['subscription_fee']) * (service_end-service_start).days/365)
        base_plans = [r for r in plans_customer[ns] if r['fields']['Source Document ID'] == doc]
        covered_plans.update((r['source'],r['line']) for r in base_plans)
        recognized = [r for r in customer_oct if r['fields']['Transaction Type'] == 'Journal'
                      and r['fields']['Revenue Plan ID'] in {p['fields']['Revenue Plan ID'] for p in base_plans}
                      and r['fields']['Internal ID'] in {p['fields']['Journal Internal ID'] for p in base_plans}
                      and r['fields']['Account Number'] in {'2200','4000'}]
        cover(recognized)
        revenue = amount(recognized,'4000',False)
        deferred = amount(recognized,'2200')
        planned = sum((dec(p['fields']['Planned Amount']) for p in base_plans),Decimal())
        plan_recognized = sum((dec(p['fields']['Recognized Amount']) for p in base_plans),Decimal())
        rev_checks = []
        if len(base_plans) != 1 or any((p['fields']['Recognition Start'],p['fields']['Recognition End Exclusive'])
                    != (service_start.isoformat(),service_end.isoformat()) for p in base_plans):
            rev_checks.append(f'The {CURRENT_MONTH} base revenue plan segment is missing, duplicated or has different dates.')
        if (planned,plan_recognized,deferred) != (base_recognition,revenue,revenue):
            rev_checks.append('Signed base service amount, plan amounts and GL 2200/4000 do not tie.')
        add(name,doc,f'{CURRENT_MONTH} base platform recognition',base_recognition,revenue,
            f'USD {base["subscription_fee"]} × {(service_end-service_start).days} {CURRENT_MONTH} service days ÷ 365. Tie plan segment and journal ID to 2200 debit and 4000 credit.',
            checks=rev_checks,records=[*base_plans,*recognized],contracts=contracts[:1],context=context,
            next_action=f'Compare the {CURRENT_MONTH} revenue plan segment with the linked recognition journal.')

        original_start = date.fromisoformat(base['effective_from'])
        original_end = date.fromisoformat(base['effective_to']) + timedelta(days=1)
        advance_rows = [item for item in activity if item['line']['fields']['product_id'] == 'prod_platform'
                        and item not in later_catchup
                        and item['line']['fields']['period_start'][:10] < END.isoformat()
                        and item['line']['fields']['period_end'][:10] > START.isoformat()]
        if base['Billing_type'] == 'Monthly':
            anchor = original_start.day
            dates = [period.replace(day=min(anchor,monthrange(period.year,period.month)[1]))
                     for period in (OPENING_DATE,START,END)]
            intervals = list(zip(dates,dates[1:]))
        else:
            intervals = [(original_start,original_end)]
        matched_ids = set()
        for start, end in intervals:
            if start < original_start or start >= service_end or end <= service_start:
                continue
            end = min(end,original_end)
            matched = [item for item in advance_rows
                       if item['line']['fields']['period_start'][:10] == start.isoformat()
                       and item['line']['fields']['period_end'][:10] == end.isoformat()]
            matched_ids.update(item['line']['fields']['id'] for item in matched)
            errors = ['Multiple Stripe platform lines match the same signed advance interval.'] if len(matched) > 1 else []
            add(name,doc,f'Platform advance covering {CURRENT_MONTH}',dec(base['platform_fee']),stripe_amount(matched,net=True),
                f'{start.isoformat()} to {end.isoformat()} (exclusive). Full signed advance vs net Stripe platform invoice for the same interval.',
                checks=errors,records=invoice_evidence(matched),contracts=contracts[:1],context=context,
                invoice_comparison=True,next_action='Trace the full signed advance to the matching Stripe service interval.')
        for item in advance_rows:
            if item['line']['fields']['id'] not in matched_ids:
                add(name,doc,'Unmatched platform invoice',Decimal(),stripe_amount([item],net=True),
                    f'Stripe platform line overlaps {CURRENT_MONTH} but has no matching signed advance interval.',
                    checks=['No advance interval match for this Stripe line.'],records=invoice_evidence([item]),
                    contracts=contracts,context=context,invoice_comparison=True,
                    next_action='Verify the service dates and billing terms supporting the unmatched invoice.')

        for amendment in amendments[doc]:
            revised = amendment['fields']
            start = max(service_start,date.fromisoformat(revised['effective_from']))
            end = min(service_end,date.fromisoformat(revised['effective_to'])+timedelta(days=1))
            increment = dec(revised['subscription_fee'])-dec(base['subscription_fee'])
            if start >= end or not increment:
                continue
            expected_increment = money(increment*(end-start).days/365)
            amendment_plan = [r for r in plans_customer[ns] if r['fields']['Source Document ID'] == revised['document_id']]
            covered_plans.update((r['source'],r['line']) for r in amendment_plan)
            plan_ids = {r['fields']['Revenue Plan ID'] for r in amendment_plan}
            journal_ids = {r['fields']['Journal Internal ID'] for r in amendment_plan}
            amendment_gl = [r for r in customer_oct if r['fields']['Transaction Type'] == 'Journal'
                            and r['fields']['Account Number'] in {'2200','4000'}
                            and r['fields']['Revenue Plan ID'] in plan_ids and r['fields']['Internal ID'] in journal_ids]
            cover(amendment_gl)
            plan_checks = []
            if not amendment_plan:
                plan_checks.append(f'The signed {CURRENT_MONTH} amendment is absent from the revenue plan.')
            elif (len(amendment_plan) != 1 or
                  any((r['fields']['Recognition Start'],r['fields']['Recognition End Exclusive']) !=
                      (start.isoformat(),end.isoformat()) for r in amendment_plan) or
                  sum(dec(r['fields']['Planned Amount']) for r in amendment_plan) != expected_increment):
                plan_checks.append(f'The {CURRENT_MONTH} amendment segment differs from signed dates or consideration.')
            if amount(amendment_gl,'2200') != amount(amendment_gl,'4000',False):
                plan_checks.append('The amendment recognition GL debit and credit differ.')
            if amendment_plan and sum(dec(r['fields']['Recognized Amount']) for r in amendment_plan) != amount(amendment_gl,'4000',False):
                plan_checks.append('The posted amendment plan amount differs from the linked GL.')
            basis = f'(USD {revised["subscription_fee"]} − USD {base["subscription_fee"]}) × {(end-start).days} service days ÷ 365.'
            add(name,doc,f'{CURRENT_MONTH} amendment recognition',expected_increment,amount(amendment_gl,'4000',False),basis,
                checks=plan_checks,insight=(f'The signed amendment raises the annual rate from ${dec(base["subscription_fee"]):,.2f} to '
                    f'${dec(revised["subscription_fee"]):,.2f} starting {start.isoformat()}. Base recognition posted; the incremental plan and GL amount require review.'
                    if not amendment_plan else ''),records=[*amendment_plan,*amendment_gl,*base_plans,*recognized],
                contracts=[contracts[0],amendment],context=context,
                next_action=f'Review the signed amendment against the revenue plan and posted {CURRENT_MONTH} recognition.')
            if f'{CURRENT_MONTH} upgrade catch-up' in amendment.get('text',''):
                add(name,doc,f'{CURRENT_MONTH} amendment billing catch-up',expected_increment,stripe_amount(later_catchup),
                    basis+f' Signed catch-up covers {CURRENT_MONTH} service; related {NEXT_MONTH} supplement is evidence.',
                    insight=f'The signed amendment specifies an {CURRENT_MONTH}-service catch-up. No matching supplemental Stripe invoice was found.' if not later_catchup else '',
                    records=invoice_evidence(later_catchup),contracts=[amendment],context=context,invoice_comparison=True,
                    next_action=f'Trace the signed {CURRENT_MONTH} catch-up to the supplemental Stripe invoice.')

        # Validate the recorded presentation reclass against the posted basis only.
        opening_deferred = [r for r in openings_customer[ns] if r['fields']['Account Number']=='2200']
        reclass = [r for r in customer_oct if r['fields']['Transaction Type']=='Journal'
                   and r['fields']['Memo']=='Period-end platform contract asset presentation'
                   and r['fields']['Account Number'] in {'1160','2200'}]
        cover(reclass)
        billed_gl = [r for r in customer_oct if r['fields']['Transaction Type']=='Invoice' and r['fields']['Account Number']=='2200']
        recognized_gl = [r for r in customer_oct if r['fields']['Transaction Type']=='Journal' and r['fields']['Account Number']=='2200' and r not in reclass]
        posted_presentation = amount(reclass,'1160')
        defer_open = (dec(opening_deferred[0]['fields']['Credit Balance']) - dec(opening_deferred[0]['fields']['Debit Balance'])) if len(opening_deferred)==1 else None
        reclass_target = max(Decimal(),amount(recognized_gl,'2200') - (defer_open + amount(billed_gl,'2200',False))) if defer_open is not None else None
        checks = [] if posted_presentation == amount(reclass,'2200',False) else ['Recorded 1160 debit and 2200 credit differ.']
        add(name,doc,'Platform contract asset presentation',reclass_target,posted_presentation,
            f'Posted basis: max(0, posted 2200 recognition debits − {OPENING_DATE:%B %-d} deferred revenue − {CURRENT_MONTH} posted platform billing).',
            checks=checks,records=[*opening_deferred,*billed_gl,*recognized_gl,*reclass],context=context,
            next_action='Trace the existing platform presentation entry to the posted deferred balance.')

    for record in plans:
        if (record['source'],record['line']) not in covered_plans:
            fields = record['fields']
            add(fields['Customer Internal ID'],fields['Source Document ID'],f'Other {CURRENT_MONTH} revenue plan',None,
                dec(fields['Recognized Amount']),f'{CURRENT_MONTH} plan segment has no matched contract recognition check.',
                checks=[f'Unmatched {CURRENT_MONTH} revenue plan segment.'],records=[record],
                next_action='Verify the contract and recognition journal associated with the plan.',force='Fail')

    for record in october:
        if (record['source'],record['line']) in covered:
            continue
        f = record['fields']
        add(f['Customer Internal ID'],'',f'Other {CURRENT_MONTH} GL activity',None,
            abs(dec(f['Debit'])-dec(f['Credit'])),
            f'{CURRENT_MONTH} GL source row sits outside the matched invoices, usage accruals, revenue recognition and presentation entries.',
            checks=[f'{f["Document Number"]} · account {f["Account Number"]} · {f["Memo"]}'],
            records=[record],context=messages_with(messages,'The extract contains the usage accruals'),
            next_action='Identify the purpose and supporting source for the unmatched GL activity.',force='Fail')
    invoice_rows = [row for row in rows if row['invoice_comparison']]
    comparable = [row['fields'] for row in invoice_rows if row['fields']['difference'] != '']
    expected = sum((dec(f['expected']) for f in comparable),Decimal())
    billed = sum((dec(f['recorded']) for f in comparable),Decimal())
    deltas = [dec(f['difference']) for f in comparable]
    comparison = {'expected':fmt(expected),'actual':fmt(billed),'net_gap':fmt(expected-billed),
                  'short':fmt(sum((d for d in deltas if d > 0),Decimal())),
                  'over':fmt(-sum((d for d in deltas if d < 0),Decimal())),
                  'unresolved':len(invoice_rows)-len(comparable)}
    return {'rows':rows,'issues':[],'opening_date':OPENING_DATE.isoformat(),'comparison':comparison,
            'counts':dict(Counter(row['status'] for row in rows))}
