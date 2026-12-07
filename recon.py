"""Read source bytes and reconcile the executed contracts to the register."""
import base64
import csv
import io
import json
import re
import shutil
import subprocess
import tempfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

from openpyxl import load_workbook
from pypdf import PdfReader
from contract_terms import HEADERS, extract
from october import SOURCE_NAMES, enrich
from input_checks import input_guard, period_warnings

HERE = Path(__file__).resolve().parent
DEFAULT = HERE / 'sample_inputs'
ALLOWED = {'.zip', '.pdf', '.csv', '.xlsx', '.xlsm', '.xls', '.jpg', '.jpeg'}
REGISTER = {'document_id','contract_id','salesforce_account_id','document_type',
            'document_filename','signed_at','effective_from','effective_to',
            'supersedes_document_id','billing_loaded_at','approval_reference'}
TERMS = ('Billing_type','subscription_fee','platform_fee','included_runs','overage_fee_per_run')
MAX_BYTES = 80 * 1024 * 1024


def unpack(files):
    expanded = 0
    def walk(name, data, depth):
        nonlocal expanded
        expanded += len(data)
        if expanded > MAX_BYTES or depth > 3:
            raise ValueError('Upload exceeds the expanded file or nested archive limit.')
        if Path(name).suffix.lower() != '.zip':
            yield name, data
            return
        with ZipFile(io.BytesIO(data)) as archive:
            for item in archive.infolist():
                path = PurePosixPath(item.filename)
                if item.is_dir() or any(part.startswith(('.', '__MACOSX')) for part in path.parts):
                    continue
                if item.file_size > MAX_BYTES - expanded:
                    raise ValueError('Upload exceeds the expanded file limit.')
                yield from walk(name + '/' + str(path), archive.read(item), depth + 1)
    for name, data in files:
        yield from walk(name, data, 0)


def read_tables(name, data):
    ext = Path(name).suffix.lower()
    if ext == '.csv':
        yield '', csv.reader(io.StringIO(data.decode('utf-8-sig'), newline=''))
        return
    if ext == '.xls':
        converter = shutil.which('libreoffice') or shutil.which('soffice')
        if not converter:
            raise ValueError('Install LibreOffice or export the workbook as XLSX.')
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'register.xls'
            source.write_bytes(data)
            subprocess.run([str(converter), '-env:UserInstallation=' + (Path(folder)/'profile').as_uri(),
                            '--headless','--convert-to','xlsx','--outdir',folder,str(source)],
                           capture_output=True, check=True, timeout=40)
            data = source.with_suffix('.xlsx').read_bytes()
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        for sheet in workbook:
            yield sheet.title, sheet.values
    finally:
        workbook.close()


def source_string(value):
    if isinstance(value, datetime):
        return value.isoformat(sep=' ')
    return '' if value is None else str(value)


def ocr(name, data):
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / Path(name).name
        source.write_bytes(data)
        if not shutil.which('tesseract'):
            raise ValueError('Install Tesseract to read scanned contracts.')
        pages = [source]
        if source.suffix.lower() == '.pdf':
            prefix = Path(folder) / 'page'
            subprocess.run(['pdftoppm','-r','180','-png',str(source),str(prefix)],
                           check=True,timeout=40,capture_output=True)
            pages = sorted(Path(folder).glob('page-*.png'))
        return '\n'.join(subprocess.check_output(
            ['tesseract',str(page),'stdout','--psm','6'],timeout=30,stderr=subprocess.DEVNULL).decode()
            for page in pages)


def scan(files):
    assets, pdfs, registers, inventory, errors = [], [], [], [], []
    headers, extras, originals = [], defaultdict(list), {}
    for name, data in unpack(files):
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED:
            inventory.append({'name':name,'state':'Unrecognized, not used'})
            continue
        filename = Path(name).name
        originals.setdefault(name,data)
        source = {'name': name, 'filename': filename, 'data': base64.b64encode(data).decode()}
        entry = {'name': name, 'state': 'Outside Part 1'}
        inventory.append(entry)
        if filename.lower() in SOURCE_NAMES:
            extras[filename.lower()].append((name, data))
            entry['state'] = 'Reconciliation evidence'
            continue
        try:
            if ext in {'.csv','.xlsx','.xlsm','.xls'}:
                for tab, values in read_tables(name, data):
                    columns = [source_string(value).strip() for value in next(values, ())]
                    if not {'document_id','contract_id'}.issubset(columns) and not filename.lower().startswith('contract_register'):
                        continue
                    if not REGISTER.issubset(columns) or len(set(filter(None, columns))) != len(list(filter(None, columns))):
                        missing = ', '.join(sorted(REGISTER - set(columns)))
                        raise ValueError('Missing required column · ' + missing if missing else 'Duplicate register columns.')
                    headers = list(dict.fromkeys([*headers, *filter(None, columns)]))
                    if 'id' not in source:
                        source['id'] = len(assets)
                        assets.append(source)
                    entry['state'] = 'Contract register'
                    for line, values_row in enumerate(values, 2):
                        if any(value is not None and value != '' for value in values_row):
                            if any(value not in (None,'') for value in values_row[len(columns):]):
                                raise ValueError(f'Unexpected values beyond register headers on row {line}.')
                            row = {key: source_string(value) for key, value in zip(columns, values_row) if key}
                            registers.append({'fields': row, 'source': source['id'], 'line': line, 'tab': tab})
                continue
            text = ''
            if ext == '.pdf':
                pages = [page.extract_text(extraction_mode='layout') for page in PdfReader(io.BytesIO(data)).pages]
                text = '\n'.join(page or '' for page in pages)
            expected = bool(re.match(r'^(?:AM-)?OF-', filename, re.I) or 'contracts' in PurePosixPath(name).parts[:-1])
            if not text.strip():
                text = ocr(name, data)
            if not expected and not re.search(r'EXECUTED\s+(?:ORDER FORM|AMENDMENT)', text):
                continue
            source['id'] = len(assets)
            assets.append(source)
            fields = extract(filename, text)
            fields['signed_month'] = fields['signed_at'][:7]
            pdfs.append({'fields': fields, 'source': source['id'], 'text': text, 'inherited': {}})
            entry['state'] = 'Executed contract'
        except Exception as error:
            entry['state'] = 'Read error'
            detail = f'{name} — {error}'
            errors.append(detail)
            if ext in {'.pdf','.jpg','.jpeg'}:
                if 'id' not in source:
                    source['id'] = len(assets)
                    assets.append(source)
                pdfs.append({'fields': {'document_filename': filename}, 'source': source['id'],
                             'text': '', 'inherited': {}, 'error': str(error)})
    failures = input_guard(extras, bool(headers), any(not doc.get('error') for doc in pdfs))
    failures.extend(e for e in errors if 'Missing required column' in e or 'Duplicate register columns' in e)
    snapshot = reconcile(pdfs if not failures else [], registers if not failures else [], headers, assets, inventory, errors)
    warnings = [f"Unrecognized file, not used · {PurePosixPath(entry['name']).name}" for entry in inventory if entry['state'] in
                {'Outside Part 1','Unrecognized, not used'}]
    snapshot['input_checks'] = {'blocked':bool(failures),'messages':[*failures,*warnings,*period_warnings(extras)]
                                 if not failures else [*failures,*warnings]}
    snapshot = enrich(snapshot, extras)
    included = {asset['name'] for asset in assets}
    for name,data in originals.items():
        if name not in included:
            assets.append({'id':len(assets),'name':name,'filename':Path(name).name,
                           'data':base64.b64encode(data).decode()})
    return snapshot


def indexes(records):
    documents, originals = defaultdict(list), defaultdict(list)
    for item in records:
        fields = item['fields']
        if fields.get('document_id'):
            documents[fields['document_id']].append(item)
        if fields.get('document_type') == 'order_form' and fields.get('contract_id'):
            originals[fields['contract_id']].append(item)
    return documents, originals


def row_checks(item, side, documents, originals):
    if item is None:
        return []
    fields = item['fields']
    doc, contract = fields.get('document_id'), fields.get('contract_id')
    notes = []
    if item.get('error'):
        return [f'{side} extraction failed — {item["error"]}']
    if not doc or not contract:
        notes.append(f'{side} is missing a join ID')
    if doc and len(documents[doc]) > 1:
        notes.append(f'{side} duplicate document ID')
    if contract and len(originals[contract]) > 1:
        notes.append(f'{side} duplicate original contract ID')
    parent = fields.get('supersedes_document_id')
    kind = fields.get('document_type')
    if kind == 'amendment':
        matches = documents.get(parent, [])
        original = matches[0] if len(matches) == 1 else None
        original_fields = original['fields'] if original else {}
        identity = 'customer_name' if side == 'Contract' else 'salesforce_account_id'
        if (not original or parent == doc or original_fields.get('document_type') != 'order_form'
                or original_fields.get('contract_id') != contract
                or not fields.get(identity) or original_fields.get(identity) != fields.get(identity)):
            notes.append(f'{side} original document is missing, ambiguous or inconsistent')
        elif side == 'Contract':
            for term in TERMS:
                if term not in fields and term in original_fields:
                    fields[term] = original_fields[term]
                    item['inherited'][term] = original['source']
    elif kind != 'order_form' or parent:
        notes.append(f'{side} document type or original document reference is invalid')
    return notes


def date_only(raw):
    raw = raw or ''
    return raw[:10] if re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:[T ].*)?', raw) else raw


def reconcile(pdfs, registers, register_headers, assets, inventory, errors):
    sides = [pdfs, registers]
    lookups = [indexes(records) for records in sides]
    groups = defaultdict(lambda: [[], []])
    for side, records in enumerate(sides):
        for index, item in enumerate(records):
            fields = item['fields']
            doc, contract = fields.get('document_id'), fields.get('contract_id')
            key = (doc, contract) if doc and contract else (side, index, 'missing')
            groups[key][side].append(item)
            item['checks'] = row_checks(item, ('Contract','Register')[side], *lookups[side])
    output = []
    for pair in groups.values():
        unique = all(len(side) == 1 for side in pair)
        matches = [(pair[0][0],pair[1][0])] if unique else (
            [(record,None) for record in pair[0]] + [(None,record) for record in pair[1]])
        for pdf, register in matches:
            findings = [finding for source in (pdf, register) if source for finding in source['checks']]
            p = pdf['fields'] if pdf else {}
            r = register['fields'] if register else {}
            if pdf and not register:
                findings.append('No unique register match on document ID and contract ID')
            if register and not pdf:
                findings.append('No unique contract match on document ID and contract ID')
            if unique:
                for field in ('document_type','document_filename','supersedes_document_id','effective_from'):
                    left, right = p.get(field,''), r.get(field,'')
                    if field == 'document_filename' and Path(left).suffix.lower() in {'.jpg','.jpeg'}:
                        left = Path(left).stem
                        right = Path(right).stem
                    if field == 'effective_from':
                        right = date_only(right)
                    if left != right:
                        findings.append(f'{field} differs')
                try:
                    pdf_end = date.fromisoformat(p['effective_to'])
                    register_end = date.fromisoformat(date_only(r.get('effective_to')))
                    if register_end not in (pdf_end, pdf_end + timedelta(days=1)):
                        findings.append('effective_to differs')
                    if p['signed_month'] != date.fromisoformat(date_only(r.get('signed_at'))).isoformat()[:7]:
                        findings.append('Signed month differs')
                except (KeyError, ValueError, OverflowError):
                    findings.append('Effective end or signed date is missing or invalid')
            if pdf and not pdf.get('error'):
                missing = [field for field in TERMS if field not in p]
                if missing:
                    findings.append('Missing contract terms — ' + ', '.join(missing))
            output.append({'contract': pdf,'register': register,'checks': findings,
                           'status': 'Fail' if findings else 'Pass'})
    output.sort(key=lambda row: ((row['contract'] or row['register'])['fields'].get('supersedes_document_id')
                                 or (row['contract'] or row['register'])['fields'].get('document_id',''),
                                 (row['contract'] or row['register'])['fields'].get('effective_from','')))
    return {'rows': output, 'assets': assets, 'inventory': inventory, 'errors': errors,
            'counts': {'contracts': len(pdfs), 'register': len(registers)},
            'headers': {'contract': [*HEADERS,'signed_month'], 'register': register_headers or sorted(REGISTER)}}


def sample_files():
    # Prefer the extracted contestant folder, so its sources can be opened individually.
    candidates = [DEFAULT]
    for folder in candidates:
        if (folder / 'contracts').is_dir() and (folder / 'contract_register.csv').is_file():
            for path in sorted(folder.rglob('*')):
                if path.is_file() and path.suffix.lower() in ALLOWED - {'.zip'}:
                    yield str(path.relative_to(folder)), path.read_bytes()
            return
        if folder.is_dir():
            archive = next(folder.glob('*.zip'), None)
            if archive:
                yield archive.name, archive.read_bytes()
                return
    raise ValueError('Billing Battle files were not found. Drop their ZIP or the contract files and register.')
