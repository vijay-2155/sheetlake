# How SheetLake works

## Finding the data

| Job | Method |
|---|---|
| Heading row | Random forest (scikit-learn), trained at start-up on generated messy sheets. Rising dates or years across a row are a fixed rule |
| Total rows | Checked by adding up the rows above |
| Merged cells and ditto marks | Text and dates are filled down before anything else is read. Merged numbers are not, because every sum would grow |
| Doubtful tables | Marked when the heading is unsure, no column is filled on every row, many values have no column name, a number is merged over rows, a line is merged across the table, the first column is mostly empty, or most columns mix text and numbers |
| Shifted columns with no heading | Column profiles aligned with Needleman-Wunsch. Always marked for checking |
| Types | The type that fits most of the column. Values that do not fit are kept beside it |
| Values used as columns | Columns that add up to a total column, or column names that are months |
| Same field, different names | TF-IDF on names, shared values and known aliases, then clustering |

Nothing is dropped silently: each unused row is stored with the reason.

## Sensing what a tab is for

`tabs.py` compares the tabs of one file and asks. It never joins or removes anything by itself.

| Tab | How it is recognised |
|---|---|
| Part of a list | At least 70% of the columns match by name. Amounts and dates need nearly the same name. A tab without a heading is matched by the order and kinds of its columns |
| Summary | At least 60% of its numbers are totals of a larger tab: per tab, per month or per value of a text column |
| Choices for dropdowns, notes | Columns filled from the top, of different lengths, no value twice; or a single column of text |
| Forms | The same labels on the left of several tabs, with names, dates and numbers mixed beside them |

After a yes, each record holds the name of its tab, and a row is only compared with rows of the same tab. The answer is kept for later files.

## Following versions

Each sheet is matched to a dataset by its columns and by how many of its rows are already known. Then the lake compares three things: the last
Excel value, the current value and the new Excel value. If only Excel changed, the new value wins. If an app changed it too, a person decides.

Which file is newer comes from the date saved inside the workbook. Times are in UTC.

## Storage

One folder, `/lake`, holds the original files and one DuckDB file with the records, every change, and where each record was seen. The state
at any earlier time is rebuilt from the changes. Erasing a record rewrites the whole database file, so the old text does not stay on disk.

## How it was tested

| Check | Result |
|---|---|
| 1,800 random public Excel files | None crashed. No cell lost and no value changed |
| 739 files that are versions of each other | No row missing and no wrong value. 768 of 888 returning tables were joined to their earlier version |
| Server killed while many clients write | No accepted change was lost |
| 104 tables judged by eye | The heading was right on 48 of the 54 that had a clear one. 3 of the 104 were read wrongly without being marked |

An earlier version also read a larger set of 17,718 public files. All opened except 4 that need a password.

Public files used: [VEnron2](https://figshare.com/articles/dataset/VEnron2/4798042) (for research) and
[SpreadsheetBench](https://huggingface.co/datasets/KAKA22/SpreadsheetBench). They are not part of this repository.
