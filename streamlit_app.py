"""Streamlit entry point for Billing Recon."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import logging
import os
import subprocess
import sys

import streamlit as st

from close_period import DEMO_MONTH

HERE = Path(__file__).resolve().parent
DEMO = HERE / 'demo'
OCTOBER = DEMO / 'october-demo.zip'
NOVEMBER = DEMO / 'november-demo.zip'
LOGGER = logging.getLogger(__name__)

PAGE_CSS = """
<style>
.block-container{padding-top:4.25rem;padding-bottom:2rem;max-width:1280px}
#MainMenu,footer,[data-testid="stToolbar"],[data-testid="stAppDeployButton"],
[data-testid="stDecoration"]{display:none!important;visibility:hidden}
h1{font-size:clamp(1.65rem,4vw,2.5rem);line-height:1.2;letter-spacing:-.025em;padding:.25rem 0;white-space:normal;overflow-wrap:anywhere}
.billing-description{max-width:76ch;font-size:1rem;line-height:1.5;margin:0;color:#394f46}
</style>
"""


def run_workpaper(source, month, output):
    result = subprocess.run(
        [sys.executable, '-B', str(HERE / 'run_recon.py'), '--inputs', str(source), '--out', str(output)],
        cwd=HERE, env={**os.environ, 'BILLING_RECON_MONTH': month}, capture_output=True, timeout=120)
    if result.returncode:
        LOGGER.error('Reconciliation worker exited with code %s', result.returncode)
        raise RuntimeError('The run could not finish. Check the file formats and try again.')
    return (output / 'Billing Recon.html').read_text()


@st.cache_data(show_spinner=False)
def sample_workpaper(month, filename, archive, template_hash):
    """Cache only the published demo data, using both the archive and dashboard version."""
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        source = folder / filename
        source.write_bytes(archive)
        return run_workpaper(source, month, folder / 'results')


st.set_page_config(page_title='Billing Reconciliation', layout='wide', initial_sidebar_state='collapsed')
st.html(PAGE_CSS)

st.title('Billing Reconciliation')
st.html('<p class="billing-description">Match Salesforce customer records, contracts, and usage to '
        'Stripe invoices and NetSuite postings to flag billing discrepancies and draft journal entries '
        'backed by source records.</p>')

november_archive = NOVEMBER.read_bytes()
month, source, archive = DEMO_MONTH, OCTOBER, OCTOBER.read_bytes()
download_name = 'Titanic.html'

with st.expander('Try the November sample'):
    st.write('Runs one customer through the same engine. The demo accepts only this sample file.')
    st.download_button('Download November sample', november_archive, NOVEMBER.name,
                       'application/zip', on_click='ignore')
    uploaded = st.file_uploader('Then drop the downloaded ZIP here', type=['zip'])
    if uploaded is not None:
        if uploaded.size == len(november_archive) and uploaded.getvalue() == november_archive:
            month, source, archive = '2026-11', NOVEMBER, november_archive
            download_name = 'billing-recon-november.html'
        else:
            st.warning('The demo accepts only the November sample ZIP above. October results are shown.')

try:
    template_hash = sha256((HERE / 'dashboard.html').read_bytes()).hexdigest()
    html = sample_workpaper(month, source.name, archive, template_hash)
except (RuntimeError, subprocess.TimeoutExpired):
    st.error('The sample could not load. Please refresh the page and try again.')
    st.stop()

# Embedded view: hide the saved-file notice and the repeated brand name.
embedded = (html.replace('id="savedRunNote"', 'id="savedRunNote" style="display:none"')
                .replace('<body>', '<body class="embedded">', 1))
st.iframe(embedded, height=1100, alt='Billing reconciliation workpaper')

st.download_button('Download this dashboard (HTML)', html, download_name, 'text/html', on_click='ignore')
st.caption('Fictional data. Built to show how a reconciliation workflow can keep every number traceable.')
