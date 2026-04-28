import re
import io
from datetime import datetime
from pathlib import Path

import pandas as pd
import pdfplumber
import streamlit as st

COLUMNS = [
    "Source file", "Invoice number", "Year", "Month", "BL", "Billing PID", "Project ref", "Project",
    "Language", "Role", "FTE", "Training Hours", "Training Rate $", "Production Hours", "Production Rate $",
    "Completed Case", "Completed Rate $", "Accepted Case", "Accepted Rate $", "Final amount $",
    "Total Amount $", "Parse note"
]

MONTHS = "January February March April May June July August September October November December".split()

LANG_RE = re.compile(r"^(?:[a-z]{2}(?:[-_][A-Z]{2,5})?|[a-z]{2}-[A-Za-z]+|[A-Z]{2}|EN|ID|BR|MX|VN|TH|JP|SA|GB|FR|DE|IT|CA|AU|KR|US|ar-MENA|zh-hans|en-General|es-LATAM)$")
NUM_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})*(?:\.\d+)?$|^-?\d+(?:\.\d+)?$")


def clean_text(text: str) -> str:
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u00a0", " ")
    text = re.sub(r"(?<=\d)\s+\.\s*(?=\d)", ".", text)
    # fix pdf line break inside numbers such as 9,900.0\n0 -> 9,900.00
    text = re.sub(r"(\d+,?\d*\.\d)\s*\n\s*(\d)\b", r"\1\2", text)
    # fix language split such as ja\n-JP -> ja-JP / pt\n-BR -> pt-BR
    text = re.sub(r"\b([a-z]{2})\s*\n\s*-\s*([A-Z]{2})\b", r"\1-\2", text)
    return text


def to_num(x):
    if x is None or x == "":
        return None
    try:
        return float(str(x).replace(",", ""))
    except Exception:
        return None


def money_from_label(text, label):
    m = re.search(label + r"\s+([\d,]+(?:\.\d+)?)", text, re.I)
    return to_num(m.group(1)) if m else None


def extract_text(file_obj) -> str:
    chunks = []
    with pdfplumber.open(file_obj) as pdf:
        for page in pdf.pages:
            chunks.append(page.extract_text(x_tolerance=1, y_tolerance=3) or "")
    return clean_text("\n".join(chunks))


def extract_meta(text):
    meta = {}
    m = re.search(r"Invoice No:\s*([^\n]+)", text, re.I)
    meta["invoice_number"] = m.group(1).strip() if m else ""
    m = re.search(r"Project ref:\s*([^\n]+)", text, re.I)
    meta["project_ref"] = m.group(1).strip() if m else ""
    # Prefer Service Period: Month YYYY inside invoice body. Fall back to date range.
    m = re.search(r"Service\s+Period:\s*(" + "|".join(MONTHS) + r")\s+(\d{4})", text, re.I)
    if m:
        month = m.group(1).capitalize()
        year = int(m.group(2))
    else:
        m2 = re.search(r"Service period:\s*\d{1,2}/(\d{1,2})/(\d{4})\s*-\s*\d{1,2}/(\d{1,2})/(\d{4})", text, re.I)
        if m2 and m2.group(1) == m2.group(3):
            month = MONTHS[int(m2.group(1)) - 1]
            year = int(m2.group(2))
        elif m2:
            month = ""  # multi-month, e.g. Q1
            year = int(m2.group(2))
        else:
            month, year = "", None
    meta["month"] = month
    meta["year"] = year
    meta["grand_total"] = money_from_label(text, r"Grand total") or money_from_label(text, r"Final cost") or money_from_label(text, r"Subtotal")
    return meta


def is_language_token(tok):
    return bool(LANG_RE.match(tok.strip()))


def split_nums(line):
    parts = line.strip().split()
    nums = []
    while parts and NUM_RE.match(parts[-1]):
        nums.insert(0, parts.pop())
    return " ".join(parts), [to_num(n) for n in nums]


def normalize_project(raw, role):
    p = raw.strip()
    p = re.sub(r"^(Agents|QA)\s*[–-]?\s*", "", p, flags=re.I)
    # remove table header words accidentally stuck to project name
    p = re.sub(r"\b(?:FTE|Training|Production|Completed|Accepted|Final|Amount|Rate|Hours|Case)\b", "", p, flags=re.I)
    p = p.replace("$", " ")
    p = re.sub(r"\s+", " ", p).strip(" -–_")
    p = p.replace(" - ", " - ")
    return p or role


def parse_detail_rows(text, meta, source_file):
    rows = []
    current_project = ""
    current_role = ""
    mode = None  # hours / case / fte / simple
    pending_header = ""

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for line in lines:
        if re.search(r"^(Subtotal|Remit payment|Beneficiary Bank|Account Number|BIC/SWIFT|Grand total|GST|Final cost|Bill to:|TikTok Pte|Invoice No:|Invoice date:|Project ref:|Payment terms:|Due date:|Service period:|Invoice #)", line, re.I):
            pending_header = ""
            continue

        # Detect section header. Often broken into 2 lines, so accumulate if line starts role or doesn't look like data.
        if re.match(r"^(Agents|QA)\b", line, re.I):
            pending_header = line
            current_role = "QA" if re.match(r"^QA\b", line, re.I) else "Agents"
            # decide mode from header/table words
            joined = line
            mode = "case" if re.search(r"\bCase\b|Completed", joined, re.I) else "hours"
            # If header already contains table columns, clean immediately
            current_project = normalize_project(joined, current_role)
            continue

        if pending_header and not is_language_token(line.split()[0]) and not NUM_RE.match(line.split()[0]):
            # continuation of project name or column header
            pending_header += " " + line
            if re.search(r"\bCase\b|Completed", pending_header, re.I):
                mode = "case"
            elif re.search(r"\bFTE\b", pending_header, re.I):
                mode = "fte"
            current_project = normalize_project(pending_header, current_role)
            continue

        # Data row starts with language/country token
        first = line.split()[0] if line.split() else ""
        if is_language_token(first):
            pending_header = ""
            lang, nums = split_nums(line)
            # If language got extra spaces, keep first token only and parse trailing numbers
            if " " in lang:
                maybe_lang = lang.split()[0]
                if is_language_token(maybe_lang):
                    lang = maybe_lang
            row = {c: "" for c in COLUMNS}
            row.update({
                "Source file": source_file,
                "Invoice number": meta.get("invoice_number", ""),
                "Year": meta.get("year", ""),
                "Month": meta.get("month", ""),
                "Project ref": meta.get("project_ref", ""),
                "Project": current_project,
                "Language": lang,
                "Role": current_role,
                "Total Amount $": meta.get("grand_total", ""),
            })

            # Interpret columns by count and mode. Last number is always final amount in detailed invoices.
            if nums:
                row["Final amount $"] = nums[-1]
            if mode == "case" or "Data Collection" in current_project:
                if len(nums) == 3:  # Completed Case, Completed Rate, Final
                    row["Completed Case"], row["Completed Rate $"], row["Final amount $"] = nums
                elif len(nums) == 5:  # Training Case/Rate + Completed Case/Rate + Final
                    row["Training Hours"], row["Training Rate $"], row["Completed Case"], row["Completed Rate $"], row["Final amount $"] = nums
                elif len(nums) == 2:  # Case + Final? rare
                    row["Completed Case"], row["Final amount $"] = nums
            elif mode == "fte" or len(nums) == 4 and current_project.startswith("Trending"):
                # FTE, Production Hours, Production Rate, Final
                if len(nums) >= 4:
                    row["FTE"], row["Production Hours"], row["Production Rate $"], row["Final amount $"] = nums[-4:]
            else:
                if len(nums) == 3:  # Production Hours, Production Rate, Final
                    row["Production Hours"], row["Production Rate $"], row["Final amount $"] = nums
                elif len(nums) == 5:  # Training Hours/Rate + Production Hours/Rate + Final
                    row["Training Hours"], row["Training Rate $"], row["Production Hours"], row["Production Rate $"], row["Final amount $"] = nums
                elif len(nums) == 4:  # maybe FTE + prod hours + rate + final
                    row["FTE"], row["Production Hours"], row["Production Rate $"], row["Final amount $"] = nums
            rows.append(row)

    return rows


def parse_summary_invoice(text, meta, source_file):
    m = re.search(r"Service Fee\s+([\d,]+(?:\.\d+)?)", text, re.I)
    if not m:
        return []
    row = {c: "" for c in COLUMNS}
    row.update({
        "Source file": source_file,
        "Invoice number": meta.get("invoice_number", ""),
        "Year": meta.get("year", ""),
        "Month": meta.get("month", ""),
        "Project ref": meta.get("project_ref", ""),
        "Project": "Service Fee",
        "Final amount $": to_num(m.group(1)),
        "Total Amount $": meta.get("grand_total", ""),
        "Parse note": "Summary invoice"
    })
    return [row]


def parse_invoice(file_obj, source_file):
    text = extract_text(file_obj)
    meta = extract_meta(text)
    rows = parse_detail_rows(text, meta, source_file)
    if not rows:
        rows = parse_summary_invoice(text, meta, source_file)
    if not rows:
        row = {c: "" for c in COLUMNS}
        row.update({
            "Source file": source_file,
            "Invoice number": meta.get("invoice_number", ""),
            "Year": meta.get("year", ""),
            "Month": meta.get("month", ""),
            "Project ref": meta.get("project_ref", ""),
            "Total Amount $": meta.get("grand_total", ""),
            "Parse note": "No detail rows detected"
        })
        rows = [row]
    # Add validation note
    total = sum(to_num(r.get("Final amount $")) or 0 for r in rows)
    grand = to_num(meta.get("grand_total"))
    for r in rows:
        if grand is not None and total and abs(total - grand) > 0.05:
            r["Parse note"] = (str(r.get("Parse note", "")) + f"; Check total: rows={total:.2f}, grand={grand:.2f}").strip("; ")
    return rows


def to_excel_bytes(df):
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Sheet1")
        ws = writer.book["Sheet1"]
        for col in ws.columns:
            max_len = max(len(str(cell.value)) if cell.value is not None else 0 for cell in col)
            ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 2, 12), 38)
    return output.getvalue()


st.set_page_config(page_title="Invoice PDF Parser", layout="wide")
st.title("Invoice PDF → Excel Parser")
st.caption("上传 Appen/TikTok invoice PDF，自动解析成 Excel。支持 Hours、Case、FTE、Service Fee 多种格式。")

files = st.file_uploader("Upload PDF invoices", type=["pdf"], accept_multiple_files=True)

if files:
    if st.button("Generate Excel / 生成 Excel", type="primary"):
        all_rows = []
        for f in files:
            try:
                all_rows.extend(parse_invoice(f, f.name))
            except Exception as e:
                row = {c: "" for c in COLUMNS}
                row.update({"Source file": f.name, "Parse note": f"ERROR: {e}"})
                all_rows.append(row)
        df = pd.DataFrame(all_rows, columns=COLUMNS)
        st.success(f"解析完成：{len(df)} rows")
        st.dataframe(df, use_container_width=True)
        excel = to_excel_bytes(df)
        ts = datetime.now().strftime("%Y-%m-%d%H-%M")
        st.download_button("Download Excel / 下载 Excel", data=excel, file_name=f"{ts}_export.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
