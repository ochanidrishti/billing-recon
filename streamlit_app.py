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
DEMO = HERE / "demo" / "october-demo.zip"

st.set_page_config(page_title='Billing Recon', layout='wide')
st.title('Billing Recon')
st.markdown('Find what was overbilled, underbilled, or missing from the ledger.')

sample = st.button('Try October sample')

with st.form('sources'):
    close = st.date_input('Service month', date(2026, 10, 1),
                          help='Choose the month the service was delivered. Use October for October usage invoiced in November.')
    files = st.file_uploader('Drop your exports here', type=['zip','csv','pdf','xlsx','xlsm','xls','jpg','jpeg'],
                             accept_multiple_files=True)
    st.caption('Use sample or sanitized files.')
    submitted = st.form_submit_button('Run reconciliation', type='primary')

if sample or submitted:
    st.session_state.pop('workpaper', None)
    if not sample and (not files or sum(file.size for file in files) > MAX_UPLOAD):
        st.error('Upload a complete source set totaling up to 25 MB.')
    else:
        month = '2026-10' if sample else close.strftime('%Y-%m')
        try:
            with st.spinner('Checking your exports…'), TemporaryDirectory() as temp:
                directory = Path(temp)
                source = DEMO
                if not sample:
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
                    st.session_state.workpaper = (month,(directory/'results'/'Billing Recon.html').read_text(),sample)
        except subprocess.TimeoutExpired:
            st.error('Processing timed out. Try smaller exports or searchable contract PDFs.')

if 'workpaper' in st.session_state:
    month,html,is_demo = st.session_state.workpaper
    if is_demo:
        st.caption('October sample · Fictional data')
        st.download_button('Download sample files',DEMO.read_bytes(),DEMO.name,'application/zip')
    st.download_button('Download dashboard',html,f'billing-recon-{month}.html','text/html')
    # The local-app notice only applies when the HTML is opened as a saved file.
    html = html.replace('id="savedRunNote"','id="savedRunNote" style="display:none"')
    components.html(html,height=950,scrolling=True)
