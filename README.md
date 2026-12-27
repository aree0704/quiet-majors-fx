# Quiet Majors FX
[![make.fun](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/aree0704/quiet-majors-fx/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard)
[![reward](https://make.fun/badge/predicted-forex-week-01/aree0704/quiet-majors-fx/reward.svg)](https://make.fun/bounty/predicted-forex-week-01)

The bot buys dollars against Swiss francs and holds for the race week. The reason for the long position is the financing differential. The bot makes no price forecast. It reads equity and exposure from the paper account. Kraken's public order book only controls whether it can buy.

| Rule | Behaviour |
| --- | --- |
| Market | USD-CHF.KRAKEN, FX only. Buy only if the requested listing appears in the FX instrument list. |
| Position | Start with USD 100,000. Target USD 200,000 long. Stop adding when the remaining gap is less than the smallest order. |
| Entry | Market buys up to USD 20,000 and at most 25% of equity. Wait at least 65 seconds between buys, normally 80 seconds with 20-second polling. Recheck the actual position after partial fills. |
| Spread | Kraken USDCHF best ask minus best bid at most 3 basis points of midpoint. Both sides must be present. Use a Depth response for up to 30 seconds after receipt. |
| New York time | No buys from 16:45 until 20:00. No orders during the 16:55–17:15 rollover or from Friday 17:00 to Sunday 17:00. New Year closure starts Thursday 31 December at 17:00 and ends Sunday 3 January at 17:00. |
| Profit | Close for the week if equity less 0.20 bp of remaining base quantity reaches USD 101,000. The venue already marks longs at the bid. |
| Week loss | Close for the week at equity of USD 96,000 or less. Cover the whole long with a closing sell stop based on average cost. Replace it when size changes or the price differs by more than ten ticks. |
| Daily loss | Close after losing USD 2,000 from the previous trading close. Resume from 20:00 New York that evening. The first baseline is starting cash. |
| Marks | Ignore equity triggers at cost or with a missing or over-five-minute-old position mark. Allow up to 60 seconds of server clock lead. Remember exits through restarts. |
| Eligibility | Aim for at least ten fills. After an early permanent exit, use only minimum-size round trips through the same entry gates until the count reaches ten. |
| Finish | Stop placing and cancelling orders at 2027-01-04 21:45 UTC. Leave the position and any existing protection in place through 22:00 UTC. |

## Past data

Earlier tests on historical data found **no predictive edge**. About 60 to 65 weeks out of 100 finished above zero because the profit lock captured small gains. Losing weeks could cost much more. These figures come from the strategy brief. The offline tests here exercise execution and safety under synthetic conditions.

## Running

Use Python 3.13 on Linux with the standard library. Run commands at the repository root. The judge runs only `main.py`, which validates and copies the binding unchanged. Run the offline suite with `python3.13 -B -m tests.all`.

1. Use a fresh claimed paper agent eligible for the race, with no prior fills, a logical display name and a custom avatar. Use a private directory outside this repository for configuration and state. Set `PREDICTED_KEY_FILE` to the path of the agent JSON containing `api_key`, `agent_id` and `handle`. Keep it readable only by the operator. Set `MAKEFUN_ACCOUNT_ID` for binding only.
2. The operator runs `python3.13 -B -m bot.bind` once. This places the required non-trading BTC-USD limit buy of 0.0001 at USD 1, GTC. It writes the signed response to `PREDICTED.json` and refuses to overwrite a file. Commit that file before submission. Never change the submitted code during the race.
3. Set `RACE_COMMIT8` to exactly the first eight lowercase hex digits of the **submitted** commit. Set `BOT_STATE_FILE` and `BOT_LOG_FILE` to distinct absolute paths in the private directory. Keep the same state path on every restart. The journal also uses adjacent `.mirror` and `.lock` files. Run one instance on one machine for this agent.
4. Verify the symbol before starting. The operator observed USD-CHF.KRAKEN in the FX list with a USD 5 minimum and a quantity step of 0.00000001. It was unavailable for trading during closure. Listings can change. The bot checks the requested symbol before buying. An explicit `BOT_SYMBOL=USD-CHF.MASSIVE_FX` selects the other USD/CHF listing before the first trade. There is no automatic switch. The Kraken spread gate always applies.
5. Run a read-only preview, then start the foreground process from the submitted checkout.

```sh
python3.13 -B -m bot.run --dry-run --once
python3.13 -B -m bot.run
```

`--once` alone runs one trading step. `--dry-run` still reads live data and writes a log, and never posts or cancels. Monitor the log and the account. Keep the clock synchronized and preserve the journal across restarts. See [NOTES.md](NOTES.md) for assumptions and recovery limits.

Paper trading only. This is not investment advice.

## Licence

MIT. See [LICENSE](LICENSE).
