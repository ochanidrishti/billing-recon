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

HERE = Path(__file__).resolve().parent
MAX_UPLOAD = 25 * 1024 * 1024

st.set_page_config(page_title='Billing Recon', layout='wide')
st.title('Billing Recon')
st.caption('Reconcile signed terms and usage against Stripe billing and NetSuite postings.')

with st.form('sources'):
    close = st.date_input('Close month', date(2026, 10, 1),
                          help='Select any date in the month you are reconciling.')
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
else:
    st.info('Upload contracts, a register, usage and batch controls, Salesforce and product mappings, Stripe invoices and credits, NetSuite exports, and billing follow-up evidence.')
