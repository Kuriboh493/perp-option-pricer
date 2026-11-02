# Real edge, or a risk premium?

The retail survey found that buyers of far-dated longshots lose most of their stake, year after year. This note asks whether what sellers earn is a genuine mispricing or simply payment for bearing risk, because the two call for very different decisions about whether and how to trade.

## Short answer

| Strategy | Profit | What it is |
|---|---|---|
| Far-dated longshots (selling 5–20¢ contracts a week or more out) | buyers lose 57–80% of stake | **Most likely genuine mispricing.** Not consistent with a risk premium. Least tested for execution. |

## The distinction

A strategy can earn money in two ways:

- **Risk premium.** You are paid for holding a risk others want to shed. The returns are real but they are wages for risk: steady gains, occasional large losses, and other markets pay the same premium for the same risk.
- **Mispricing.** The price is wrong relative to what the same risk costs elsewhere. You earn more than the going rate for the risk you hold.

For event contracts (Fed decisions, elections) there is no options market to benchmark against, so the test is whether the risk is systematic.

## Far-dated longshots: is the risk systematic?

Across every Kalshi trade from 2021 to January 2026, buyers of non-sports longshots (5–20¢) more than a week before resolution lost 57–80% of their stake; Polymarket shows the same pattern at 35–55%. The question is whether sellers are being paid for risk that cannot be diversified away. Three checks say mostly not:

- **Hits do not cluster.** Monthly maker P&L across seven longshot categories (economics, politics, entertainment, crypto, weather, mentions, companies and science) is barely correlated, mostly between −0.3 and +0.3.
- **It diversifies almost fully.** An equal-risk mix of the seven pools earned a monthly Sharpe ratio of 1.11, against 1.34 if the pools were fully independent and 0.51 for the average single pool.
- **The size is implausible as a risk premium.** A 57–80% expected loss for buyers is far beyond any reasonable price for event risk that can be spread across hundreds of independent contracts. It looks like overpaying for lottery tickets, consistent with the favourite-longshot literature on both platforms.

One exception: the politics pool's monthly P&L moved with Bitcoin over 18 months (correlation 0.52), largely because of November 2024, when the election resolved and Bitcoin rallied in the same month.

## What is still unproven

The backtests cannot see order-book queues or depth. The live paper-trading recorder ([recorder/](recorder/)) measures whether longshot offers get lifted and how much flow there is. If they do, at meaningful size, this is the purest candidate for real edge in this work.

## Method notes

- Code: [retail-survey/](retail-survey/) (longshot pools and the correlation checks).
