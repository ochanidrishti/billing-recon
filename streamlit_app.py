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


st.set_page_config(page_title='Billing Recon', layout='wide')
st.title('Billing Recon')
st.markdown('Compare **expected charges from contracts and usage** with **Stripe invoices** and '
            '**NetSuite postings**. Review billing gaps, their accounting impact, and the source evidence.')

november_archive = NOVEMBER.read_bytes()
st.download_button('Download November sample', november_archive, NOVEMBER.name,
                   'application/zip', on_click='ignore')
uploaded = st.file_uploader('Drop the November sample ZIP here to run it', type=['zip'])

month, source, archive = DEMO_MONTH, OCTOBER, OCTOBER.read_bytes()
download_name = 'Titanic.html'
if uploaded is not None:
    if uploaded.size == len(november_archive) and uploaded.getvalue() == november_archive:
        month, source, archive = '2026-11', NOVEMBER, november_archive
        download_name = 'billing-recon-november.html'
    else:
        st.error('Use the November sample ZIP linked above.')

try:
    template_hash = sha256((HERE / 'dashboard.html').read_bytes()).hexdigest()
    html = sample_workpaper(month, source.name, archive, template_hash)
except (RuntimeError, subprocess.TimeoutExpired):
    st.error('The sample could not load. Try again shortly.')
    st.stop()

st.download_button('Download dashboard', html, download_name, 'text/html', on_click='ignore')

# The local-app notice only applies when the HTML is opened as a saved file.
html = html.replace('id="savedRunNote"', 'id="savedRunNote" style="display:none"')
st.iframe(html, height=950, alt='Billing reconciliation workpaper')
