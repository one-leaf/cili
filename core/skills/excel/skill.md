---
name: Excel
description: 读取、分析、创建和格式化 Excel 表格：公式、透视表、多工作表、图表、条件格式、批量清洗，导出 PDF 或转 CSV。Use when 用户说"Excel / 表格 / xlsx / xls / csv / 做个表 / 统计一下 / 透视一下 / 财务报表 / 公式怎么写"。
roles: [master, worker, lite]
---

# Excel Spreadsheet Processing

## Mental Model

Pick a layer by goal — don't rely on a single toolkit:

```
pandas             → data analysis: read tables, filter, aggregate, statistics, transform
openpyxl           → structural ops: cells, formulas, styles, merges, column widths, multiple sheets
Formulas first     → anything computable in the deliverable is an Excel formula (=SUM etc.), never hardcoded results
Excel COM (pwsh)   → recalculate formulas, legacy .xls/.xlsb compat
office2pdf tool    → export PDF via Excel/WPS COM (cached; print layout)
pdf2markdown tool  → parsing table/formula-dense documents (see file-parsing skill)
```

**Core principle — formulas first**: a delivered `.xlsx` should be "alive" — totals, shares, growth rates, and averages are all written as formulas referencing source cells, so Excel recalculates automatically when source data changes. Hardcoding computed results is wrong.

**Local environment**: `openpyxl` / `pandas` / `xlrd` installed; `pyxlsb` not installed (pip install it before using `.xlsb`); Excel COM available; LibreOffice unavailable → formula recalculation and PDF export go through COM. Parsing-library selection details follow the `file-parsing` skill.

## Task → Approach

| Task | Approach |
|------|----------|
| Read/analyze/aggregate/statistics | `pandas` (`read_excel`) |
| Create workbook, write formulas, style | `openpyxl` |
| Edit existing workbook (preserve formulas/format) | `openpyxl` `load_workbook` |
| Multiple worksheets | `wb.sheetnames` / `wb[sheet]` |
| Legacy `.xls` | Excel COM → `.xlsx` first (see below); `xlrd` only without Office |
| `.xlsb` binary | Excel COM → `.xlsx` first; `pyxlsb` only without Office |
| `.csv` / `.tsv` | `pandas` `read_csv` (large files: `chunksize`) |
| Recalculate / materialize cached values | Excel COM open → save |
| To PDF | `office2pdf` tool (Office/WPS COM under the hood) |

## Reading & Analysis

```python
import pandas as pd
df = pd.read_excel('f.xlsx')                 # first sheet by default
sheets = pd.read_excel('f.xlsx', sheet_name=None)  # all sheets → dict
df.head(); df.info(); df.describe()
```

- Output location: write the final file to the user-specified path; if none, write under `docs/` (e.g. `docs/out.xlsx`), never the workspace root. Intermediates go to `.cili/tmp/excel/`.
- Be explicit about types: `dtype={'id': str}`, dates `parse_dates=['col']`, to avoid leading zeros/dates being inferred wrong.
- Large files: `usecols` to read only needed columns, or `read_only=True`.
- Very large CSVs use `chunksize=100000` chunked processing.

## Creating & Editing

```python
import os
from openpyxl import Workbook, load_workbook
wb = Workbook(); ws = wb.active
ws['A1'] = '标题'
ws.append(['行', '数据'])
ws['B10'] = '=SUM(B2:B9)'          # formulas first
ws.column_dimensions['A'].width = 20
os.makedirs('docs', exist_ok=True)
wb.save('docs/out.xlsx')   # user-specified path wins; never the workspace root

wb2 = load_workbook('existing.xlsx')   # editing existing: formulas, styles, merges all preserved
ws2 = wb2['Sheet1']; ws2['A1'] = '新值'
ws2.insert_rows(2); ws2.delete_cols(3)
wb2.create_sheet('NewSheet')
wb2.save('docs/modified.xlsx')
```

**Points**:
- Write data once; every derivable column is a formula (totals, subtotals, shares, growth rates, averages).
- Assumptions (growth rate, margin, multiple) go in their own cells and formulas reference them instead of inlining values: `=B5*(1+$B$6)` rather than `=B5*1.05`.
- Headers state the unit ("Revenue (万元)"), and years/IDs use text format so they don't become numbers.
- Set borders, fills, freeze panes, merged cells explicitly as needed.

## Formula Recalculation (required before delivery)

`openpyxl` writes formula strings but does not calculate them nor store cached values — another program reading with `data_only=True` gets `None`. Before delivery, open the file once with Excel COM to recalculate and save:

```
pwsh tool: New-Object Excel.Application → Workbooks.Open → CalculateFull → Save → Close → Quit → ReleaseComObject
```

(LibreOffice is unavailable; the only reliable recalculation engine here is Excel itself.)

## Number Formats & Visual Conventions

- Currency: `#,##0`, unit stated in the header.
- Percent: `0.0%`; zeros display as `-`: `0.0%;-0.0%;"-"`.
- Negatives in parentheses `(123)` rather than `-123`: `#,##0;(#,##0)`.
- Financial model color coding (when no template): blue text = editable input assumption, black = formula-calculated, green = cross-sheet reference, red = external link, yellow fill = assumption needing attention.
- Respect existing templates: if the user supplied a template, follow its formatting strictly; don't impose new conventions.

## Pitfalls

- **Index offset**: Excel is 1-based (row=1,col=1 = A1); pandas DataFrames are 0-based.
- `data_only=True` reads cached values, but saving with it open drops formulas — keep data_only off when you need to preserve formulas.
- Column names carry past Z (column 64 is BL, not BK); use `openpyxl.utils.get_column_letter` for conversions.
- Formula validation before delivery: check for `#REF!`/`#DIV/0!`/`#VALUE!`/`#NAME?`, especially cross-sheet references (`Sheet1!A1`) and division by zero.

## Legacy .xls / .xlsb: Convert to .xlsx First

**On `.xls` / `.xlsb`: first check whether Office is installed locally; if so, convert to `.xlsx` via Excel COM before the steps above** — conversion preserves formulas, styles, merges, and multiple sheets, so openpyxl can read/write losslessly.

```
pwsh tool: New-Object Excel.Application → Workbooks.Open(input.xls) → SaveAs(output.xlsx, 51=xlOpenXMLWorkbook) → Close → Quit → ReleaseComObject
```

Verify the result opens in openpyxl. Only without Office do you fall back to the read-only engines `xlrd` (`.xls`) / `pyxlsb` (`.xlsb`), which cannot preserve all formatting. **Never change the extension to fake `.xlsx`**.

## Conversion

**To PDF**: call the `office2pdf` tool with `file_path` (optionally `output_path`). Excel/WPS COM opens the workbook read-only with macros/link updates disabled and exports its print layout; set print areas/page setup in the workbook first if you need specific sheets. Do not hand-write COM scripts for PDF export.
