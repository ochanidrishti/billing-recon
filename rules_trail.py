"""Embed the editable documentation and the Python used by the current build."""
from pathlib import Path

HERE = Path(__file__).resolve().parent
RULES_FILE = 'Billing Recon Rules.txt'
SCRIPT_MAP = {
    'Expected Billing': ['recon.py', 'contract_terms.py', 'master_usage.py', 'october.py', 'review_context.py'],
    'Actual Billing': ['invoice.py', 'posted_billing.py'],
    'Reconciliation summary': ['actual.py'],
    'Close Actions and Controls': ['close_actions.py', 'close_report.py'],
    'Review Queue': ['review_context.py', 'close_actions.py'],
    'Pipeline': ['run_recon.py', 'server.py', 'recon.py', 'source_set.py', 'close_period.py', 'input_checks.py', 'rules_trail.py'],
}


def rules_trail():
    scripts = dict.fromkeys(script for names in SCRIPT_MAP.values() for script in names)
    return {
        'text': (HERE / RULES_FILE).read_text(encoding='utf-8'),
        'tabs': SCRIPT_MAP,
        'scripts': {name: (HERE / name).read_text(encoding='utf-8') for name in scripts},
    }
