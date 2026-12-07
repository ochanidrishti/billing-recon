"""Reconcile Stripe invoices and credit notes in integer minor units."""
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

STRIPE = {'stripe_invoices.csv', 'stripe_invoice_lines.csv', 'stripe_credit_notes.csv',
          'stripe_credit_note_lines.csv'}
DESCRIPTIONS = {'P': 'platform subscription', 'U': 'workflow run overage'}


def grouped(records, key):
    result = defaultdict(list)
    for record in records:
        result[record['fields'].get(key,'')].append(record)
    return result


def lookup(index, key):
    matches = index.get(key, []) if key else []
    return matches[0] if len(matches) == 1 else None


def date_part(raw):
    try:
        return date.fromisoformat((raw or '')[:10])
    except ValueError:
        return None


def cents(raw):
    if not re.fullmatch(r'-?\d+', raw or ''):
        raise ValueError('Expected integer minor units')
    return int(raw)


def dollars(value):
    return f'{Decimal(value)/100:.2f}'


def flag(detail, records=(), context=()):
    return {'detail':detail,'records':[r for r in records if r], 'context':list(context)}


def invoice_master(snapshot, tables, accounts, messages):
    invoice_rows = tables.get('stripe_invoices.csv', [])
    lines = tables.get('stripe_invoice_lines.csv', [])
    notes = tables.get('stripe_credit_notes.csv', [])
    credit_lines = tables.get('stripe_credit_note_lines.csv', [])
    invoice_ids = grouped(invoice_rows,'id')
    line_ids = grouped(lines,'id')
    note_ids = grouped(notes,'id')
    credits_by_line_id = grouped(credit_lines,'id')
    lines_by_invoice = grouped(lines,'invoice_id')
    credits_by_note = grouped(credit_lines,'credit_note_id')
    account_by_stripe = grouped([r for records in accounts.values() for r in records], 'StripeCustomerId__c')
    master_by_contract = defaultdict(list)
    for row in snapshot['rows']:
        contract = (row['contract'] or {}).get('fields',{})
        if contract.get('document_type') == 'order_form' and row['register']:
            master_by_contract[contract['contract_id']].append(row)
    number_counts = Counter(i['fields'].get('number','') for i in invoice_rows)
    issues = [flag(f'Missing {name}') for name in sorted(STRIPE) if name not in tables]
    invoice_flags, line_flags, related_credits = defaultdict(list), defaultdict(list), defaultdict(list)

    def context_for(account_name, credit_number=''):
        short = account_name.split(',')[0].casefold().strip()
        return [ref for ref, message in messages.items() if
                (credit_number and credit_number in message['text']) or
                (short and short in message['text'].casefold())]

    for line in lines:
        f = line['fields']
        if not lookup(invoice_ids, f.get('invoice_id')):
            issues.append(flag('Invoice line has no unique matching Stripe invoice.',[line]))

    for credit in credit_lines:
        if not lookup(note_ids, credit['fields'].get('credit_note_id')):
            issues.append(flag('Credit line has no unique matching Stripe credit note.',[credit]))

    for note in notes:
        n = note['fields']
        nid, iid = n.get('id',''), n.get('invoice_id','')
        invoice = lookup(invoice_ids, iid)
        account = lookup(account_by_stripe,n.get('customer_id'))
        context = context_for((account or {}).get('fields',{}).get('AccountName',''),nid)
        header_errors = []
        matched_credits = credits_by_note[nid]
        if not lookup(note_ids,nid):
            header_errors.append('Credit note ID is missing or duplicated.')
        if not invoice:
            header_errors.append('Credit note has no unique matching Stripe invoice.')
        elif any(n.get(key) != invoice['fields'].get(key) for key in ('customer_id','currency')):
            header_errors.append('Credit customer or currency differs from the original invoice.')
        if n.get('currency','').lower() != 'usd':
            header_errors.append('Credit currency is outside the USD invoice scope.')
        if n.get('status') not in ('issued','void'):
            header_errors.append('Credit note status is neither issued nor void.')
        if not matched_credits:
            header_errors.append('Credit note has no credit lines.')
        try:
            total = cents(n.get('amount'))
            if total < 0 or total != sum(cents(r['fields'].get('amount')) for r in matched_credits):
                header_errors.append('Credit note amount differs from the sum of its credit lines.')
        except ValueError:
            header_errors.append('Credit amount is missing or invalid.')
        for detail in header_errors:
            entry = flag(detail,[note,*matched_credits,invoice],context)
            (invoice_flags[iid] if invoice else issues).append(entry)
        for credit in matched_credits:
            f = credit['fields']
            lid = f.get('invoice_line_item_id','')
            original = lookup(line_ids,lid)
            related = bool(original and original['fields']['invoice_id'] == iid and invoice)
            errors = []
            if not lookup(credits_by_line_id,f.get('id')):
                errors.append('Credit line ID is missing or duplicated.')
            if not related:
                errors.append('Credit line does not identify a unique original line on the credited invoice.')
            if related:
                raw = original['fields']
                if any(not date_part(f.get(a)) or date_part(f.get(a)) != date_part(raw.get(b))
                       for a,b in [('service_start','period_start'),('service_end_exclusive','period_end')]):
                    errors.append('Credit service dates differ from the original invoice line.')
            try:
                amount = cents(f.get('amount'))
                if amount < 0:
                    errors.append('Credit line amount must be nonnegative before applying its sign.')
            except ValueError:
                amount = 0
                errors.append('Credit line amount is missing or invalid.')
            for detail in errors:
                entry = flag(detail,[note,credit,original],context)
                (line_flags[lid] if related else invoice_flags[iid] if invoice else issues).append(entry)
            if related:
                related_credits[lid].append({'note':note,'line':credit,
                    'valid':not (errors or header_errors),
                    'applied':-amount if not (errors or header_errors) and n.get('status') == 'issued' else 0,
                    'context':context})

    output = []
    for invoice in invoice_rows:
        h = invoice['fields']
        iid = h.get('id','')
        customer = h.get('customer_id','')
        number = h.get('number','')
        account = lookup(account_by_stripe,customer)
        name = (account or {}).get('fields',{}).get('AccountName','')
        context = context_for(name)
        children = lines_by_invoice[iid]
        checks = list(invoice_flags[iid])
        contract_checks = []

        def check(condition, text, *records):
            if not condition:
                checks.append(flag(text,records or [invoice],context))
        check(bool(lookup(invoice_ids,iid)), 'Invoice ID is missing or duplicated.')
        check(number and number_counts[number] == 1, 'Invoice number is missing or duplicated.')
        check(bool(account), 'Stripe customer ID has no unique Salesforce account.')
        check(bool(children), 'Invoice has no matching Stripe invoice lines.')
        check(h.get('currency','').lower() == 'usd', 'Invoice currency is outside the USD scope.')
        created = date_part(h.get('created'))
        finalized = date_part(h.get('finalized_at'))
        try:
            timestamps_valid = (created and finalized and created <= finalized and
                                datetime.fromisoformat(h['created']) <= datetime.fromisoformat(h['finalized_at']))
        except (TypeError, ValueError):
            timestamps_valid = False
        check(timestamps_valid, 'Created or finalized date is invalid, or finalization precedes creation.')
        parsed = re.fullmatch(r'RC-(\d{6})-(\d+)-([PU])',number)
        contract = None
        kind = parsed[3] if parsed else ''
        check(bool(parsed), 'Invoice number does not match RC-YYMMDD-contract-P/U.')
        if parsed:
            check(finalized and finalized.strftime('%y%m%d') == parsed[1],
                  'Invoice number date differs from finalized date.')
            matches = master_by_contract.get('CT-' + parsed[2],[])
            contract = matches[0] if len(matches) == 1 else None
            if not contract:
                contract_checks.append(flag('Invoice number contract ID has no unique order form in Master Contract.',[invoice],context))
            elif account:
                sf = account['fields']
                if not (sf.get('AccountId') == contract['register']['fields'].get('salesforce_account_id')
                        and sf.get('NetSuiteCustomerInternalId__c') == parsed[2]):
                    contract_checks.append(flag(
                        'Invoice number contract token and Stripe customer do not tie to the same Salesforce account.',
                        [invoice,account,contract['register']],context))
                if contract['status'] != 'Pass':
                    contract_checks.append(flag('Matched order form has unresolved Master Contract checks.',
                                                [invoice,contract['register']],context))
        try:
            subtotal = cents(h.get('subtotal'))
            discount = cents(h.get('total_discount_amount'))
            total = cents(h.get('total'))
            line_amount = sum(cents(l['fields'].get('amount')) for l in children)
            line_discount = sum(cents(l['fields'].get('discount_amount')) for l in children)
            check((line_amount,line_discount,line_amount-line_discount) == (subtotal,discount,total),
                  'Stripe line amounts and discounts do not tie to the invoice subtotal and total.',
                  invoice,*children)
        except ValueError:
            check(False,'Invoice or line amount is missing or invalid.',invoice,*children)
        for line in children or [None]:
            f = line['fields'] if line else {}
            lid = f.get('id','')
            row_checks = [*checks,*line_flags[lid]]
            credits = related_credits[lid]
            adjustment = sum(c['applied'] for c in credits)
            fields = {'customer_name': name,'customer_id':customer,'invoice_id':iid,'number':number,
                      'prelim_date':created.isoformat() if created else '',
                      'final_date':finalized.isoformat() if finalized else '',
                      'units':f.get('quantity',''),'adjustment_amount':dollars(adjustment) if line else ''}
            formulas = {}
            if line:
                if not lookup(line_ids,lid):
                    row_checks.append(flag('Invoice line ID is missing or duplicated.',[line],context))
                if kind and f.get('description','').strip().casefold() != DESCRIPTIONS[kind]:
                    row_checks.append(flag(f'Invoice number type {kind} differs from the line description.',[invoice,line],context))
                start,end = date_part(f.get('period_start')),date_part(f.get('period_end'))
                if not start or not end or start >= end:
                    row_checks.append(flag('Invoice line service period is missing or invalid.',[line],context))
                elif kind and finalized and ((kind == 'P' and finalized != start) or
                                              (kind == 'U' and finalized != end)):
                    boundary = 'period start for P' if kind == 'P' else 'exclusive period end for U'
                    row_checks.append(flag(f'Finalized date does not match the line {boundary}.',[invoice,line],context))
                if kind and created and ((kind == 'P' and created > (start or created)) or
                                         (kind == 'U' and created < (end or created))):
                    row_checks.append(flag('Preliminary date is inconsistent with the line billing period.',
                                           [invoice,line],context))
                try:
                    amount = cents(f.get('amount'))
                    fields['amount'] = dollars(amount)
                    quantity = cents(f.get('quantity'))
                    rate = Decimal(f.get('unit_amount_decimal',''))
                    rounded = int((rate * quantity).quantize(Decimal(1),rounding=ROUND_HALF_UP))
                    if rounded != amount:
                        row_checks.append(flag('Line units × unit price does not tie to the Stripe line amount.',
                                               [line],context))
                    formulas['amount'] = f'{amount:,} Stripe minor units ÷ 100 = USD {dollars(amount)}'
                    if -adjustment > amount:
                        row_checks.append(flag('Issued credits exceed the original invoice line amount.',
                                               [line,*[c['line'] for c in credits]],context))
                        fields['adjustment_amount'] = ''
                except (ValueError, InvalidOperation, OverflowError):
                    row_checks.append(flag('Invoice line units, unit price or amount is invalid.',[line],context))
                formulas['adjustment_amount'] = ('Negative sum of linked, validated issued credit lines ÷ 100. '
                    'Void credits contribute zero. ' + (f'Result = USD {fields["adjustment_amount"]}'
                    if fields['adjustment_amount'] else 'Amount requires review.'))
            output.append({'status':'Fail' if row_checks or contract_checks else 'Pass','fields':fields,
                           'flags':[*row_checks,*contract_checks],'source_flags':row_checks,'contract_flags':contract_checks,'invoice':invoice,'line':line,'account':account,
                           'contract':contract['contract'] if contract else None,
                           'credits':credits,'formulas':formulas,'context':context})
    for line in lines:
        f = line['fields']
        if f.get('invoice_id') not in invoice_ids or not f.get('invoice_id'):
            output.append({'status':'Fail','fields':{'invoice_id':f.get('invoice_id',''),'units':f.get('quantity','')},
                           'flags':[flag('Invoice line has no matching Stripe invoice.',[line])],
                           'invoice':None,'line':line,'account':None,'contract':None,
                           'credits':[],'formulas':{},'context':[]})
    return {'rows':output,'issues':issues}
