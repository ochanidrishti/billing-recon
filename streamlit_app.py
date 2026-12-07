"""Streamlit entry point for Billing Recon."""
from datetime import date
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZIP_STORED, ZipFile
import logging
import os
import subprocess
import sys

import streamlit as st

from close_period import DEMO_MONTH
from recon import ALLOWED

HERE = Path(__file__).resolve().parent
MAX_UPLOAD = 25 * 1024 * 1024
DEMO = HERE / "demo" / "october-demo.zip"
DEMO_DATE = date.fromisoformat(DEMO_MONTH + "-01")
LOGGER = logging.getLogger(__name__)

st.set_page_config(page_title='Billing Recon', layout='wide')
st.title('Billing Recon')
st.markdown('Compare what customers should have been billed with Stripe and NetSuite.')

sample = st.button('Try October sample', type='primary')

with st.expander('Reconcile your own exports'):
    with st.form('sources', border=False):
        close = st.date_input('Service month', DEMO_DATE,
                              help='Choose the month when the customer received the service.')
        files = st.file_uploader('Drop your exports here', accept_multiple_files=True)
        st.caption('ZIP, CSV, PDF, Excel or JPG · 25 MB total · Use sanitized exports.')
        submitted = st.form_submit_button('Run reconciliation')

if sample or submitted:
    st.session_state.pop('workpaper', None)
    if not sample and (not files or sum(file.size for file in files) > MAX_UPLOAD):
        st.error('Upload a complete source set totaling up to 25 MB.')
    elif not sample and any(Path(file.name).suffix.lower() not in ALLOWED for file in files):
        st.error('Choose ZIP, CSV, PDF, Excel or JPG files.')
    else:
        month = DEMO_MONTH if sample else close.strftime('%Y-%m')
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
                    LOGGER.error('Reconciliation worker exited with code %s', result.returncode)
                    st.error('The run could not finish. Check the file formats and try again.')
                else:
                    st.session_state.workpaper = (month,(directory/'results'/'Billing Recon.html').read_text(),sample)
        except subprocess.TimeoutExpired:
            st.error('Processing timed out. Try smaller exports or searchable contract PDFs.')

if 'workpaper' in st.session_state:
    month,html,is_demo = st.session_state.workpaper
    st.caption('October sample · Simulated data' if is_demo else f'Reconciliation · {month}')
    with st.container(horizontal=True):
        st.download_button('Download dashboard', html, f'billing-recon-{month}.html',
                           'text/html', on_click='ignore')
        if is_demo:
            st.download_button('Download sample files', DEMO.read_bytes(), DEMO.name,
                               'application/zip', on_click='ignore')
    # The local-app notice only applies when the HTML is opened as a saved file.
    html = html.replace('id="savedRunNote"','id="savedRunNote" style="display:none"')
    st.iframe(html, height=950, alt="Billing reconciliation workpaper")
