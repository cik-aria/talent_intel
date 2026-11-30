"""
export_validation.py
Export talent pipeline data to Excel for manual validation in a spreadsheet.

Output: output/validation_export.xlsx

Colour coding
  Dark blue header row
  White      = editable field
  Light grey = read-only / info-only
  Yellow     = data_quality == 'low'
  Green      = already marked VALIDATED = Y

Dropdowns are applied on VALIDATED, data_quality, and all flag (Y/N) columns.
"""

import json
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import PatternFill, Font, Alignment
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

ROOT      = Path(__file__).resolve().parent.parent
DATA_JSON = ROOT / "public" / "data.json"
OUT_XLSX  = ROOT / "output" / "validation_export.xlsx"

data   = json.loads(DATA_JSON.read_text(encoding="utf-8"))
people = data["people"]

# Column definitions
# (excel_header, json_key_or_None, editable, width)
COLUMNS = [
    # Identity (id is key — never edit)
    ("id",                   "id",                     False, 28),
    ("full_name",            "full_name",              True,  30),
    ("honorific",            "name_honorifics",        True,  12),
    ("gender",               "gender",                 True,   8),
    ("estimated_age",        "estimated_age",          True,   7),
    ("nationality",          "nationality",            True,  14),
    ("location",             "location",               True,  24),
    ("career_stage",         "career_stage",           True,  18),
    # Current role
    ("current_primary_role", "current_primary_role",   True,  32),
    ("current_primary_org",  "current_primary_org",    True,  32),
    # Info: all current roles (read-only, helps verify)
    ("current_roles_detail", None,                     False, 50),
    # Flags
    ("is_chairman",          "is_chairman",            True,  11),
    ("is_csuite",            "is_csuite",              True,   9),
    ("is_senior_mgmt",       "is_senior_mgmt",         True,  11),
    ("is_ne_director",       "is_ne_director",         True,  11),
    ("is_board_member",      "is_board_member",        True,  11),
    ("is_gov",               "is_gov",                 True,   8),
    # Counts (recomputed in build_data, but editable as override)
    ("num_current_boards",   "num_current_boards",     True,  12),
    ("num_past_boards",      "num_past_boards",        True,  12),
    ("num_employers",        "num_employers",          True,  12),
    ("years_experience",     "years_total_experience", True,  12),
    # Quality
    ("data_quality",         "data_quality",           True,  11),
    ("confidence",           "extraction_confidence",  True,  10),
    ("source_linkedin",      "source_linkedin",        True,  36),
    # Info: where the record came from
    ("batch_source",         None,                     False, 22),
    # Validation columns (filled by reviewer)
    ("VALIDATED",            None,                     True,  10),
    ("NOTES",                None,                     True,  44),
]

FLAG_COLS = {"is_chairman","is_csuite","is_senior_mgmt","is_ne_director","is_board_member","is_gov"}


def current_roles_detail(p):
    cur = [r for r in p.get("roles", []) if r.get("is_current")]
    parts = []
    for r in cur[:5]:
        title = r.get("role_title") or ""
        org   = r.get("organization") or ""
        if title or org:
            parts.append(f"{title} @ {org}" if (title and org) else (title or org))
    return " | ".join(parts)


def get_cell_value(p, col):
    hdr, key, editable, _ = col
    if hdr == "current_roles_detail":
        return current_roles_detail(p)
    if hdr == "batch_source":
        return p.get("_metadata", {}).get("batch_source", "")
    if hdr == "VALIDATED":
        return p.get("_metadata", {}).get("validated", "")
    if hdr == "NOTES":
        return p.get("_metadata", {}).get("validation_note", "")
    if key:
        val = p.get(key)
        if isinstance(val, bool):
            return "Y" if val else "N"
        return val if val is not None else ""
    return ""


# Styles
FILL_HDR       = PatternFill("solid", fgColor="1F4E79")
FILL_READONLY  = PatternFill("solid", fgColor="D9D9D9")
FILL_EDITABLE  = PatternFill("solid", fgColor="FFFFFF")
FILL_LOW_RO    = PatternFill("solid", fgColor="FFE699")
FILL_LOW_EDIT  = PatternFill("solid", fgColor="FFF2CC")
FILL_VALIDATED = PatternFill("solid", fgColor="E2EFDA")

FONT_HDR  = Font(name="Calibri", bold=True, color="FFFFFF", size=10)
FONT_DATA = Font(name="Calibri", size=10)
ALIGN_C   = Alignment(horizontal="center", vertical="center")
ALIGN_L   = Alignment(horizontal="left",   vertical="center", wrap_text=False)

# Build workbook
wb = Workbook()
ws = wb.active
ws.title = "Validation"

headers = [c[0] for c in COLUMNS]
nrows   = len(people)
last_col = get_column_letter(len(COLUMNS))

# Header row
for ci, col in enumerate(COLUMNS, start=1):
    cell = ws.cell(row=1, column=ci, value=col[0])
    cell.font      = FONT_HDR
    cell.fill      = FILL_HDR
    cell.alignment = ALIGN_C
ws.row_dimensions[1].height = 20

ws.freeze_panes = "A2"
ws.auto_filter.ref = f"A1:{last_col}1"

# Data rows
for ri, p in enumerate(people, start=2):
    is_low  = (p.get("data_quality") or "").lower() == "low"
    is_done = str(get_cell_value(p, COLUMNS[headers.index("VALIDATED")])).upper() == "Y"

    for ci, col in enumerate(COLUMNS, start=1):
        hdr, key, editable, _ = col
        val  = get_cell_value(p, col)
        cell = ws.cell(row=ri, column=ci, value=val)
        cell.font      = FONT_DATA
        cell.alignment = ALIGN_L

        if is_done:
            cell.fill = FILL_VALIDATED
        elif is_low:
            cell.fill = FILL_LOW_RO if not editable else FILL_LOW_EDIT
        else:
            cell.fill = FILL_READONLY if not editable else FILL_EDITABLE

# Column widths
for ci, col in enumerate(COLUMNS, start=1):
    ws.column_dimensions[get_column_letter(ci)].width = col[3]

# Data validations
def make_dv(formula, col_name):
    dv  = DataValidation(type="list", formula1=formula, allow_blank=True, showDropDown=False)
    col = get_column_letter(headers.index(col_name) + 1)
    dv.add(f"{col}2:{col}{nrows+1}")
    ws.add_data_validation(dv)

make_dv('"Y,N"',           "VALIDATED")
make_dv('"low,medium,high"', "data_quality")

dv_flag = DataValidation(type="list", formula1='"Y,N"', allow_blank=True, showDropDown=False)
for fc in FLAG_COLS:
    col = get_column_letter(headers.index(fc) + 1)
    dv_flag.add(f"{col}2:{col}{nrows+1}")
ws.add_data_validation(dv_flag)

# Legend sheet
leg = wb.create_sheet("Legend")
leg_data = [
    ("Colour",   "Meaning"),
    ("White",    "Editable field — change freely"),
    ("Grey",     "Read-only / info column — do not edit"),
    ("Yellow",   "Low data quality — needs more attention"),
    ("Green",    "Marked VALIDATED = Y"),
]
LEG_FILLS = [
    PatternFill("solid", fgColor="1F4E79"),
    FILL_EDITABLE,
    FILL_READONLY,
    FILL_LOW_EDIT,
    FILL_VALIDATED,
]
for ri, (label, desc) in enumerate(leg_data, start=1):
    leg.cell(ri, 1, label).fill  = LEG_FILLS[ri-1]
    leg.cell(ri, 1).font         = Font(bold=(ri==1), color="FFFFFF" if ri==1 else "000000")
    leg.cell(ri, 2, desc)
leg.column_dimensions["A"].width = 14
leg.column_dimensions["B"].width = 48

inst = wb.create_sheet("Instructions")
inst_rows = [
    ("How to use this file", ""),
    ("", ""),
    ("1. Edit white cells only", "Grey cells are read-only (id, computed info)"),
    ("2. VALIDATED column",      "Set to Y when a row is confirmed correct"),
    ("3. NOTES column",          "Add any correction notes — these are appended to the person's JSON"),
    ("4. Flags (is_chairman etc.)", "Y = true, N = false. Dropdowns provided."),
    ("5. current_primary_role",  "If you correct this, also fix the role title in the roles array (via NOTES)"),
    ("6. Save the file",         "Save as .xlsx (keep the same filename or pass path to import script)"),
    ("7. Load back",             "Save the file, then run scripts/import_validation.py on it to apply the changes"),
    ("", ""),
    ("Columns NOT to edit", "id, current_roles_detail, batch_source"),
]
for ri, (col1, col2) in enumerate(inst_rows, start=1):
    inst.cell(ri, 1, col1).font = Font(bold=True)
    inst.cell(ri, 2, col2)
inst.column_dimensions["A"].width = 30
inst.column_dimensions["B"].width = 60

# Save
OUT_XLSX.parent.mkdir(exist_ok=True)
wb.save(OUT_XLSX)

low_count = sum(1 for p in people if (p.get("data_quality") or "").lower() == "low")
val_count = sum(1 for p in people if (p.get("_metadata") or {}).get("validated") == "Y")

print(f"Exported {nrows} people -> {OUT_XLSX}")
print(f"  Yellow rows (low quality): {low_count}")
print(f"  Green rows  (validated)  : {val_count}")
print(f"  Editable columns         : {sum(1 for c in COLUMNS if c[2])}")
print(f"  Read-only columns        : {sum(1 for c in COLUMNS if not c[2])}")
