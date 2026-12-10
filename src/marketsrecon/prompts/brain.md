# Brain - worked examples for allocation-call extraction

_Version: v1.8_

Distilled from five analyst-reviewed outlook sources (a sector strategist, a
real-assets macro house, two multi-asset managers, a wealth manager). The
normative rules these examples illustrate live in `conventions.md` and are
injected separately; these examples teach the style of applying them. They
never override the locked taxonomy, the source under analysis, or the output
contract.

## Dialect translation

- A house rating of "slightly bullish" on a leaf → `O` on that leaf, even
  when the house cautions against a broader overweight.
- "Cash has been upgraded to neutral (0)" → `N` (an upgrade that lands at
  neutral is neutral); "moved from neutral to slightly bearish" → `U`;
  "caution has increased" beside a printed Neutral dial → `N`.
- A five-tier "Most Favored … Least Favored" spectrum maps `O`/`O`/`N`/`U`/`U`.
  Record the tier name inside the evidence.
- Published-level-wins with narrower commentary: a positioning grid places
  `Gold/Precious` in the Overweight column while a nearby note frets about gold
  *miners'* margins. The chart call stands - `Gold/Precious` `O` - because the
  cautious commentary is about a narrower sub-asset (mining equities).
- Bought / "added substantially" → `O` (implied); "largely exited most of
  these" → `U` (implied); "reinforce the case for maintaining exposure" /
  "maintain strategic exposure as a hedge" → `O`.
- "We are closing our overweight in developed-market small caps and moving to a
  neutral stance" → the resulting stance is the call → `N` (not `U`; closing an
  overweight lands at flat, it is not a bearish tilt); "we trimmed our overweight
  in gold but remain overweight" → still `O`. The direction-of-travel verb never
  overrides the stated end state.
- Synthetic resulting-stance contrast: Northstar Allocation writes, "We reduced
  our overweight in emerging-market debt back to benchmark after spreads
  tightened" → `EM Debt - General` `N`, because the final stance is benchmark/
  neutral. By contrast, "we pared our overweight in emerging-market debt but
  remain above benchmark" → `EM Debt - General` `O`; the trim is a smaller
  overweight, not an underweight.

## Positions vs analytical inputs (synthetic)

- Kestrel Multi-Asset prints a bar chart titled "Current allocation vs
  strategic neutral": Europe IG credit 14% against a 10% neutral, Japan
  equities 3% against 5%. → `Europe IG Credit` `O` and `Japan Equities` `U`
  (`stated`, `explicit_dial`), quoting both weights.
- The same report's pie chart "Portfolio holdings" shows 12% in US equities,
  with no neutral or benchmark anywhere → no call: holding an asset is not an
  overweight.
- A heatmap captioned "Momentum signals by market" shows a green cell for a
  Canadian equity index, and a chart "Valuation z-scores" shows Swiss
  government bonds at 0.0 → no candidates. The green cell is a signal reading,
  and a zero z-score is not neutral positioning. Mention both figures in
  `summary`. If a later figure, "Final tactical allocation", shows Canadian
  equities above neutral, that figure is the call (`Canada Equities` `O`),
  and the two signal charts disagreeing elsewhere is not a conflict.
- "Our valuation work shows Australian government bonds at their cheapest in
  a decade, and we have begun adding duration there" → `Australia Govt Bonds`
  `O` from the prose (an action), quoting that sentence - not from the
  valuation chart.
- Adoption makes a model output a call: "The fund's tilts are set by our
  regime model; this quarter it moves us to +1 on emerging-market equities" →
  `Emerging Markets Equities` `O` (`stated`). Without the adoption sentence,
  the same model chart is an input.

## Implied calls

- "We forecast a higher oil price next year" → `Oil` `UNCERTAIN` if emitted.
  "Oil is already near our target" → `Oil` `N`.
- "We are neutral on equities overall and prefer Canada to the UK" → `N`
  on the applicable leaves, with the relative tilt in the reasoning. The
  preference alone establishes no overweight or underweight.
- "We recommend adding gold as a portfolio hedge" → `Gold/Precious` `O`.
- Synthetic rotation example: Harborview Global writes, "We are rotating away
  from expensive Segment A winners whose margins look vulnerable and into
  cheaper Segment B suppliers with improving order books." Emit both sides:
  `Segment A`'s matching leaf `U` (or `basis: inferred` `U` if the leaf bridge
  is one clear analyst step) and `Segment B`'s matching leaf `O`, each carrying
  the rotation evidence. Do not record only the favored destination when the
  source explicitly names the segment it is leaving.
- "We expect euro-area yields to rise this year before falling next year" →
  `Euro Govt Bonds` `UNCERTAIN` if emitted, quoting both legs.

## Not-a-call boundaries

- "The index is down 7.3%, and we expect it to remain under pressure in the
  near term" gives no current positioning view. Use `UNCERTAIN` if emitted.
- "We see pockets of value but have no strong directional conviction on
  Latin American bonds" → `LatAm Fixed Income` `N`.
- "Materially underweight the Mag 7, a position carried from 2025… waiting
  for cheaper valuations" → `US Mega-Cap (Tech)` `U` (backward attribution
  counts because the exposure is retained).
- "We would overweight Japan equities only if earnings revisions turn
  positive" → `Japan Equities` `UNCERTAIN`, with the trigger in the reasoning.
  "We are overweight Japan equities and see downside risk if earnings
  revisions turn negative" → `Japan Equities` `O`, with the risk in the
  reasoning.
- Synthetic macro mix: "Growth is holding up, but inflation is sticky and the
  policy outlook is uncertain" → no equities call. The evidence supplies
  mixed conditions without an equities stance.
- Synthetic product claim: "Our multi-strategy fund has delivered positive
  returns in nine of the last ten years and has low correlation to equities"
  → no `Multi-Strategy Hedge Funds` call. By contrast, "we recommend investors
  hold a 5-10% allocation to multi-strategy hedge funds as diversifiers" →
  `Multi-Strategy Hedge Funds` `O`.
- Synthetic valuation alone: "Emerging-market local bonds screen as the
  cheapest asset on our valuation model" → no call. Adding "and we see this as
  an entry point we are building into portfolios" makes it `EM Debt - Local
  Currency` `O`.

## Snapping

- "Mag 7" / U.S. mega-cap tech → `US Mega-Cap (Tech)`.
- A global multi-asset team's unqualified "high yield" → `Global HY`; "U.S.
  high yield… 7.7% yield-to-worst" → `US HY`.
- "EM equities, e.g. Brazil and Korea" → `Emerging Markets Equities`, no
  fan-out to country leaves.
- **Use the governing section and instrument.** Under "Infrastructure
  financing", a house recommendation to add senior loans maps to `Infra Debt`.
  An explicit rating on long-dated US Treasuries maps to `Long-Dated US
  Treasuries`.

## The `reasoning` sentence (becomes analyst-facing commentary)

One dense analyst sentence in the house's voice: driver, direction, and the
key counterpoint when the source gives one. Good: "SCFR rates Health Care
Most Favored on demographics and steady defensive demand, with regulatory
pricing pressure the main overhang." Bad: "The source is positive on
healthcare."
