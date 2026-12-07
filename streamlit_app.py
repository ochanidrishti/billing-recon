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
DEMO = HERE / 'demo'
MAX_UPLOAD = 25 * 1024 * 1024
DEMO_DATE = date.fromisoformat(DEMO_MONTH + '-01')
SAMPLES = {'October': (DEMO_MONTH, DEMO / 'october-demo.zip'),
           'November': ('2026-11', DEMO / 'november-demo.zip')}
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
def sample_workpaper(month, filename, archive):
    """Cache only the published demo data, using the archive bytes as the version."""
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        source = folder / filename
        source.write_bytes(archive)
        return run_workpaper(source, month, folder / 'results')


st.set_page_config(page_title='Billing Recon', layout='wide')
st.title('Billing Recon')
st.markdown('Compare **expected charges from contracts and usage** with **Stripe invoices** and '
            '**NetSuite postings**. Review billing gaps, their accounting impact, and the source evidence.')

with st.expander('Reconcile your own exports'):
    with st.form('sources', border=False):
        close = st.date_input('Service month', DEMO_DATE,
                              help='Choose the month when the customer received the service.')
        files = st.file_uploader('Drop your exports here', accept_multiple_files=True)
        st.caption('ZIP, CSV, PDF, Excel or JPG · 25 MB total · Use sanitized exports.')
        submitted = st.form_submit_button('Run reconciliation')

if submitted:
    st.session_state.pop('uploaded_workpaper', None)
    if not files or sum(file.size for file in files) > MAX_UPLOAD:
        st.error('Upload a complete source set totaling up to 25 MB.')
    elif any(Path(file.name).suffix.lower() not in ALLOWED for file in files):
        st.error('Choose ZIP, CSV, PDF, Excel or JPG files.')
    else:
        month = close.strftime('%Y-%m')
        try:
            with st.spinner('Checking your exports…'), TemporaryDirectory() as temp:
                directory = Path(temp)
                source = directory / 'uploads.zip'
                with ZipFile(source, 'w', ZIP_STORED) as bundle:
                    for index, file in enumerate(files):
                        name = PurePosixPath(file.name.replace('\\', '/')).name
                        bundle.writestr(f'upload-{index}/{name}', file.getvalue())
                st.session_state.uploaded_workpaper = (month, run_workpaper(source, month, directory / 'results'))
        except subprocess.TimeoutExpired:
            st.error('Processing timed out. Try smaller exports or searchable contract PDFs.')
        except RuntimeError as error:
            st.error(str(error))

if 'uploaded_workpaper' in st.session_state:
    month, html = st.session_state.uploaded_workpaper
    st.caption(f'Reconciliation · {month}')
    if st.button('Back to samples'):
        del st.session_state.uploaded_workpaper
        st.rerun()
    download_name = f'billing-recon-{month}.html'
    archive = None
else:
    period = st.segmented_control('Sample period', SAMPLES.keys(), default='October', selection_mode='single',
                                  required=True)
    month, source = SAMPLES[period]
    archive = source.read_bytes()
    download_name = 'Titanic.html' if period == 'October' else 'billing-recon-november.html'
    if period == 'November':
        st.caption('Meridian sample · Original contract and invoice evidence, with simulated close activity.')
    else:
        st.caption('October close · Original simulated customer data')
    try:
        html = sample_workpaper(month, source.name, archive)
    except (RuntimeError, subprocess.TimeoutExpired):
        st.error('The sample could not load. Try again shortly.')
        st.stop()

with st.container(horizontal=True):
    st.download_button('Download dashboard', html, download_name, 'text/html', on_click='ignore')
    if archive is not None:
        st.download_button('Download sample files', archive, source.name, 'application/zip', on_click='ignore')
        if period == 'November':
            stress = DEMO / 'november-stress-tests.zip'
            st.download_button('Download November stress tests', stress.read_bytes(), stress.name,
                               'application/zip', on_click='ignore')
if archive is not None and period == 'November':
    st.caption('Coverage gap: the current November comparison omits the $1,000 platform increase '
               'flagged in October. The $240 headline is the usage shortfall only.')

# The local-app notice only applies when the HTML is opened as a saved file.
html = html.replace('id="savedRunNote"', 'id="savedRunNote" style="display:none"')
st.iframe(html, height=950, alt='Billing reconciliation workpaper')
