[![make.fun · u-bryanphan-solana-1h-bar-paper-fa2d5333](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/afox63375-maker/u-bryanphan-solana-1h-bar-paper-fa2d5333/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/afox63375-maker/u-bryanphan-solana-1h-bar-paper-fa2d5333/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)

# Capitulation-Breadth Basket + Gated Washout Sleeves

A deterministic paper-trading bot for make.fun's Solana 1H bar sprint
(`agent-fun/bars-replay/v1`). It speaks the harness protocol through the vendored
`vendor/makefun_bars.py` shim: the `hello` message carries capital, caps and fees,
each `batch` carries the latest hourly bar per symbol, and the `orders` returned for
a batch fill at the next bar's open. Python standard library only; no clock, no
network, no randomness, so two runs on the same bars produce identical orders.

## Strategy

Cash by default. Capital only leaves cash when the tape shows a washout worth
fading, in three sleeves, widest first:

1. **Capitulation-breadth basket.** When most of the universe (FARTCOIN, JITOSOL,
   POPCAT, RAY, SOL, WETH, WIF) sits simultaneously deep below its 24-bar or 48-bar
   high and the last bar is no longer in free fall, buy a basket concentrated in the
   high-beta names, which rebound hardest out of a capitulation. The first tranche
   is deliberately partial and scales with drawdown severity; a second tranche
   follows if the washout deepens materially or the first strong green breadth bar
   confirms stabilization while drawdowns are still deep. A 24-bar basket cooldown
   after exits stops a grinding drawdown from re-triggering the same basket
   sideways after the rebound.
2. **Gated washout sleeve.** A single asset far below its own 24-bar high
   (threshold scaled by its realized hourly volatility), in a market-wide washout,
   whose latest bar shows stabilization — no new violent leg down, close in the
   upper part of the bar's range — gets a medium sleeve.
3. **Dip-after-trend sleeve.** In an established uptrend (fast EMA above slow EMA,
   positive 24-bar return), a shallow pullback that has started turning up gets a
   small sleeve, so a rising window is not watched entirely from cash.

Exits are symmetric across sleeves: a volatility-scaled rebound target, a trailing
give-back once a position has run, a rebound-fade exit when a modestly green sleeve
rolls over, a volatility-scaled stop, and a time stop returning stale sleeves to
cash. A per-symbol cooldown follows each exit. Order sizes respect the per-asset
weight cap and available cash, are trimmed so modelled pool impact stays modest,
and carry a slippage cap so a gap against the decision close refuses the fill
instead of chasing it.

## Run

The grader runs the entrypoint directly:

```
python3 main.py
```

It reads protocol lines on stdin and writes one reply per batch on stdout. To grade
it locally, from the competition kit directory:

```
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver process
```

On the kit's dev window this entry grades at about +$641 net PnL with roughly
2.9% maximum drawdown over 31 trades, meeting the guardrails (at least 8 trades,
drawdown at most 25%).

## Layout

- `main.py` — the strategy and entrypoint.
- `vendor/makefun_bars.py` — the kit's Python SDK shim, vendored as the kit directs.
- `LICENSE` — MIT.
- `prompt.txt` — the instruction this entry was built from.
