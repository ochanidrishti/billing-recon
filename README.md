# Billing Recon

Billing Recon compares expected billing from contract terms and validated product usage against Stripe and NetSuite. Review & Close shows variances, missing evidence, and proposed corrections for reviewer sign-off.

## Use the app

1. Open the Streamlit app, select any date in the service month, and upload a ZIP or the individual exports.
2. Select **Run reconciliation**. Fix any required-input errors listed in the banner or Controls before using the totals.
3. Open a case in **Review & Close**. Read why it was flagged, the proposed billing fix, the close-month accounting effect, and the next step. **Open** reveals the source proof. **More** shows calculations, checks, journal lines, and messages. Export decisions to keep a reviewer record.

Include executed contracts and amendments, the contract register, Salesforce accounts, product account mapping, usage and daily batch controls, Stripe invoices and credit notes with their line exports, NetSuite GL detail, opening balances and revenue plans, and the billing follow-up PDF. Use the month the customer received the service. For example, select October 2026 for October usage invoiced on November 1. Include the prior month-end balances and following-month invoices or postings that cover the selected service month. The app’s **Required exports and how they link** guide lists filenames, headers, and source IDs. Upload only files you are authorized to process on a hosted service. Contest exports and saved workpapers are excluded from this repository.

## Run locally or deploy

Use Python 3.12. Install the packages in `packages.txt` if you need OCR or legacy XLS support.

```sh
python -m pip install -r requirements.txt
streamlit run streamlit_app.py
```

For Streamlit Community Cloud, select the repository's `main` branch and `streamlit_app.py` as the entry point. Python and system dependencies are declared in `requirements.txt` and `packages.txt`.
