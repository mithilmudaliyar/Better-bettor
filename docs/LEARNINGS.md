# What this project learned

A readable summary of the research results and the lessons behind them. For
the full evidence, every defect in the order it was found, see
[`FINDINGS.md`](FINDINGS.md).

## The question

Can a model built on free public data (historical odds, results, Elo, form,
rest days, team news) beat the bookmakers' prices on football, well enough to
cover their margin?

**Short answer: no.** The market won every comparison, and every idea for
closing the gap turned out to be information the market already had.

## 1. The market beats the model everywhere

Walk-forward backtests on 9 leagues (77,274 matches, 2005/06 to 2025/26),
scored by log loss against the de-vigged bookmaker price. Lower is better; a
positive gap means the market won.

**Match odds (h2h)**

| league | model | market | gap | ROI, 95% CI |
|---|---|---|---|---|
| serie_a | 0.9578 | 0.9564 | +0.0014 | +3.52% [-0.39%, +7.44%] |
| efl_league_one | 1.0365 | 1.0324 | +0.0041 | -1.63% [-5.23%, +1.97%] |
| scottish_prem | 0.9652 | 0.9583 | +0.0069 | +2.37% [-4.43%, +9.16%] |
| efl_champ | 1.0450 | 1.0380 | +0.0070 | -1.83% [-5.30%, +1.63%] |
| la_liga | 0.9636 | 0.9562 | +0.0074 | +0.39% [-4.60%, +5.38%] |
| efl_league_two | 1.0624 | 1.0549 | +0.0075 | -1.13% [-4.91%, +2.64%] |
| bundesliga | 0.9887 | 0.9772 | +0.0115 | -1.56% [-7.46%, +4.34%] |
| epl | 0.9690 | 0.9556 | +0.0134 | -2.94% [-7.88%, +1.99%] |
| ligue_1 | 1.0048 | 0.9868 | +0.0180 | -4.65% [-9.29%, -0.02%] |

**Over/under 2.5 (totals):** the market also wins all nine, with gaps from
+0.0031 (Championship) to +0.0191 (La Liga).

So 18 out of 18. Serie A h2h came closest and its ROI interval still includes
zero.

## 2. What was tried, and what happened

| idea | result |
|---|---|
| Gradient-boosted trees instead of logistic regression | Worse. Trees chop a strong continuous price signal into steps and spend capacity on noisy form features. |
| Isotonic calibration on top | Worse (0.9655 vs 0.9593). Logistic regression already optimises log loss. |
| Shots, shots on target, corners as form | No help on either market. |
| 4x more history (back to 2005) | Closed none of the gap on its own. |
| **Cross-book consensus price as a feature** | **The one thing that worked.** Cut the gap by a half to two thirds. |
| **Dropping features that describe the book population** | **The second thing that worked.** Found only by running on live odds (see section 7). |
| Opponent-adjusted form | Worse. Elo already carries opponent strength. |
| Rolling training window instead of expanding | Small gains in a few leagues, all within 0.001 to 0.003, and the challenger failed the significance test. |
| Predicting line movement instead of the match | Out-of-sample R² about zero, negative in six of nine leagues. |

## 3. The model knows a tiny something, and it is not enough

**Closing-line value (CLV)** asks whether the line moves toward the model's
picks between open and close. In three leagues it does, significantly:

| league | mean drift toward the pick | bookmaker margin per outcome |
|---|---|---|
| la_liga | +0.25 points | 0.86 points |
| efl_league_one | +0.16 points | 1.17 points |
| efl_champ | +0.11 points | 0.96 points |

The signal is real and **four to eight times too small** to pay the margin.
That is why a market can have positive CLV and still lose money.

**Blending** asks a sharper question: if you mix `w × model + (1 - w) ×
market`, how much weight does the model earn? In 9 of 18 combinations the
answer is **zero**. The best was Serie A h2h at w = 0.45, gaining 0.0013 log
loss, and that weight was fitted on the same rows it was scored on, so it is
an upper bound.

What this means: everything non-price the model carries (Elo, form, rest) is
worth about nothing on top of a price.

## 4. Six signal ideas, one shape

| signal | verdict |
|---|---|
| Elo, form and rest on top of the price | 9 of 18 combinations give the model zero weight |
| Line movement as a target | No predictive power |
| Team news (53,813 injuries and absences) | +0.0002 log loss, because **the line already moves with injuries** (corr +0.105, p = 9e-11) |
| Asian handicap line bias | Real at 2.5σ, worth **+0.27% ± 1.26%** once you attach a price |
| Promoted and relegated teams | The suspected weakness isn't there. The model does relatively *best* on low-history teams. |
| Differences between bookmakers | Sharpest to dullest book is 0.0026 log loss, against a 0.008 to 0.012 margin |

Every time: **the signal is real, the market already has it, and what's left
is smaller than the margin.**

The team news case explains the mechanism best. Even a perfect injury-timing
edge (knowing about a three-player imbalance and betting the opening line
before it moves) captures 0.48 probability points against a 1.09-point margin.
Less than half.

### The screening rule this produced

Before building anything on a new signal, ask two cheap questions:

1. Does the betting line already move with it? If yes, the market has it.
2. Is that movement bigger than the margin? If not, it can't make money even
   if you're first.

## 5. Asian handicap: the price says nothing

Every bookmaker handicap price in the archive sits within 0.0035 of ln(2) =
0.6931, which is a coin flip. The bookmaker's opinion is in the **line**
(-1.5), not the price (both sides at about evens). So "the model beat the
market" on two leagues meant it beat a coin flip by 0.003, which is not
evidence of anything. Handicap history also only starts in 2019, so the
fastest league would need about five and a half years of live paper trading
to reach a 400-bet sample.

## 6. Live paper trading agrees

The system has run unattended since August 2026, logging a prediction for
every outcome on the board. The first market to reach active paper betting,
Championship match odds (October 2026), stood at **159 bets, ROI -32.9%**
two months in. That is inside the noise once you account for testing 18
markets, and consistent with every backtest above.

## 7. Statistical lessons

- **Correct for how many things you tested.** Ligue 1's h2h ROI interval
  excluded zero, on the losing side. With 18 combinations tested, about one
  will clear a 95% bar by pure chance. If it had landed on the winning side it
  would have looked exactly like an edge. Bonferroni correction fixes it, and
  the gate now counts the size of the search itself instead of trusting
  someone to pass a flag.
- **Small samples lie.** On EPL alone, teams with 20 to 38 matches of history
  showed the model beating the market by 0.0113, on 59 matches. Pooled across
  leagues (325 matches) it was -0.0014.
- **Compare models on the same rows, paired.** Match-to-match variance dwarfs
  the difference between two models. An unpaired bootstrap says "can't tell"
  forever.
- **Score the baseline on the same rows as the model.** The model was once
  scored on every match while the market was scored only on matches it priced.
  The unpriced ones are harder, so the "gap" was measuring which rows each side
  skipped.
- **Check what the training data actually contains.** 70% of totals training
  rows had no price, because the odds archive starts in 2019 while results
  start in 2005. One fold trained with no price column at all. With the price
  present, the model was level with the market on five of nine totals leagues.
- **A real mechanism is not a real improvement.** La Liga's over-2.5 rate fell
  while every other league's rose, which explained the model's bias exactly.
  The fix still failed the significance test on 1,566 validation rows.
- **Training data must look like live data.** The archive has 2 books per
  match, the live board has 22. Features describing the book population
  (number of books, spread, overround) meant different things live, and pushed
  one prediction from 0.25 to 0.505. Dropping them improved the backtest too.

## 8. Engineering lessons

Most of the ~50 defects in FINDINGS were found the same way: run the real
thing, read its output, and compare it to a fact the code already knew.
Passing tests found almost none of them.

1. **A check that is described but never called looks exactly like a check
   that found nothing.**
2. **A comment is not a guard.**
3. **A fact written in one file is not enforced in another**, and a fix in one
   function doesn't travel to its sibling.
4. **A log nobody reads is a guard nobody has.**
5. **A component can be right about a slightly different question** than the
   one being asked, and so can a verification.
6. **One number answering two questions** only works until they need
   different values.
7. **"Unknown" is not "no".** A failed check means no edge; a missing
   measurement means we don't know yet. Squeezing three states into two sends
   people hunting for the wrong problem.
8. **A test fixture that doesn't look like production can't test
   production.** `[row] * 100` is one object a hundred times.
9. **A market is live only when the registry, the translator and the fetcher
   all name it.** Two out of three fails silently.
10. **Renaming an event renames it for every reader**, and the readers are in
    different files.
11. **A report where every line is familiar is a report nobody reads.**
12. **Probe the API, don't trust the pricing page.** A plan's season list
    claimed access it refused, and a widely cited free archive returned 404.

Some concrete examples:

- The duplicate-prevention key never worked, because the database partition
  column was part of the unique index. Four runs over an unchanged board wrote
  15 rows for 9 predictions. Running more often would have reached the sample
  target faster.
- A 500-requests-per-month API limit wasn't modelled, only per-hour ones. The
  loop would have run three days, gone quiet, and still reported healthy.
- A broken database URL killed the loop for 24 hours. The health check
  couldn't report it, because the heartbeat lives in the database that was
  unreachable.
- An outlier filter could never fire: its threshold sat above the largest
  move in a week of real data. It had been calibrated on a market the system
  doesn't even model.

## Bottom line

The pipeline works and is honest about what it finds. What it finds is that
free public football data does not beat the closing line. Anything that does
will have to be information the market hasn't already absorbed, and the
screening rule above is the cheapest way to find out before building it.
