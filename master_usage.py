"""Workpaper for daily batch completeness, duplicates and usage ownership."""
from collections import Counter, defaultdict
from close_period import CUTOFF
from datetime import date, datetime

USAGE = 'product_usage.csv'
MAPPING = 'product_account_mapping.csv'
CONTROL = 'usage_batch_controls.csv'


def index(records, key):
    result = defaultdict(list)
    for record in records:
        result[record['fields'].get(key, '')].append(record)
    return result


def integer(raw):
    value = int(raw)
    if value < 0:
        raise ValueError('Negative units')
    return value


def master_usage(tables):
    missing = [name for name in (USAGE, MAPPING, CONTROL) if name not in tables]
    if USAGE in missing:
        return {'batches': [], 'records': [], 'issues': ['Missing ' + name for name in missing], 'totals': {}}

    cutoff_candidates = []
    for row in tables.get(CONTROL,[]):
        try:
            candidate = datetime.fromisoformat(row['fields'].get('extracted_at',''))
            if candidate.utcoffset() is not None:
                cutoff_candidates.append(candidate)
        except (ValueError,TypeError):
            continue
    cutoff = max(cutoff_candidates,default=CUTOFF)
    source = tables[USAGE]
    maps = index(tables.get(MAPPING,[]), 'product_account_id')
    accounts = index(tables.get('salesforce_accounts.csv', []), 'AccountId')
    controls, batches, batch_evidence, potential = (defaultdict(list) for _ in range(4))
    batch_flags = defaultdict(list)
    report, included = [], {}
    duplicate_copies = 0

    def date_batch(row):
        return row['service_date'], row['batch_id']

    for control in tables.get(CONTROL,[]):
        controls[date_batch(control['fields'])].append(control)

    def detail(group, disposition, checks=(), units=None):
        fields = group[0]['fields']
        service, batch = date_batch(fields)
        product = fields['product_account_id']
        effective = [record for record in maps[product]
                     if record['fields']['effective_from'] and record['fields']['effective_from'] <= service
                     and (not record['fields']['effective_to'] or service < record['fields']['effective_to'])]
        sf = effective[0]['fields']['salesforce_account_id'] if len(effective) == 1 else ''
        sf_rows = accounts.get(sf,[]) if sf else []
        account = sf_rows[0]['fields']['AccountName'] if len(sf_rows) == 1 else ''
        findings = list(checks)
        if disposition == 'Included':
            if not account:
                findings.append('Usage has no verified Salesforce owner on the service date; included in batch totals only.')
            if len(effective) > 1:
                findings.append('More than one mapping is effective on the service date.')
        else:
            sf_rows = []
            account = ''
        report.append({'status':'Fail' if findings else 'Pass','checks':findings,
            'fields':{'status':'Fail' if findings else 'Pass','service_date':service,'batch_id':batch,
                      'product_account_id':product,'customer_name':account,'record_id':fields['record_id'],
                      'sku':fields['sku'],'units':str(units) if units is not None else '', 'disposition':disposition},
            'records':group,'mapping':effective,'accounts':sf_rows,
            'valid_batch_id':batch == 'batch-'+service})
        return report[-1]

    for record_id, group in index(source,'record_id').items():
        structurally_valid = []
        for record in group:
            f = record['fields']
            if f['record_status'] != 'active':
                detail([record],'Excluded · inactive')
                continue
            k = date_batch(f)
            try:
                date.fromisoformat(f['service_date'])
                ingestion = datetime.fromisoformat(f['ingested_at'])
                if ingestion > cutoff:
                    detail([record],'Excluded · after cutoff')
                    continue
            except (ValueError,TypeError):
                msg = 'Active record has an invalid service date or ingestion timestamp.'
                batch_flags[k].append(msg)
                batch_evidence[k].append(record)
                detail([record],'Held for review',[msg])
                continue
            structurally_valid.append(record)
        if not structurally_valid:
            continue
        first = structurally_valid[0]['fields']
        if not record_id or any(r['fields'] != first for r in structurally_valid):
            text = f'{record_id or "Blank record ID"} has conflicting active versions or a missing ID. Held out of the control calculation.'
            for record in structurally_valid:
                key = date_batch(record['fields'])
                batch_flags[key].append(text)
                batch_evidence[key].append(record)
                detail([record],'Held for review',[text])
            continue
        included[record_id] = structurally_valid

    replaced = {group[0]['fields']['replaces_record_id'] for group in included.values()
                if group[0]['fields']['replaces_record_id']}
    for record_id, group in included.items():
        first = group[0]['fields']
        key = date_batch(first)
        if record_id in replaced:
            detail(group,'Excluded · superseded')
            continue
        batch_evidence[key].extend(group)
        try:
            units = integer(first['units'])
        except (ValueError,TypeError):
            msg = f'{record_id} has invalid units and is held out of the control calculation.'
            batch_flags[key].append(msg)
            detail(group,'Held for review',[msg])
            continue
        if first['sku'] != 'WORKFLOW_RUN':
            msg = f'{record_id} has an unsupported SKU and is held out of the workflow-run calculation.'
            batch_flags[key].append(msg)
            detail(group,'Held for review',[msg])
            continue
        findings = []
        if len(group) > 1:
            duplicate_copies += len(group)-1
            findings.append(f'{record_id} appears {len(group)} times with {units:,} runs each. One copy counted; {len(group)-1} duplicate source row(s) excluded.')
        if first['batch_id'] != 'batch-' + first['service_date']:
            findings.append(f'{record_id} batch ID does not match its service date.')
        batch_flags[key].extend(findings)
        result = detail(group,'Included',findings,units)
        batches[key].append(result)
        potential[(first['service_date'],first['product_account_id'],first['sku'])].append(result)

    for (service,product,sku), records in potential.items():
        if len(records) > 1:
            finding = f'{product} on {service} has {len(records)} distinct active IDs for {sku}. Counts remain additive pending reviewer confirmation.'
            for row in records:
                row['status'] = row['fields']['status'] = 'Fail'
                row['checks'].append(finding)
                batch_flags[(service,row['fields']['batch_id'])].append(finding)

    workpaper = []
    for (service,batch) in sorted(set(controls) | set(batches) | set(batch_flags)):
        k = (service,batch)
        results, control = batches[k], controls[k]
        n, units = len(results), sum(int(row['fields']['units']) for row in results)
        unassigned = sum(int(row['fields']['units']) for row in results if not row['fields']['customer_name'])
        expected_n = expected_units = None
        checks = list(dict.fromkeys(batch_flags[k]))
        if len(control) != 1:
            checks.append('A unique batch control row is missing or duplicated.')
        else:
            try:
                f = control[0]['fields']
                expected_n = integer(f['distinct_active_record_count'])
                expected_units = integer(f['active_units_total'])
            except (ValueError,TypeError):
                checks.append('The batch control contains an invalid record count or unit total.')
        tied = (expected_n,expected_units) == (n,units)
        if expected_n is not None and expected_units is not None and not tied:
            checks.append(f'Actual less control: {n-expected_n:+,} records and {units-expected_units:+,} runs.')
        if batch != 'batch-' + service:
            checks.append('Batch ID does not match the service date.')
        workpaper.append({'status':'Fail' if checks else 'Pass','checks':checks,'tied':tied,
            'fields':{'status':'Fail' if checks else 'Pass','service_date':service,'batch_id':batch,
                      'usage_records':str(n),'control_records':'' if expected_n is None else str(expected_n),
                      'usage_units':str(units),'control_units':'' if expected_units is None else str(expected_units),
                      'unit_difference':'' if expected_units is None else str(units-expected_units),
                      'unassigned_units':str(unassigned),'tie_status':'Tied' if tied else 'Out of balance' if
                      expected_n is not None and expected_units is not None else 'Control unavailable'},
            'records':batch_evidence[k],'controls':control})
    totals = {'source_rows':len(source),'counted_rows':sum(len(r) for r in batches.values()),
              'duplicate_copies':duplicate_copies,'batches':len(workpaper),
              'tied_batches':sum(row['tied'] for row in workpaper),
              'flags':Counter(r['status'] for r in workpaper)['Fail'],
              'units':sum(int(row['fields']['usage_units']) for row in workpaper),
              'unassigned_units':sum(int(row['fields']['unassigned_units']) for row in workpaper)}
    report.sort(key=lambda r: (r['fields']['service_date'],r['fields']['batch_id'],r['fields']['product_account_id']))
    return {'batches':workpaper,'records':report,'issues':['Missing '+name for name in missing],'totals':totals}
