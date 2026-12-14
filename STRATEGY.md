# Strategy

Fresh pump.fun curves are mostly launch bundles that get dumped within
seconds, so the bot ignores a curve until it is mature, then watches a short
rolling tape of its recorded trades. It buys only when real SOL is flowing
in from many distinct wallets while the price rises moderately and sits near
its window high - broad, persistent demand rather than one wallet painting
the tape. The first buy is deliberately small; size is added only into
continued strength (price above the last buy, inflow still positive, position
not under water), so false starts cost little and the rare runner gets size.
Every position exits whole on the first of take profit, stop loss, a
trailing stop from its best estimated close value, a flow reversal, or a
time limit. At most four momentum positions are open at once, total exposure
is capped, and a cash reserve is always kept.

Separately, paced guardrail probes keep the run valid: one 0.012 SOL round
trip on a liquid curve every ten minutes of block time, until 24 distinct
coins have a completed round trip (the guardrail needs at least 20 coins at
0.01 SOL or more, and drawdown under 50%). Probes sell as soon as the buy
lands; in a probes-only simulation they cost about 0.014 SOL over the whole
dev window.

This repository is the lower-bleed variant. Parameters: age >= 600 slots; window 40 slots; net inflow >= 4 SOL from >= 12 distinct buyers (>= 6 buys, top buyer <= 45% of buy flow, newer-half net >= 1.0 SOL); price up 4%-120% over the window and within 4% of its high; real reserve 3-45 SOL; initial buy 0.04 SOL, adds of 0.12 SOL only while close value is at or above cost, up to 0.8 SOL per position; exits are take profit +30%, stop loss -15%, trailing stop 25% from peak after +8%, flow fade at -0.5 SOL window net, max hold 300 slots; one entry per mint; buy slippage cap 900 bps, sells wide open. The two
Pump.fun entries share the same code structure with different parameters, so
their outcomes are not perfectly correlated.

Local simulation (our own replay harness over the kit dev dataset, modelling
2-slot latency, bonding-curve reserves offset by our own fills, protocol and
creator fees, tx fees, slippage and caps; an approximation of the grader,
not the grader itself): dev dataset (128,058 events, 63,369 slot batches, 24h window): net PnL -0.364 SOL with the seeded failed-tx draw (seed 42), -0.369 SOL with failed transactions disabled, -0.363 SOL with seed 7; 148-153 fills, 58-59 distinct mints, 58-59 round-trip mints, max drawdown about 4.2%. Split into four consecutive quarters it lost -0.07, -0.14, -0.07 and -0.14 SOL, so the bleed is steadier and smaller than the Dec 13 variant, with a correspondingly smaller tail.

Honest caveat: across parameter neighbourhoods and sub-periods the momentum
signal's expectancy after fees looks negative; the bot's chance of a paid
place rests on catching a runner in the final 6-hour window while keeping
the bleed and drawdown small enough to stay guardrail-valid and above zero
if it does.
