"""Streamlit entry point for Billing Recon."""
from datetime import date
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile
import os
import subprocess
import sys

import streamlit as st
import streamlit.components.v1 as components

from input_checks import COLUMNS
from recon import REGISTER

HERE = Path(__file__).resolve().parent
MAX_UPLOAD = 25 * 1024 * 1024

st.set_page_config(page_title='Billing Recon', layout='wide')
st.title('Billing Recon')
st.caption('Reconcile signed terms and usage against Stripe billing and NetSuite postings.')

st.markdown('**Before you upload:** Select the month the customer received the service. '
            'For example, use October 2026 for October usage invoiced on November 1.')

with st.expander('Required exports and how they link'):
    st.markdown("""
This app expects the export layout below. A supported file type alone is insufficient.
Upload one complete set for the same customers and close. Keep the source IDs as exported.

| Export group | What Billing Recon matches |
| --- | --- |
| Executed contracts and contract register | Document ID and contract ID, with the original document ID for amendments. |
| Salesforce, product mapping and usage | Salesforce account ID → effective product account mapping → product account ID on usage. Daily usage ties to batch ID and service date. |
| Stripe invoices and credits | Salesforce’s Stripe customer ID → invoice ID → invoice lines. Credit note lines link back to the original invoice line ID. |
| NetSuite | Salesforce’s NetSuite customer ID and Stripe transaction IDs on GL **External Source ID**. Include GL detail, previous month-end balances and revenue plan detail. |
| Billing follow-ups | `billing_followups.pdf` provides written approval and exception context. |

Include close-month usage and batch controls, previous month-end opening balances, and any following-month invoices or postings for the selected service month. Stripe export amounts are in cents. The current checks are for USD.

**Required filenames and CSV headers**
""")
    st.code('\n\n'.join(f'{name}\n{columns}' for name,columns in {
        'contract_register.csv': ','.join(sorted(REGISTER)), **COLUMNS}.items()),language='text')
    st.caption('Include executed contract files separately from the register. '
               'Missing required files or columns are listed in Controls and prevent totals.')

with st.form('sources'):
    close = st.date_input('Service month', date(2026, 10, 1),
                          help='Select any date in the month the service was delivered. The day does not affect the run.')
    files = st.file_uploader('Drop your exports here', type=['zip','csv','pdf','xlsx','xlsm','xls','jpg','jpeg'],
                             accept_multiple_files=True)
    st.caption('Files are processed on the hosted server. Use sample or sanitized data.')
    submitted = st.form_submit_button('Run reconciliation', type='primary')

if submitted:
    st.session_state.pop('workpaper', None)
    if not files or sum(file.size for file in files) > MAX_UPLOAD:
        st.error('Upload a complete source set totaling up to 25 MB.')
    else:
        month = close.strftime('%Y-%m')
        try:
            with st.spinner('Checking your exports…'), TemporaryDirectory() as temp:
                directory = Path(temp)
                source = directory / 'uploads.zip'
                with ZipFile(source,'w',ZIP_STORED) as bundle:
                    for index,file in enumerate(files):
                        name = PurePosixPath(file.name.replace('\\','/')).name
                        bundle.writestr(f'upload-{index}/{name}',file.getvalue())
                result = subprocess.run(
                    [sys.executable,'-B',str(HERE/'run_recon.py'),'--inputs',str(source),
                     '--out',str(directory/'results')],
                    cwd=HERE,env={**os.environ,'BILLING_RECON_MONTH':month},
                    capture_output=True,timeout=120)
                if result.returncode:
                    st.error('The run could not finish. Check the file formats and try again.')
                else:
                    st.session_state.workpaper = (month,(directory/'results'/'Billing Recon.html').read_text())
        except subprocess.TimeoutExpired:
            st.error('Processing timed out. Try smaller exports or searchable contract PDFs.')

if 'workpaper' in st.session_state:
    month,html = st.session_state.workpaper
    st.download_button('Download dashboard',html,f'billing-recon-{month}.html','text/html')
    # The local-app notice only applies when the HTML is opened as a saved file.
    html = html.replace('id="savedRunNote"','id="savedRunNote" style="display:none"')
    components.html(html,height=950,scrolling=True)
