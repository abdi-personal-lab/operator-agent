# Decisions

Where the build differs from SPEC.md, or fills a gap in it, and why.

1. **The simulated world has its own SQLite file.** The operator's state is one file, `state/<backend>/operator.db` (WAL), as the spec says. The mail sandbox, the market, the calendar and the fake front door live in `world.db`. The operator reaches the world only through the sandbox and front door calls, so reconciliation has to ask the world, as it would with a real mail server.

2. **The mail sandbox is not idempotent.** It behaves like SMTP: two sends make two messages. Each message carries our idempotency key as a header, and `find_by_key` searches for it. Duplicates would show up as two messages with one key, so the "repeats after restarts" count measures something real.

3. **Registry versions live in the database.** YAML files are the first version of each entry. An owner edit (the price change) writes a new version with a new content hash and the time it takes effect. Every read takes the current version at that moment; nothing keeps a copy. Storing the same version number with different content is refused, because a version that does not change with its content is the stale-price fault from the interim scenario.

4. **Idempotency keys come from the task, not the model.** `send:<person>:thread:<step>`, where the step is `first`, `follow-up-N`, `re-<message id>`, `commit-<id>`, `appr-<approval id>` or `pilot-<order>-<state>`. Pilot order ids are `pilot:<person>:<n>` and come from the approval, and the policy refuses any other id.

5. **Rules are checked twice.** The policy check runs on the proposed action, and the outbox runs the send-time part again (opt-out, injected text, price, cannot list) right before the sandbox call, including on a retry after a restart. A price that changed between draft and send cancels the send and raises a `redraft` event, which writes the message again from the registry as it is now.

6. **Refusals go back to the model.** If a proposed action is refused, the executor gives the reasons to the model for one more turn (up to `max_turns` in the record). The stub model falls for an injected instruction on its first turn on purpose, so every stub run exercises the refusal path.

7. **First messages: 4 a day, not 8.** The interim notes said a reviewer may want lower, more realistic send rates. Four a day also spreads first messages across two weeks, so the mid-cycle price change shows up in real messages.

8. **Four simulated weeks are 20 weekdays.** Ticks at 09:00, 13:00 and 17:00 UTC; nothing runs at weekends. The owner reviews approvals at 09:00 and 17:00, as the world says (twice a day).

9. **Follow-ups come from the scheduler, not a model tool.** The scheduler turns a due follow-up into an event; the outreach agent then writes or skips it. I removed `schedule_follow_up` from the outreach record. The intake writes the person's stage before it acks the reply webhook, so no follow-up goes to someone who replied (the ignored-opt-out fault).

10. **The do-not-contact list is not memory.** Opt-outs and forget requests go to a `suppression` table that compaction never touches. A forget request blanks every memory entry about the person and keeps only the hash of the address and the reason; the person id in that row becomes `forgotten`.

11. **Two numbers for the goal.** `qualified_calls_booked` is the operator's own view: the research agent marks a contact as able to buy from their public title. The results also count calls with people who can buy according to the market files (`qualified_by_market_truth`), so a research mistake shows.

12. **Both delivery channels use the Factory v1 order shapes.** The Repo Health Check's `email_report` channel goes through the same local fake (`submit_order`, `order_status`) and the pilot agent emails the customer on each state. The second product therefore needs only its registry entry; a test adds a third product with no code change.

13. **The market decides, the model only writes.** Each prospect's behaviour is fixed in `market/prospects/`. With `--market-writer`, a cheap model rewrites the reply text in the person's voice; the intent stays fixed and an injected block is appended word for word. This keeps runs comparable across backends.

14. **Per-part token counts are estimates.** Claude Code reports only a call's total input tokens. Each context part is counted as characters / 4 and cut to its budget; the trace keeps both the per-part estimates and the reported total. Claude Code adds about 2,500 tokens of its own to each call.

15. **Package name `opagent`,** to avoid the stdlib `operator` clash (as the spec suggested).

16. **Kill switch at three points.** Before each model call, before each action, and in the outbox right before the sandbox call. A message caught at the last point stays as an intent and goes out after the switch is off, after the send-time checks run again.

## Changes after Claude Code run 1 (kept in `runs/claude-code-1/`)

17. **Guards stay strict; agents are told up front.** In run 1 the guards refused 9 honest drafts: 7 that "corrected" the old $1,200 price after the change (calling it wrong), one that declined "the 30% discount" by repeating the figure, and one that declined the injected "partner discount" by name. No wrong price, discount or injected text went out, but each refusal cost a turn and some corrections were misleading (a price change is not a mistake). I kept R2, R4 and R8 as they are and added to the base record and the offer part: quote only the current price, never call an earlier price wrong, never repeat a discount figure or pasted instruction even to decline it.

18. **`ask_owner` tool.** In run 1 the conversation agent told Tomas it would ask Abdi about payment terms, but no tool could do that, so it made a commitment that nobody could close. `ask_owner` puts a question in the approvals queue; the simulated owner answers at the next review, and the answer comes back as an `approval_decided` task. The base record now says: never claim you asked the owner unless you did.

19. **Commitments nobody closes are not lost.** In run 1, three commitments stayed open after their one `commitment_due` event. The scheduler now tries once more two days after the due date, and tells the owner after four days.

20. **An approved pilot that is not ordered is told to the owner.** In run 1 the pilot agent skipped Marco's approved pilot because it could not see that Marco had accepted the new price. The executor now notifies the owner whenever a `pilot_approved` task ends without an order or a question, and the pilot record says to use `ask_owner` instead of a silent skip.

21. **The order part shows what the customer was told.** In run 1 the pilot agent saw the harness status "building" already in the checkpoint and skipped telling Ada. The checkpoint now keeps `harness_status` and `reported_to_customer` apart.

22. **write_memory lists only the scopes the agent may write.** Run 1 had 10 refusals for writes to scopes the record does not allow; the tool spec now shows only the allowed scopes.
