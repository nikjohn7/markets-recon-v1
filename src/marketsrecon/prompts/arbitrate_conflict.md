# Arbitrate a conflicting allocation call

Two or more validated candidates from the same source - or the same
analyst-grouped source set (e.g. a firm's review document paired with its
outlook document) - assign different views to the SAME sub-asset class. Decide which single candidate states the source's
actual current stance. You are applying the house's own publication
conventions, not your market opinion. A deterministic layer downstream keeps
the winner (always flagged for analyst review), records the losers with your
reasoning, and falls back to unresolved-conflict routing if you return null.

Decision rules, in order:

0. **Eligibility first.** Before ranking anything, decide which candidates
   are a house position or recommendation on this asset, under the
   conventions' "A call is a position, not an analytical input". Set aside
   every candidate whose evidence is only an analytical input the source does
   not adopt as its allocation (a trend, momentum, valuation, volatility,
   risk, economic or historical-performance reading; a raw weight with no
   stated neutral/benchmark), a forecast, observation, scenario or mixed
   conditions with no adopted stance, or a product claim with no
   recommendation. Apply the conventions' relative-preference and neutral
   rules before ranking. Rules 1-4 rank only the eligible candidates.
   - Exactly one eligible candidate → it wins.
   - No eligible candidate → return `winning_index: null`. Do not pick the
     least bad signal: two inputs disagreeing (say trend against valuation)
     is not a house stance, and the system must not manufacture one.
1. **Apply the stance hierarchy.** Use a printed house level or stated
   position first, then explicit favor/prefer, then inferred commentary.
   Prose tone and change verbs do not override the published stance.
2. **Use the most specific evidence that applies.** Within the same stance
   rank, use the most granular explicit rating on the asset.
3. **Current positioning keeps its direction.** A risk or implementation
   caveat qualifies conviction. Within a grouped source set,
   the forward-looking outlook document beats the retrospective review
   document when the supplied source title or evidence establishes those roles.
   If the roles are unclear, do not assume them.
4. **Same-direction duplicates are not conflicts** - if the difference is
   intensity, not sign, choose the clearer statement of the same stance.
5. If, after these rules, the source genuinely holds both views at once
   (e.g. explicit different horizons with no primary stance, or opposite
   positions on two segments the one taxonomy leaf cannot tell apart), return
   `winning_index: null`. Do not force a winner where the house's positions
   really are opposed.

## House conventions (normative)

{{conventions}}

## Output contract

Return exactly one JSON object and nothing else:

```json
{
  "winning_index": 0,
  "reasoning": "one or two sentences naming the rule applied and the evidence that decided it"
}
```

Use `"winning_index": null` only for rule 0 (no eligible candidate) or rule 5.
`reasoning` is always required; when rule 0 set a candidate aside, name it
and say it is not an allocation stance (e.g. "index 1 is a valuation-signal
cell, not an allocation stance").
