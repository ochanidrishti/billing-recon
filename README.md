# Billing Recon

Billing Recon compares expected billing from contract terms and validated product usage against Stripe and NetSuite. Review & Close shows variances, missing evidence, and proposed corrections for reviewer sign-off.

## Use the app

The public app opens on **October results**. Select **Run November sample** to run the supplied Meridian example. Download either sample to inspect the expected export format.

Open a case in **Review & Close** to see the billing difference, its accounting effect, and supporting evidence. Select a source filename to see its evidence. **More** shows calculations and checks. Use **Draft journals** to export proposed entries and **Reconciliation checks** to inspect source and tie-out results.

## Required exports

The local reconciliation engine expects the export layout below. Supply one complete set for the same customers and close. Keep the source IDs as exported.

| Export group | What Billing Recon matches |
| --- | --- |
| Executed contracts and contract register | Document ID and contract ID, with the original document ID for amendments. |
| Salesforce, product mapping and usage | Salesforce account ID → effective product account mapping → product account ID on usage. Daily usage ties to batch ID and service date. |
| Stripe invoices and credits | Salesforce’s Stripe customer ID → invoice ID → invoice lines. Credit note lines link back to the original invoice line ID. |
| NetSuite | Salesforce’s NetSuite customer ID and Stripe transaction IDs on GL **External Source ID**. Include GL detail, previous month-end balances and revenue plan detail. |
| Billing follow-ups | `billing_followups.pdf` provides written approval and exception context. |

Include close-month usage and batch controls, previous month-end opening balances, and any following-month invoices or postings for the selected service month. Stripe export amounts are in cents. The current checks are for USD.

See the [required CSV filenames and columns](input_checks.py) and [contract register columns](recon.py). Upload only files you are authorized to process on a hosted service. The bundled sample contains fictional October reconciliation inputs. The contest instructions and locally saved workpapers are excluded.

## November sample and stress tests

The November sample reuses Meridian’s signed contract and amendment, customer and workspace mapping, November 1 invoices and postings, and October usage accrual evidence. November daily usage and batch controls, October opening-balance rows for the November run, November recognition and usage postings, and December usage billing and release were added for the demo. It represents one customer.

The demo shows a $240 usage underbill and an accrual that already covers it. October flagged a separate $1,000 November recurring platform shortfall ($5,000 signed versus $4,000 billed). The existing November comparison still uses the original platform fee for that check, so its headline excludes that shortfall.

[Download the November stress test ZIP](demo/november-stress-tests.zip), unzip it, and run each inner ZIP separately for November 2026.

| Variation | Verified result |
|---|---|
| Exact duplicate | Source cleanup flags one extra row. Usage is counted once and the $240 headline stays the same. |
| Unmapped workspace | Needs review flags unassigned runs. Customer usage stays unchanged and the daily batch tie fails. |
| Missing batch controls | The input banner names the file and the app withholds totals. |

## Run locally or deploy

Use Python 3.12. Install the packages in `packages.txt` if you need OCR. Excel workbooks are read as data and macros are ignored.

```sh
python -m pip install -r requirements.txt
streamlit run streamlit_app.py
```

For Streamlit Community Cloud, select the repository's `main` branch and `streamlit_app.py` as the entry point. Python and system dependencies are declared in `requirements.txt` and `packages.txt`.
