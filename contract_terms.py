"""Extract terms from executed RelayCloud contracts."""

import re
from datetime import datetime

HEADERS = (
    "document_id", "contract_id", "document_type", "document_filename",
    "signed_at", "effective_from", "effective_to", "Billing_type",
    "subscription_fee", "platform_fee", "included_runs", "overage_fee_per_run",
    "supersedes_document_id", "customer_name",
)
DATE = r"[A-Z][a-z]+ \d{1,2}, \d{4}"
AMOUNT = r"\$([\d,]+\.\d{2})"


def match(pattern, text):
    result = re.search(pattern, text, re.MULTILINE)
    if result is None:
        raise ValueError(f"Missing expected field matching {pattern!r}")
    return result


def date(value):
    return datetime.strptime(value, "%B %d, %Y").date().isoformat()


def number(value):
    return value.replace(",", "")


def extract(filename, text):
    text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    heading = match(r"EXECUTED (ORDER FORM|AMENDMENT)\s+(\S+)", text)
    contract = match(rf"Contract (\S+) +\| +Executed ({DATE})", text)
    customer = match(r"CUSTOMER / BILL TO +SUPPLIER\n(.+?) {2,}", text)
    row = {
        "document_id": heading[2],
        "contract_id": contract[1],
        "document_type": heading[1].lower().replace(" ", "_"),
        "document_filename": filename,
        "signed_at": date(contract[2]),
        "supersedes_document_id": "",
        "customer_name": customer[1],
    }
    signatures = re.findall(rf"Date signed: ({DATE})", text)
    if len(signatures) != 2 or max(map(date, signatures)) != row["signed_at"]:
        raise ValueError("Execution date could not be reconciled to both signatures")

    if row["document_type"] == "order_form":
        term = match(rf"SERVICE START[^\n]+\n({DATE}) +({DATE}) +(Annual|Monthly) in advance", text)
        platform = re.search(rf"^RelayCloud Platform +{term[3]}, in advance +{AMOUNT}", text, re.MULTILINE)
        subscription = match(rf"^ANNUAL PLATFORM COMMITMENT +{AMOUNT}", text)
        if platform is None:
            raise ValueError("No recognized recurring fee line")
        row.update({
            "effective_from": date(term[1]),
            "effective_to": date(term[2]),
            "Billing_type": "Annually" if term[3] == "Annual" else "Monthly",
            "subscription_fee": number(subscription[1]),
            "platform_fee": number(platform[1]),
            "included_runs": number(match(r"([\d,]+) included runs per calendar month", text)[1]),
            "overage_fee_per_run": number(match(rf"{AMOUNT} / excess run", text)[1]),
        })
    else:
        scope = match(rf"ORIGINAL ORDER[^\n]+\n(\S+) +({DATE}) +({DATE})", text)
        row.update(effective_from=date(scope[2]), effective_to=date(scope[3]),
                   supersedes_document_id=scope[1])
        table = match(r"TERM +PREVIOUS +AMENDED\n([\s\S]+?)^\s*04 +APPLICATION", text)[1]
        patterns = {
            "Included workflow runs": ("included_runs", r"([\d,]+) / calendar month"),
            "Overage rate": ("overage_fee_per_run", AMOUNT + r" / run"),
            "Subscription fee": ("subscription_fee", AMOUNT),
            "Monthly platform invoice": ("platform_fee", AMOUNT),
        }
        annual_platform_rate = ""
        for line in table.splitlines():
            if not line.strip():
                continue
            label, _, amended = re.split(r" {2,}", line.strip(), maxsplit=2)
            if re.fullmatch(r"[A-Za-z]+ upgrade catch-up", label):
                continue
            if label in ("Platform fee", "Annual platform rate"):
                if "(unchanged)" not in amended.lower():
                    annual_platform_rate = number(match(AMOUNT, amended)[1])
                continue
            if label not in patterns:
                raise ValueError(f"Unrecognized amendment term {label!r}")
            field, pattern = patterns[label]
            row[field] = number(match(pattern, amended)[1])
        if annual_platform_rate:
            row["subscription_fee"] = annual_platform_rate
    return row
