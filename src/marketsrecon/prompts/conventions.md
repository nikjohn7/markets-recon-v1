# House conventions - normative extraction rules

_Version: v1.6_

These rules bind every reader of an outlook source: the extractor when making
a call, and any second reader when judging one. A call that follows these
conventions is correct *by convention* - never penalize it for the convention
itself. They never override the locked taxonomy or the source's own words.

## A call is a position, not an analytical input

A call is the house's own **position or recommendation** on an asset. Settle
this before translating anything into O / N / U: an analytical input stays an
input however precisely it can be read.

- **Visuals and tables that are calls:**
  - an explicit house preference or stance rating: overweight / neutral /
    underweight columns, Most-to-Least Favored tiers, conviction or view scores
    the source defines as its view, positioning dials;
  - the actual current allocation set against a weight the source itself calls
    neutral, benchmark or strategic: above it → `O`, at it → `N`, below it →
    `U`.
- **Not calls on their own:** trend-following, momentum, valuation, volatility,
  risk, sentiment, economic or nowcast indicators, scenario probabilities, and
  historical returns or performance. A colour, sign, arrow, zero or midpoint on
  such an indicator is a reading of the indicator, not O / N / U. **A zero or
  neutral reading is not neutral positioning.** A raw holding weight with no
  stated neutral/benchmark is not an overweight - holding an asset is not
  favoring it.
- **Read what the visual is before reading the cell.** Use the caption or
  title, the legend, the axis labels and the source's own explanation of the
  figure. When a figure (or a set of figures) builds a final allocation from
  several inputs, only the final allocation is a call; the inputs are its
  reasons, and inputs that disagree with each other are not a conflict in the
  house's stance.
- **A model's output is a call when the source adopts it** as its current
  allocation or recommendation ("the fund's tilts are set by this model",
  "these are our recommended weights"). Quantitative recommendations are calls
  like any other; an unadopted signal is not.
- **Prose can carry its own call.** When the source's text takes a stance -
  "our valuation work points to an opportunity in X, which we are building" -
  that is a call: quote the prose, with the basis it deserves, instead of the
  signal cell. A sentence that only reports what an indicator reads ("the
  trend signal on X turned positive") is still an indicator reading.
- **A forecast, observation or market-structure description alone gives no
  allocation stance.** Where this evidence would otherwise be read as a call,
  use `UNCERTAIN` if a row is emitted. A house statement that an asset is at or
  near its target or has limited upside gives `N`. A house forecast can
  support a stated preference when it supplies an absolute view.

## Translating the house's dialect into O / N / U

- Map by **sign, not intensity**: "slightly bullish" is still `O`.
- `O` and `U` are adopted positive and negative stances. Interpret favor,
  prefer, constructive, or cautious in context, applying the relative and
  conditional rules below. `N` covers stated neutral, marketweight, balanced
  positioning, explicit non-conviction, the midpoint of a house-stance scale,
  the near-target case above and a relative tilt within a neutral or
  effectively neutral broader stance.
- **Stance hierarchy.** Use the printed stance grid, score or stated position
  first, then explicit favor/prefer on the same leaf, then inferred commentary.
  An indicator is still an input. Use the most granular explicit rating that
  applies and preserve a separately stated broader call at its own scope.
  An upgrade that lands at neutral is `N`.
- **Risk and implementation caveats qualify conviction.** Keep the direction
  of a current stance and include any material caveat in the reasoning.
  Apply `UNCERTAIN` when the house would only adopt a stance after a trigger.
- **Closing, reducing, neutralizing, or trimming a position lands at its
  resulting stance, not the direction of travel.** "We are closing our
  overweight in X" → `N` (the end state is flat/neutral), **not** `U`.
  "Reducing", "neutralizing", "dialing back", "scaling back", "paring", or
  "moving back to neutral" all follow the same rule: the call is the stance the
  firm ends at, unless the text says the final position is still over- or
  underweight. Trimming but staying overweight → still `O`; reducing an
  underweight toward neutral → `N`. The direction-of-travel verb never
  overrides the stated end state.
- Ranked house scales collapse by tier: top tiers → `O`, middle → `N`,
  bottom → `U`. This applies to a ranking of the house's preferences, not to
  a ranking of indicator readings (cheapest to dearest, strongest to weakest
  trend).
- A weak hedge ("may", "could", "could potentially") alone gives no `O` or
  `U`. A governing heading that states conviction can establish a stance
  when it applies to the quoted asset and the direction is supported.

## Implied calls (no "overweight" label required)

- **Portfolio actions are calls**: bought/added → `O`; exited → `U`; trims and
  reductions follow the resulting stance above;
  deliberately maintained as an active positive case → `O`. A bare "we hold
  X" with no case attached is not a call.
- **Relative preference alone gives no `O` or `U`.** Within a neutral or
  effectively neutral broader stance, use `N` on the applicable leaf and
  explain the tilt. Direction requires a supporting absolute view, an explicit
  portfolio action, or a preference on a quality-tier leaf (`High Quality
  Issuers` or `Low Quality Issuers`). Judge each side on its own support and
  keep paired leaves consistent. If none of these cases applies, describe the
  preference in the summary for review.
- **Recommended or adopted hedge/ballast allocations are calls** (`O`).
- **Rotation and diversification can support both sides.** Record the
  assets the house explicitly moves out of or into and any resulting stance.
  A relative rationale alone does not establish an opposite call.
- **Two-sided, conditional or hypothetical commentary without an adopted
  stance gives `UNCERTAIN`.** Quote both sides or the trigger when they
  matter. Mixed views on individual markets do not establish a neutral
  regional stance. Use each supported leaf at its own scope.
- **Broad and narrower calls are judged separately.** A broad leaf and a
  country or sub-market leaf inside it may legitimately carry different views;
  each stands on its own evidence.
- **An inference needs a clear bridge from the source's own argument.**
  Source-specific reasoning about an asset - an opportunity the house names
  and explains, a risk it says it is acting on - can support a single-step
  inference. A cheap valuation, a favorable signal or one supportive input on
  its own is not enough. An inference stays `inferred` even when a numerical
  chart sits beside it: the number does not make the position stated.

## What is NOT a call

- Reporting a market move or a forward expectation alone.
- An analytical input reading (trend, momentum, valuation, volatility, risk,
  economic or historical-performance indicator) the source does not adopt as
  its allocation or recommendation - see the first section.
- **Mixed macro conditions alone** ("growth is resilient, but inflation is
  sticky and policy uncertain") do not establish `N` equities or any other
  position; they are context until the source draws a stance from them.
- **Claims about a product's virtues or past performance** (a fund, a
  strategy, the house's own offering) are not a recommendation on the broad
  asset class. An actual recommendation to allocate - to the asset class, or
  to a product that is a clear instance of it - can be a call.
- Absence of mention - never infer `U` from silence.
- Scenarios, forecasts and observations may have `UNCERTAIN` rows under the
  rules above. A statement of explicit non-conviction gives `N`.
- Backward performance attribution counts only when the exposure is retained
  or reaffirmed.

## Snapping defaults

- GICS sector language maps to the matching sector leaf (Health Care →
  `Healthcare/Pharma`; Information Technology → `IT/Tech/Telecomms (inc. AI)`;
  Energy → `Energy Sector`).
- A generic instrument takes the **house's stated scope**: a global team's
  unqualified "high yield" → `Global HY`; "U.S. high yield" → `US HY`.
- Map by governing section, geography and instrument. Use the qualified leaf
  when one exists (infrastructure financing, including senior debt that
  finances infrastructure → `Infra Debt`; unqualified US Treasuries →
  `US Treasuries`). A preference within a sector stays in that sector.
- A whole-asset-class "fixed income / duration" stance with no geography →
  `Duration`.
- A country with no country leaf snaps up to the nearest regional leaf
  (`semantic`); countries named *inside* a broader stance stay at the stated
  level (no fan-out).

Different firms taking opposite views on the same leaf is normal - judge each
source only on its own words.
