# Markets Recon output guide

The CSV and Excel workbook show the same investment views. A row connects a firm's view on a sub-asset class to the source wording and the place to find it.

## Client columns

| Column | What it means |
| --- | --- |
| Firm | The investment firm whose view is shown. |
| Date | Publication date in day/month/year format. Multiple dates can be separated by a vertical bar. Blank when unavailable. |
| Source | Document title. A vertical bar separates titles when a row draws on multiple documents. |
| URL | Link to the source when available. Multiple links can be separated by a vertical bar. |
| Sub-Asset Class | The most specific asset label assigned from the fixed asset list. |
| Asset Class Category | The category associated with that sub-asset in the asset list. |
| Canva Groupings | The display grouping assigned to that sub-asset in the asset list. |
| Asset Class | The broad asset class associated with the sub-asset. |
| View | `O`, `N`, `U` or `UNCERTAIN`. See View codes below. |
| Reasoning | Why the source wording supports the view. |
| Verbatim Evidence | Quoted source wording. An ellipsis can join separate excerpts. Four vertical bars separate multiple passages. |
| Locator | Where to find the evidence. It can show a PDF page, heading, chart or table name, or be blank. |
| Reviewer Notes | Details from the checker, reconciliation or page check that help you assess the row. Blank when there are no notes. |
| confidence | A score from 0 to 100 calculated using fixed rules for the evidence, clarity of the view, asset match and other checks. |
| band | `High` (75–100), `Medium` (50–74) or `Low` (below 50). |
| review_flag | `strong_review` for low confidence, `review` for a judgment to inspect, or `none` when no review judgment is flagged. |
| Basis | `Stated` for a direct position or preference, `Inferred` for a view drawn from the firm's argument, or `Forecast` for a view derived from a numerical forecast change. |
| Checker doubt | `Direction` when the checker is unsure the evidence supports the view, `Stance` when it is unsure the passage expresses a forward-looking position, and `Asset scope` when it is unsure the passage applies to the asset. A row can list several doubts. On `UNCERTAIN` rows, the stance is already unresolved, so `Stance` is omitted. `Not checked` indicates a missing check when no specific doubt is shown. Otherwise the cell is blank. |

## View codes

- **O (Overweight) and U (Underweight).** The firm adopts a positive or negative stance, such as an overweight or underweight, an explicit preference or caution, or a portfolio action such as adding or exiting. Risk caveats lower conviction but keep the direction. A trimmed or closed position is shown at the stance the firm ends at.
- **N (Neutral).** The firm is neutral, at target or market weight, balanced or explicitly without conviction, or says an asset is near its target or has limited upside. A relative preference ("we prefer X over Y") is also `N` unless an absolute view or a portfolio action backs a direction; the reasoning explains the tilt. A preference between issuer quality tiers is the exception and can give `O` and `U`.
- **UNCERTAIN (No confirmed stance).** The firm discusses the asset without taking a position: two-sided, conditional or hypothetical commentary, or a forecast, observation or market description that conveys no stance. A weak hedge such as "may" or "could" does not set a direction on its own. Reconciliation also uses `UNCERTAIN` when two conflicting calls remain or a vote ties. A conflict result is flagged for review.

## Reading the review flags and locators

A flag means the checker or another check doubts the row. Start with `strong_review`, then read `review` rows for issues such as a checker doubt or a conflict between documents. `UNCERTAIN` on its own is not flagged. An `UNCERTAIN` row is flagged when the checker doubts its direction or asset scope, or for the same reasons as any other row, such as low confidence or a conflict. A `Medium` band can reflect an inference or evidence limitation on a row with `review_flag` set to `none`.

When the PDF text matches on one page, the page check can confirm, add or correct that page. A match on several pages can remove an ambiguous citation. **Not text-verified** means the cited page was kept because the quote could not be matched word for word in the PDF text. Open the cited page to check the wording in context, especially for charts and tables. Page-check notes are informational and carry no review flag of their own.
