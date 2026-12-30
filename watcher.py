import csv
import io
import json
import logging
import os
import re
import time
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from itertools import groupby
from pathlib import Path
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import gzip
from email import encoders
from email.mime.base import MIMEBase

import pypdf
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()],
)
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────

CHECK_INTERVAL_HOURS = int(os.environ.get("CHECK_INTERVAL_HOURS", "8"))
RUN_ONCE = os.environ.get("RUN_ONCE", "false").lower() in ("1", "true", "yes")
CURRENT_YEAR = datetime.now().year

# Safety / throughput limits for tracking ALL House filers
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "7"))  # initial window on cold start
MAX_FILINGS_PER_RUN = int(os.environ.get("MAX_FILINGS_PER_RUN", "50"))
PDF_REQUEST_DELAY_SEC = float(os.environ.get("PDF_REQUEST_DELAY_SEC", "0.35"))
MAX_ROWS_PER_FILING_EMAIL = int(os.environ.get("MAX_ROWS_PER_FILING_EMAIL", "20"))
MAX_TOTAL_ROWS_EMAIL = int(os.environ.get("MAX_TOTAL_ROWS_EMAIL", "150"))

# Persistent local state & CSV output
STATE_FILE = Path(os.environ.get("STATE_FILE", "seen_filings.json"))
CSV_FILE = Path(os.environ.get("CSV_FILE", "US_House_Financial_Disclosures.csv"))
CSV_HEADERS = [
    "Filing Date / Disclosure Date",
    "Transaction Date",
    "Representative Name",
    "Asset / Stock Name",
    "Ticker",
    "Transaction Type",
    "Amount Range",
    "Filing / PDF URL",
]

# Email credentials (Resend API)
EMAIL_RECIPIENT = os.environ.get("EMAIL_RECIPIENT", "")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
EMAIL_FROM = os.environ.get("EMAIL_FROM", "Congress Watcher <onboarding@resend.dev>")
EMAIL_SENDER = os.environ.get("EMAIL_SENDER", "")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))

# Optional Supabase credentials (enables cross-run DB persistence & cluster alerts)
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
supabase = None
if SUPABASE_URL and SUPABASE_KEY:
    try:
        from supabase import create_client

        supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
        log.info("Supabase enabled for persistence and cluster alerts.")
    except Exception as e:
        log.warning(f"Failed to initialize Supabase client; falling back to local JSON/CSV state: {e}")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}

TRANSACTION_TYPES = {
    "S": "Sale",
    "P": "Purchase",
    "S (partial)": "Sale (partial)",
    "P (partial)": "Purchase (partial)",
    "S (exchange)": "Exchange",
    "P (exchange)": "Exchange",
    "E": "Exchange",
    "W": "Exercise of Option",
}

TYPE_COLORS = {
    "Sale": ("#fff0f0", "#c0392b"),
    "Sale (partial)": ("#fff0f0", "#c0392b"),
    "Purchase": ("#f0fff4", "#1a7a3c"),
    "Purchase (partial)": ("#f0fff4", "#1a7a3c"),
    "Exchange": ("#f0f4ff", "#2c5aa0"),
    "Exercise of Option": ("#f5f0ff", "#6b3fa0"),
}

OWNER_RE = re.compile(r"^(SP|DC|JT|OT|H)\s+")
TICKER_RE = re.compile(r"\(([A-Z][A-Z0-9.]{0,5})\)")
AMT_RE = re.compile(r"\$[\d,]+(?:\.\d{2})?\s*-\s*\$[\d,]+(?:\.\d{2})?|\$[\d,]+\.\d{2}")
AMT_CUT = re.compile(r"(\$[\d,]+(?:\.\d{2})?)\s*-\s*$")
TAG_TX = re.compile(
    r"\[[A-Z]{2,3}\]\s*"
    r"(S \(partial\)|P \(partial\)|S \(exchange\)|P \(exchange\)|E|W|[SP])\s+"
    r"(\d{1,2}/\d{1,2}/\d{4})\s+(\d{1,2}/\d{1,2}/\d{4})(.*)"
)
SKIP = re.compile(
    r"^(F\s*S:|S\s*O:|L\s*:|D\s*:|Filing Status|Subholding|Location|Description"
    r"|I CERTIFY|Digitally|Filing ID|\* For|\bYes\b.*\bNo\b|^\s*Yes$|^\s*No$"
    r"|Name:|Status:|State/District:|Clerk of|my knowledge"
    r"|ID\s*Owner\s*Asset|TypeDate|DateAmount|Gains\s*>|\$200\?"
    r"|Equitable Advisors"
    r"|^I\s+V\s+D$|^I\s+P\s+O$|^C\s+S$|^[A-Z]\s+[A-Z]\s+[A-Z]$"
    r"|Marjorie\s+(IRA|401K|Trust)|^\w+\s+(IRA|401K|Trust)$"
    r"|^\s*\d{1,2}/\d{1,2}\s*/\d{2,4}\.?$"
    r"|^(were |as a result|at a strike|with a strike|and an expir|\d+ shares))",
    re.I,
)
BAD_TICKERS = {
    "SP", "DC", "JT", "OT", "H", "ST", "OP", "CS", "DO", "RE", "CO",
    "ETF", "LP", "LLC", "INC", "LTD", "USA", "US", "DR", "MR", "MS", "IRA",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def parse_date_obj(raw: str) -> datetime | None:
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%b %d, %Y"):
        try:
            return datetime.strptime(raw.strip(), fmt)
        except ValueError:
            continue
    return None


def fmt_iso_date(raw: str) -> str:
    dt = parse_date_obj(raw)
    return dt.strftime("%Y-%m-%d") if dt else raw.strip()


def clean_rep_name(prefix: str, first: str, last: str, suffix: str, state_dst: str) -> str:
    parts = [p.strip() for p in (prefix, first, last, suffix) if p and p.strip()]
    name = " ".join(parts)
    if state_dst and state_dst.strip():
        return f"{name} ({state_dst.strip()})"
    return name


def get_ticker(asset_raw: str) -> str:
    m = TICKER_RE.search(asset_raw)
    if m:
        return m.group(1)
    for word in asset_raw.split():
        if re.match(r"^[A-Z]{2,5}$", word) and word not in BAD_TICKERS:
            return word
    return ""


def clean_asset(raw: str) -> str:
    s = re.sub(r"\[.*?\].*", "", raw)
    s = TICKER_RE.sub("", s)
    s = OWNER_RE.sub("", s)
    s = re.sub(r"^\$[\d,]+\S*\s*", "", s)
    s = re.sub(r"^\d{1,2}/\d{1,2}[\s/]*\d{2,4}\.?\s*", "", s)
    s = re.sub(r"^(were |as a result|at a strike|and an expir).*", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def get_amount(rest: str, next_line: str) -> str:
    m = AMT_RE.search(rest)
    if m:
        return m.group(0)
    pm = AMT_CUT.search(rest)
    if pm and next_line:
        m2 = AMT_RE.search(pm.group(1) + " - " + next_line.strip())
        if m2:
            return m2.group(0)
    return ""


def load_seen_state() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return set(str(x) for x in data)
        if isinstance(data, dict) and "seen_doc_ids" in data:
            return set(str(x) for x in data["seen_doc_ids"])
    except Exception as e:
        log.warning(f"Could not read {STATE_FILE}: {e}")
    return set()


def save_seen_state(seen_doc_ids: set[str]) -> None:
    try:
        payload = {
            "updated_at": datetime.utcnow().isoformat() + "Z",
            "seen_doc_ids": sorted(seen_doc_ids),
        }
        STATE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception as e:
        log.error(f"Could not save {STATE_FILE}: {e}")


def load_existing_csv_keys() -> set[tuple[str, ...]]:
    if not CSV_FILE.exists():
        return set()
    keys: set[tuple[str, ...]] = set()
    try:
        with CSV_FILE.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                keys.add(
                    (
                        row.get("Filing / PDF URL", "").strip(),
                        row.get("Transaction Date", "").strip(),
                        row.get("Asset / Stock Name", "").strip(),
                        row.get("Ticker", "").strip(),
                        row.get("Transaction Type", "").strip(),
                        row.get("Amount Range", "").strip(),
                    )
                )
    except Exception as e:
        log.error(f"Failed reading existing CSV {CSV_FILE}: {e}")
    return keys


def append_rows_to_csv(items: list[dict]) -> int:
    file_exists = CSV_FILE.exists() and CSV_FILE.stat().st_size > 0
    existing_keys = load_existing_csv_keys()
    added = 0

    with CSV_FILE.open("a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        if not file_exists:
            writer.writeheader()

        for tx in items:
            row = {
                "Filing Date / Disclosure Date": tx.get("filing_date", ""),
                "Transaction Date": tx.get("transaction_date", ""),
                "Representative Name": tx.get("name", ""),
                "Asset / Stock Name": tx.get("asset", ""),
                "Ticker": tx.get("ticker", ""),
                "Transaction Type": tx.get("transaction_type", ""),
                "Amount Range": tx.get("amount", ""),
                "Filing / PDF URL": tx.get("doc_url", ""),
            }
            dedup_key = (
                row["Filing / PDF URL"],
                row["Transaction Date"],
                row["Asset / Stock Name"],
                row["Ticker"],
                row["Transaction Type"],
                row["Amount Range"],
            )
            if dedup_key in existing_keys:
                continue
            writer.writerow(row)
            existing_keys.add(dedup_key)
            added += 1

    log.info(f"CSV updated ({CSV_FILE}): appended {added} new row(s).")
    return added


def is_filing_seen_supabase(doc_id: str, doc_url: str) -> bool:
    if not supabase:
        return False
    uid = f"filing_{doc_url}"
    try:
        result = (
            supabase.table("seen_filings")
            .select("filing_id")
            .in_("filing_id", [uid, doc_id])
            .execute()
        )
        return len(result.data) > 0
    except Exception as e:
        log.error(f"Error checking Supabase for filing {doc_id}: {e}")
        return False


def mark_filing_seen_supabase(doc_url: str) -> None:
    if not supabase:
        return
    uid = f"filing_{doc_url}"
    try:
        supabase.table("seen_filings").insert({"filing_id": uid}).execute()
    except Exception as e:
        log.error(f"Error saving filing to Supabase {uid}: {e}")


def check_for_clusters(new_trade: dict) -> list[dict]:
    if not supabase:
        return []
    ticker = new_trade.get("ticker", "")
    if not ticker or ticker in ("N/A", "—"):
        return []
    trade_dt = parse_date_obj(new_trade.get("transaction_date", ""))
    if not trade_dt:
        return []
    thirty_days_ago = (trade_dt - timedelta(days=30)).strftime("%Y-%m-%d")
    trade_date_str = trade_dt.strftime("%Y-%m-%d")
    try:
        response = (
            supabase.table("parsed_trades")
            .select("*")
            .eq("ticker", ticker)
            .eq("transaction_type", new_trade["transaction_type"])
            .neq("representative_name", new_trade["name"])
            .gte("transaction_date", thirty_days_ago)
            .lte("transaction_date", trade_date_str)
            .execute()
        )
        return response.data
    except Exception as e:
        log.error(f"Error checking clusters in Supabase: {e}")
        return []


def log_trade_supabase(new_trade: dict) -> None:
    if not supabase:
        return
    ticker = new_trade.get("ticker", "")
    if not ticker or ticker in ("N/A", "—"):
        return
    trade_date_str = fmt_iso_date(new_trade.get("transaction_date", ""))
    if not parse_date_obj(trade_date_str):
        trade_date_str = datetime.now().strftime("%Y-%m-%d")
    try:
        supabase.table("parsed_trades").insert(
            {
                "filing_url": new_trade["doc_url"],
                "representative_name": new_trade["name"],
                "ticker": ticker,
                "transaction_type": new_trade["transaction_type"],
                "amount_range": new_trade["amount"],
                "transaction_date": trade_date_str,
            }
        ).execute()
    except Exception as e:
        log.error(f"Error logging trade to Supabase: {e}")


def fetch_all_house_ptr_filings(years: list[int]) -> list[dict]:
    all_filings: list[dict] = []
    for year in years:
        zip_url = f"https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
        try:
            log.info(f"Downloading House Clerk annual index: {zip_url}")
            resp = SESSION.get(zip_url, timeout=45)
            resp.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                txt_name = next((n for n in zf.namelist() if n.upper().endswith("FD.TXT")), None)
                if not txt_name:
                    log.error(f"No FD.txt found inside {zip_url} (contents: {zf.namelist()})")
                    continue
                raw_text = zf.read(txt_name).decode("utf-8", errors="replace")
                reader = csv.DictReader(io.StringIO(raw_text), delimiter="\t")
                year_count = 0
                for row in reader:
                    filing_type = (row.get("FilingType") or "").strip().upper()
                    if filing_type != "P":
                        continue
                    doc_id = (row.get("DocID") or "").strip()
                    if not doc_id:
                        continue
                    filing_date_iso = fmt_iso_date((row.get("FilingDate") or "").strip())
                    name = clean_rep_name(
                        row.get("Prefix", ""),
                        row.get("First", ""),
                        row.get("Last", ""),
                        row.get("Suffix", ""),
                        row.get("StateDst", ""),
                    )
                    doc_url = f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc_id}.pdf"
                    all_filings.append(
                        {
                            "doc_id": doc_id,
                            "name": name,
                            "state_dst": (row.get("StateDst") or "").strip(),
                            "filing_type": "P",
                            "filing_date": filing_date_iso,
                            "year": str(year),
                            "doc_url": doc_url,
                        }
                    )
                    year_count += 1
                log.info(f"Found {year_count} total PTR filings in {year}FD.zip")
        except Exception as e:
            log.error(f"Failed fetching House Clerk index for {year}: {e}")
    all_filings.sort(key=lambda x: (x["filing_date"], x["doc_id"]), reverse=True)
    return all_filings


def parse_ptr_pdf(pdf_url: str) -> tuple[list[dict], str]:
    transactions: list[dict] = []
    try:
        resp = SESSION.get(pdf_url, timeout=30)
        resp.raise_for_status()
        pdf = pypdf.PdfReader(io.BytesIO(resp.content))
        text = "\n".join(page.extract_text() or "" for page in pdf.pages).replace("\x00", "")
        if len(text.strip()) < 80:
            log.warning(f"Scanned or image-only PDF detected (no text layer): {pdf_url}")
            return [], "scanned"
        sm = re.search(r"Digitally Signed[\s:].+?(\d{1,2}/\d{1,2}/\d{4})", text)
        signed_date = fmt_iso_date(sm.group(1)) if sm else ""
        text = re.sub(r"Filing ID #\d+", "", text)
        lines = [l.strip() for l in text.split("\n")]
        asset_lines: list[str] = []
        orphan_asset = ""
        in_tx = False
        NO_TAG_TX = re.compile(
            r"^(.+?)\s+(S \(partial\)|P \(partial\)|[SP])\s+"
            r"(\d{1,2}/\d{1,2}/\d{4})\s+(\d{1,2}/\d{1,2}/\d{4})\s+"
            r"(\$[\d,]+(?:\.\d{2})?(?:\s*-\s*\$[\d,]+(?:\.\d{2})?)?)"
        )
        ORPHAN_TAG = re.compile(r"^(.*?)\[[A-Z]{2,3}\]\s*$")
        for i, line in enumerate(lines):
            if not line:
                continue
            if "$200?" in line or "ID OwnerAsset" in line:
                in_tx = True
                asset_lines = []
                orphan_asset = ""
                continue
            if SKIP.match(line):
                continue
            if re.match(r"^\$[\d,]+(?:\.\d{2})?$", line):
                continue
            next_line = lines[i + 1] if i + 1 < len(lines) else ""
            tag_m = TAG_TX.search(line)
            if tag_m and in_tx:
                before_tag = OWNER_RE.sub("", line[: tag_m.start()]).strip()
                parts = []
                if orphan_asset:
                    parts.append(orphan_asset)
                    orphan_asset = ""
                parts.extend(asset_lines)
                if before_tag:
                    parts.append(before_tag)
                full_asset = " ".join(parts)
                asset_lines = []
                tx_raw = tag_m.group(1)
                transactions.append(
                    {
                        "ticker": get_ticker(full_asset),
                        "asset": clean_asset(full_asset)[:80],
                        "transaction_type": TRANSACTION_TYPES.get(tx_raw, tx_raw),
                        "transaction_date": fmt_iso_date(tag_m.group(2)),
                        "notification_date": fmt_iso_date(tag_m.group(3)),
                        "amount": get_amount(tag_m.group(4), next_line),
                        "signed_date": signed_date,
                    }
                )
                continue
            if not in_tx:
                continue
            orp_m = ORPHAN_TAG.match(line)
            if orp_m:
                fragment = OWNER_RE.sub("", orp_m.group(1)).strip()
                if transactions and fragment:
                    ticker_m = TICKER_RE.search(fragment)
                    if ticker_m and not transactions[-1].get("ticker"):
                        transactions[-1]["ticker"] = ticker_m.group(1)
                        existing = transactions[-1].get("asset", "")
                        extra = re.sub(r"\[.*?\]", "", fragment)
                        extra = TICKER_RE.sub("", extra).strip()
                        if extra and extra not in existing:
                            transactions[-1]["asset"] = (existing + " " + extra).strip()[:80]
                        asset_lines = []
                        continue
                orphan_asset = " ".join(asset_lines + ([fragment] if fragment else []))
                asset_lines = []
                continue
            no_tag_m = NO_TAG_TX.match(line)
            if no_tag_m and in_tx:
                asset_fragment = OWNER_RE.sub("", no_tag_m.group(1)).strip()
                full_asset = " ".join(asset_lines + ([asset_fragment] if asset_fragment else []))
                asset_lines = []
                tx_raw = no_tag_m.group(2)
                transactions.append(
                    {
                        "ticker": get_ticker(full_asset),
                        "asset": clean_asset(full_asset)[:80],
                        "transaction_type": TRANSACTION_TYPES.get(tx_raw, tx_raw),
                        "transaction_date": fmt_iso_date(no_tag_m.group(3)),
                        "notification_date": fmt_iso_date(no_tag_m.group(4)),
                        "amount": no_tag_m.group(5),
                        "signed_date": signed_date,
                    }
                )
                continue
            if re.match(r"^[A-Z]\s{1,3}[A-Z](\s{1,3}[A-Z])?$", line):
                continue
            if OWNER_RE.match(line) and asset_lines:
                asset_lines = []
            clean = OWNER_RE.sub("", line).strip()
            if clean:
                asset_lines.append(clean)
    except Exception as e:
        log.error(f"PDF parse error for {pdf_url}: {e}")
        return [], "error"
    key_counts: Counter = Counter()
    unique: list[dict] = []
    for t in transactions:
        base_key = (t["ticker"], t["transaction_date"], t["transaction_type"], t["amount"])
        key_counts[base_key] += 1
        if key_counts[base_key] == 1:
            unique.append(t)
        elif t["asset"] and unique and t["asset"] != unique[-1].get("asset", ""):
            unique.append(t)
    if not unique:
        return [], "no_tx_matched"
    return unique, "ok"


def check_all() -> tuple[list[dict], dict]:
    seen_doc_ids = load_seen_state()
    cold_start = len(seen_doc_ids) == 0
    years = [CURRENT_YEAR, CURRENT_YEAR - 1] if datetime.now().month == 1 else [CURRENT_YEAR]
    all_filings = fetch_all_house_ptr_filings(years)
    cutoff_date = (datetime.now() - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    pending = []
    for f in all_filings:
        doc_id = f["doc_id"]
        doc_url = f["doc_url"]
        if f["filing_date"] < cutoff_date:
            continue
        if doc_id in seen_doc_ids or is_filing_seen_supabase(doc_id, doc_url):
            continue
        pending.append(f)
    total_pending = len(pending)
    if total_pending > MAX_FILINGS_PER_RUN:
        log.warning(
            f"Found {total_pending} unseen filings; capping this run to {MAX_FILINGS_PER_RUN} "
            "to respect rate limits and CI timeouts. Remaining filings will run next cycle."
        )
        pending = pending[:MAX_FILINGS_PER_RUN]
    new_items: list[dict] = []
    stats = {
        "filings_checked": len(pending),
        "filings_remaining": max(0, total_pending - len(pending)),
        "scanned_pdfs": 0,
        "parse_errors": 0,
        "no_tx_matched": 0,
    }
    for idx, f in enumerate(pending, start=1):
        doc_id = f["doc_id"]
        doc_url = f["doc_url"]
        log.info(f"[{idx}/{len(pending)}] New PTR {doc_id} ({f['filing_date']}): {f['name']}")
        transactions, status = parse_ptr_pdf(doc_url)
        if status == "ok" and transactions:
            for tx in transactions:
                new_trade = {
                    "doc_id": doc_id,
                    "name": f["name"],
                    "filing_type": f["filing_type"],
                    "filing_date": f["filing_date"],
                    "doc_url": doc_url,
                    **tx,
                }
                cluster_matches = check_for_clusters(new_trade)
                if cluster_matches:
                    new_trade["cluster_alert"] = cluster_matches
                new_items.append(new_trade)
                log_trade_supabase(new_trade)
        else:
            if status == "scanned":
                stats["scanned_pdfs"] += 1
                note = "Scanned/image-only PDF — open link to view"
            elif status == "error":
                stats["parse_errors"] += 1
                note = "PDF download/parse error — retry or open link"
            else:
                stats["no_tx_matched"] += 1
                note = "No structured rows matched — open link to verify"
            new_items.append(
                {
                    "doc_id": doc_id,
                    "name": f["name"],
                    "filing_type": f["filing_type"],
                    "filing_date": f["filing_date"],
                    "doc_url": doc_url,
                    "ticker": "",
                    "asset": note,
                    "transaction_type": "",
                    "transaction_date": "",
                    "notification_date": "",
                    "amount": "",
                    "signed_date": "",
                }
            )
        if status != "error":
            seen_doc_ids.add(doc_id)
            mark_filing_seen_supabase(doc_url)
        if idx < len(pending) and PDF_REQUEST_DELAY_SEC > 0:
            time.sleep(PDF_REQUEST_DELAY_SEC)
    save_seen_state(seen_doc_ids)
    return new_items, stats


def build_email_html(items: list[dict], stats: dict, csv_added: int) -> str:
    if not items:
        return f"""<html><body style="font-family:sans-serif;color:#222;max-width:960px;margin:auto;padding:24px;">
  <h2 style="color:#1a1a2e;margin-bottom:4px;">US House PTR Daily Digest</h2>
  <p style="color:#555;margin-top:0;">No new Periodic Transaction Reports found during this check.</p>
  <p style="color:#aaa;font-size:11px;margin-top:24px;">Source: disclosures-clerk.house.gov (all House filers)</p>
</body></html>"""
    rows_html = ""
    total_rows = len(items)
    unique_filings = len({t["doc_url"] for t in items})
    unique_reps = len({t["name"] for t in items})
    rendered_total = 0
    truncated_total = 0
    for doc_url, group in groupby(items, key=lambda x: x.get("doc_url", "")):
        group_list = list(group)
        is_first_row = True
        shown_in_filing = 0
        hidden_in_filing = 0
        for tx in group_list:
            if rendered_total >= MAX_TOTAL_ROWS_EMAIL:
                truncated_total += 1
                continue
            if shown_in_filing >= MAX_ROWS_PER_FILING_EMAIL:
                hidden_in_filing += 1
                continue
            tx_type = tx.get("transaction_type") or "—"
            bg, fg = TYPE_COLORS.get(tx_type, ("#fff", "#222"))
            name_cell = f"<b>{tx['name']}</b>" if is_first_row else ""
            filing_cell = tx.get("filing_date", "—") if is_first_row else ""
            link = (
                f'<a href="{doc_url}" style="color:#3b6fd4;text-decoration:underline;">PDF ↗</a>'
                if is_first_row and doc_url
                else ""
            )
            row_border = "border-top:2px solid #ccc;" if is_first_row else "border-top:1px solid #f0f0f0;"
            is_first_row = False
            shown_in_filing += 1
            rendered_total += 1
            cluster_html = ""
            if tx.get("cluster_alert"):
                matches = tx["cluster_alert"]
                cluster_text = "<br>".join(
                    f"<b>{m['representative_name']}</b> also executed a <b>{m['transaction_type']}</b> "
                    f"on {m['transaction_date']} ({m.get('amount_range', '—')})"
                    for m in matches
                )
                cluster_html = (
                    '<div style="margin-top:6px;padding:6px;background:#fff3cd;color:#856404;'
                    'border-radius:4px;font-size:11px;border:1px solid #ffeeba;">'
                    f"<b>CLUSTER ALERT:</b><br>{cluster_text}</div>"
                )
            rows_html += f"""
        <tr style="{row_border}">
          <td style="padding:8px;">{name_cell}</td>
          <td style="padding:8px;white-space:nowrap;">{filing_cell}</td>
          <td style="padding:8px;font-weight:600;color:{fg};background:{bg};text-align:center;">{tx_type}</td>
          <td style="padding:8px;font-weight:600;">{tx.get('ticker') or '—'}</td>
          <td style="padding:8px;font-size:12px;">{tx.get('asset') or '—'}{cluster_html}</td>
          <td style="padding:8px;white-space:nowrap;">{tx.get('transaction_date') or '—'}</td>
          <td style="padding:8px;white-space:nowrap;">{tx.get('amount') or '—'}</td>
          <td style="padding:8px;">{link}</td>
        </tr>"""
        if hidden_in_filing > 0:
            rows_html += f"""
        <tr style="border-top:1px solid #f0f0f0;background:#fffbe6;">
          <td colspan="8" style="padding:8px;font-size:12px;color:#666;">
            + {hidden_in_filing} more row(s) in this filing (logged to CSV) &mdash;
            <a href="{doc_url}" style="color:#3b6fd4;">view full PDF ↗</a>
          </td>
        </tr>"""
    notes = []
    if stats.get("scanned_pdfs"):
        notes.append(f"{stats['scanned_pdfs']} scanned/image-only PDF(s) flagged")
    if stats.get("parse_errors"):
        notes.append(f"{stats['parse_errors']} download/parse error(s) (will retry next run)")
    if stats.get("filings_remaining"):
        notes.append(f"{stats['filings_remaining']} older unseen filing(s) queued for next run")
    if truncated_total > 0:
        notes.append(f"{truncated_total} additional row(s) omitted from email to stay within size limits (all saved to CSV)")
    notes_html = f'<p style="color:#856404;font-size:12px;"><b>Notes:</b> {" · ".join(notes)}</p>' if notes else ""
    return f"""<html><body style="font-family:sans-serif;color:#222;max-width:1100px;margin:auto;padding:24px;">
  <h2 style="color:#1a1a2e;margin-bottom:4px;">US House PTR Daily Digest</h2>
  <p style="color:#555;margin-top:0;">
    <b>{total_rows}</b> row(s) across <b>{unique_filings}</b> filing(s) from <b>{unique_reps}</b> representative(s)
    &middot; <b>{csv_added}</b> new row(s) appended to <code>{CSV_FILE.name}</code><br>
    <span style="font-size:12px;color:#999;">Generated {datetime.utcnow().strftime('%B %d, %Y at %H:%M UTC')}</span>
  </p>
  {notes_html}
  <table style="width:100%;border-collapse:collapse;font-size:13px;margin-top:14px;">
    <thead>
      <tr style="background:#1a1a2e;color:#fff;text-align:left;">
        <th style="padding:10px 8px;">Representative</th>
        <th style="padding:10px 8px;">Filed</th>
        <th style="padding:10px 8px;">Type</th>
        <th style="padding:10px 8px;">Ticker</th>
        <th style="padding:10px 8px;">Asset</th>
        <th style="padding:10px 8px;">Trade Date</th>
        <th style="padding:10px 8px;">Amount</th>
        <th style="padding:10px 8px;">PDF</th>
      </tr>
    </thead>
    <tbody>{rows_html}</tbody>
  </table>
  <p style="color:#aaa;font-size:11px;margin-top:24px;">Source: disclosures-clerk.house.gov (annual index, all House PTR filers)</p>
</body></html>"""


def send_email_smtp(subject: str, plain: str, html_body: str) -> None:
    sender = EMAIL_SENDER.strip()
    recipient = EMAIL_RECIPIENT.strip()
    password = re.sub(r"\s+", "", EMAIL_PASSWORD)
    log.info(
        f"SMTP config: host={SMTP_HOST}, sender={sender!r}, recipient={recipient!r}, "
        f"password_len={len(password)}"
    )

    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = f"Congress Watcher <{sender}>"
    msg["To"] = recipient
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    if CSV_FILE.exists() and CSV_FILE.stat().st_size > 0:
        raw_bytes = CSV_FILE.read_bytes()
        if len(raw_bytes) > 20 * 1024 * 1024:
            payload = gzip.compress(raw_bytes)
            attach_name = f"{CSV_FILE.name}.gz"
            maintype, subtype = "application", "gzip"
        else:
            payload = raw_bytes
            attach_name = CSV_FILE.name
            maintype, subtype = "text", "csv"
        part = MIMEBase(maintype, subtype)
        part.set_payload(payload)
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment", filename=attach_name)
        msg.attach(part)
        log.info(f"Attached CSV file {attach_name} ({len(payload)} bytes)")

    # Try implicit SSL (465) first, then fall back to STARTTLS (587)
    try:
        log.info(f"Trying SMTP_SSL {SMTP_HOST}:465...")
        with smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=30) as server:
            server.ehlo()
            server.login(sender, password)
            server.sendmail(sender, [recipient], msg.as_string())
        log.info(f"Digest email sent via SMTP_SSL ({SMTP_HOST}:465): {subject}")
        return
    except Exception as e:
        log.warning(f"SMTP_SSL {SMTP_HOST}:465 failed: {type(e).__name__}: {e}")

    log.info(f"Falling back to SMTP STARTTLS {SMTP_HOST}:587...")
    with smtplib.SMTP(SMTP_HOST, 587, timeout=30) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(sender, password)
        server.sendmail(sender, [recipient], msg.as_string())
    log.info(f"Digest email sent via SMTP STARTTLS ({SMTP_HOST}:587): {subject}")


def send_email(items: list[dict], stats: dict, csv_added: int) -> None:
    if not EMAIL_RECIPIENT:
        log.warning("EMAIL_RECIPIENT not set — skipping email send.")
        return
    today_str = datetime.utcnow().strftime("%Y-%m-%d")
    if items:
        unique_filings = len({t["doc_url"] for t in items})
        subject = f"House PTR Digest ({today_str}) — {unique_filings} filing(s), {len(items)} row(s)"
        plain_lines = [
            f"{t['filing_date']} | {t['name']} | {t['transaction_type'] or 'FLAG'} "
            f"{t['ticker']} | {t['transaction_date']} | {t['amount']} | {t['doc_url']}"
            for t in items[:MAX_TOTAL_ROWS_EMAIL]
        ]
        if len(items) > MAX_TOTAL_ROWS_EMAIL:
            plain_lines.append(f"... plus {len(items) - MAX_TOTAL_ROWS_EMAIL} more row(s) saved in {CSV_FILE.name}.")
        plain = "\n".join(plain_lines)
    else:
        subject = f"House PTR Digest ({today_str}) — No New Filings"
        plain = "No new Periodic Transaction Reports found during this check."

    html_body = build_email_html(items, stats, csv_added)

    if RESEND_API_KEY:
        payload = {
            "from": EMAIL_FROM,
            "to": EMAIL_RECIPIENT,
            "subject": subject,
            "html": html_body,
            "text": plain,
        }
        resp = requests.post(
            "https://api.resend.com/emails",
            json=payload,
            headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
            timeout=30,
        )
        if resp.status_code in (200, 201):
            log.info(f"Digest email sent via Resend: {subject}")
            return
        log.error(f"Failed to send email via Resend ({resp.status_code}): {resp.text}")
        if not (EMAIL_SENDER and EMAIL_PASSWORD):
            resp.raise_for_status()
            return
        log.warning("Falling back to SMTP...")

    if EMAIL_SENDER and EMAIL_PASSWORD:
        send_email_smtp(subject, plain, html_body)
    else:
        log.warning("Neither RESEND_API_KEY nor EMAIL_SENDER/EMAIL_PASSWORD set — skipping email send.")


def run() -> None:
    log.info("Congress Watcher (ALL House PTR filers) started.")
    new_items, stats = check_all()
    csv_added = 0
    if new_items:
        csv_added = append_rows_to_csv(new_items)
        log.info(
            f"Processed {stats['filings_checked']} filing(s) → "
            f"{len(new_items)} row(s) ({csv_added} newly appended to CSV)."
        )
    else:
        log.info("No new filings found.")
    send_email(new_items, stats, csv_added)
    log.info("Done.")


if __name__ == "__main__":
    if RUN_ONCE:
        run()
    else:
        while True:
            try:
                run()
            except Exception as e:
                log.error(f"An error occurred during the run: {e}")
            log.info(f"Sleeping for {CHECK_INTERVAL_HOURS} hours before the next check...")
            time.sleep(CHECK_INTERVAL_HOURS * 3600)
