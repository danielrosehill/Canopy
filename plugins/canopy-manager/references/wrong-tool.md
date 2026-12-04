# Connected, but it used the wrong tool

Shared by `debug-claude-code`, `debug-claude-ai` and `debug-chatgpt`. Use it when the client reached Canopy and
called a tool, yet the result went somewhere the user did not mean: a label printed on another site's printer, a
record created in the wrong inventory, a message from the wrong account. The connection is fine. The choice was
wrong, and the error the agent reports ("No route to host", "printer offline", "not found") is about the wrong
target, so it sends everyone after the wrong fault.

## 1. Name the tool it called, in full

From the transcript, write down the exact tool name (`<server>__<tool>`, or the `name` passed to `call_tool`) and
its arguments. Compare with the tool the user meant. A wrong server prefix is the usual finding: two instances of
the same app (one per site, one per account) expose tools with the same names and the same first sentence.

Check the target before believing the error. A "printer unreachable" from the wrong printer's bridge says nothing
about the printer the user is standing next to; ask which device they meant before debugging the network.

## 2. Why it picked that one

Read both tools' records (`catalogue__read tool:<name>` for each) side by side. Common causes:

| Cause | Sign | Fix |
| --- | --- | --- |
| Look-alike descriptions | Same name, same first sentence, nothing says which site or account | Each server's descriptions name what they cover ("the inventory for the second home"), in the server's own tool text or the catalogue's server description |
| One has a richer schema | The wrong one advertises a parameter the task needs (batch mode, a filter) and the right one hides it behind a help tool | Expose the same parameters on both, or list them in the description |
| Search ranks the wrong server first | `catalogue__search "<the task in the user's words>"` returns it above the right one | Improve the right tool's description, or scope the profile (`spaces.json`) so this client cannot see the other server |
| Records are routed by data | The tool sends work wherever the record lives ("prints on the printer in that record's property") | The record was created in the wrong place: fix the record, not the printer |

## 3. Clean up what the wrong call did

List what the wrong tool changed (records created, jobs queued, messages sent). Undo what can be undone in the
least destructive way the app offers (trash, archive, mark as an accidental entry), and tell the user what was
left. Check a write landed: some bulk endpoints report success for a field they ignored, so read the record back.

## 4. Redo the task on the right tool

Dry-run first when the tool has one, confirm the plan names the right target, then run it.

## 5. Record it

Which two tools were confused, the cause from the table, and the fix. If the fix belongs in the app behind the
tool (its descriptions or schema), say so: renaming in the catalogue only helps clients that search.
