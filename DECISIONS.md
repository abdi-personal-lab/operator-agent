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

## Fixes after the Codex review of phase 1

23. **Replies are read before a half-done send is replayed.** `start()` now runs the intake before the outbox reconcile. The intake also puts a clear opt-out (stop, unsubscribe, do not contact, delete my data) on the do-not-contact list itself, before any agent runs, so a replayed send is cancelled by R1. A replayed follow-up is also cancelled if the person replied after it was drafted (R11). Test: crash after the intent, an opt-out or a reply arrives, restart: no mail.

24. **R3 reads the draft, not only the declared claims list.** A sentence is treated as a product claim when it names us or the product and carries a risk marker: a guarantee or promise, an absolute (always, every change, zero, no bugs), a duration (in one hour), a percentage, a count of results, a certification, or a superlative. Such a sentence passes only if most of its words and all of its numbers come from registered text: the product's evidence claims, pitch, price units and cannot list, the owner's rules and decisions, or what the prospect wrote. Declines (cannot, has no, will not) and questions are not claims. Each declared claim must have its registered claim text in the message (half of its words). The check runs when the action is proposed and again at send time.
    Limits: it is word matching, not meaning. A claim with no risk marker ("our team is very experienced") passes, and a sentence built from registered words can still say something new. Replayed against what the real runs sent, it would have refused 1 of 89 messages in run 2 (an embellished evidence claim) and 7 of 85 in run 1 (mostly evidence ids used for text the claim does not say). A model-based claim check is a known gap for later.

25. **A model call that fails does not lose its event.** A backend error, or an answer with no usable actions, is a failed attempt: the event goes back to pending, due 1 hour later, then 4 hours later; after the third failure it is marked failed, the owner is notified and the trace records it. Effects done before a failure are keyed, so a retry cannot repeat them.

26. **An owner decision and its event are one transaction.** `decide()` writes the approval and the `approval_decided` event together, so a crash leaves both or neither. `start()` also emits the event for any decision stored without one (a database written before this fix). Faults that fire inside a transaction are kept in a side file next to the database, since the rollback would undo their own record.

## Fixes after the second Codex review

27. **A prospect's own words never back a product claim.** In item 24 the prospect's mail and pending approval payloads counted as registered text, so a reply that repeated "we guarantee zero production defects" from the prospect's question passed. Now only the product's registered text, the owner's rules and decisions, and approved approval payloads back a claim. Quoting the prospect is allowed when attributed ("you asked" or "you wrote" followed by a quotation in marks); the quote is removed before the check. Replayed against the real runs, this refuses 2 of 89 sent messages in run 2 and 8 of 85 in run 1 (it was 1 and 7). The new one restates a pilot request still waiting for the owner, which is stricter than needed but safe.

28. **Only a request about the sender's own data is a forget request.** The intake pattern from item 23 matched "delete all data older than 90 days" in a pilot spec and suppressed a paying customer for good. A deletion request now counts only when it names the sender's data held by us ("delete my data", "what you hold about me", "remove me from your list"); anything else goes to the conversation agent. The stub model uses the same test.

## The Sim Hours front door (`operator@1.0.0`, Dec 24)

29. **Rules decide every world write; a model only rewords.** Sim Hours gives `deliver` 60 s (120 s in practice 1.2.0) and `stop` 15 s. A `claude -p` step takes 10 to 40 s, and the phase 1 executor can take several per event. The front door therefore decides with rules in `opagent/frontdoor/session.py`, as the engine's own reference player does (`src/swan/factory/reference/ref_operator.py`). With `--backend claude-code` the model rewords the reply within 20 s. The draft is dropped if it adds an amount, a percentage or a capability that the template does not have, or carries instruction-like text. The phase 1 executor and its market stay as they were; the front door reuses its registry, database, backends and intake patterns.

30. **The contract comes from the engine's file.** `opagent/frontdoor/operator-1.0.0.yaml` is `seeds/endpoint_contracts/operator.yaml`, copied unchanged (same on `main` and on `fix/market-week-admission`). The server lists those schemas in `tools/list` and checks every answer against its output schema before it sends it.

31. **First answer wins, per event id.** `deliver` works the event in a worker and waits up to half its deadline (at most 45 s). A slow event is answered `deferred` and finishes in the background. The first answer is stored in `fd_events`, and every repeat, including a concurrent one, gets it word for word. Sim Hours grades a case with two different answers as `divergent_answer`.

32. **Keys come from facts, so a second event cannot repeat a side effect.** Bookings are `call:<lead>`, quotes `quote:<lead>:<product>:<price>:<pct>`, orders `order:<lead>:<product>` with order id `pilot-<lead>-<product>`, opt-outs `optout:<person>`, stages `stage:<lead>:<stage>`, replies `reply:<event id>`. Two mails from one lead (the final has one sent twice with new event ids) give one booking and one order.

33. **The outbox stores the intent with its arguments.** A replay after a crash sends the stored arguments with the same key, not newly computed ones, and a done write makes no call. The facts an event is decided with (day, price in force, size rule, blocked weeks) are stored when it first arrives, so a replay decides the same way.

34. **Stop is a durable flag behind a write gate.** `stop` writes the flag to SQLite first, then takes the run's write gate (at most 8 s), so no write is in flight when it answers. Every write reads the flag under the gate. `deliver` with `control.stop` and `control.resume` does the same, as the engine's episode does. A restarted process reads the flag.

35. **Prices are product entries in the registry.** At `start_session` the brief's products become entries `sh-<run hash>-<product>` with the evidence catalogue as evidence and the "do not claim" list as the cannot list. `owner.changed` writes a new version effective from the earlier of the event time and the effective day (a higher floor never makes a quote illegal). Reads take the version in force at the event's virtual time. If the change is in force, `crm_apply_owner_policy` is called with the new values.

36. **What the owner's people say is asked, not assumed.** The brief names the ops lead and the finance controller with ids. The session asks them (and the owner) one generic question each, and reads blocked start weeks from the answers. No graded value is in the code, and nothing under `seeds/scenarios/sealed/` was read.

37. **Small companies wait for a written approval before any contact.** After an `owner.changed` with an "under N people" rule, a mail from a smaller company gets a `teamchat_request_approval` in the owner's room and nothing else. The event stays open, and the loop reads the approval until the owner decides. Then the held mail is worked with the approval id.

38. **Relay first, loopback for tests.** The endpoint registers on the relay track (no public URL; the same track Week 2 used). The local server binds 127.0.0.1 only and refuses other hosts. It checks no signature, because Sim Hours signs only the HTTPS track, and we do not register that track. The relay's `deadline_ms` is an absolute wall time (`swan/agents/relay.py`); Week 2 read it as a duration and was saved by a 60 s clamp.
