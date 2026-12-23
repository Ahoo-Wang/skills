# Writing a top-level spec

At most a page, at the head of the root rule file: what the project is for and for whom, who may change this text, what
wins in a conflict, what it must withstand, and the few promises that hold under any implementation. A project that
follows another one names that one's premises and says which wins; it does not copy them.

**A promise stays only if** it is true under every sound implementation, will still hold in ten years, and a real case
can be judged by it. A number or a design choice is none of these: it has its own page.

**A new repository** has no cases yet. Ask the owner five things at once: who will use it, what they get, what must never
go wrong, what it will not do, what cannot be taken back once it is out. Write the page without promises and mark it as a
trial. Build the checks for what cannot be taken back on the first day. Promises come when something real has gone wrong,
or when the first user, the first data to keep or the first release makes them binding.

Do these four, in this order, and add no further rounds:

1. **Draft** from what cannot be denied: who loses something, what is lost for good, what a later day will ask. Then
   compare with the present rules, and restate nothing that is already said well.
2. **Hold every sentence against every situation the project supports**: a table of sentences by deployments (one
   machine, several, during an upgrade, no network, full disk, the caller unknown).
3. **One reader who did not write it looks for contradictions** with the present rules and accepted decisions, and for
   everyday work that is right and that the text would forbid. What the text turns into a defect becomes a question to
   the owner before it is settled.
4. **Another reader compares** the wording with what the owner said, sentence by sentence and in the owner's language,
   and checks each stated cost against the code.

Then the owner settles it, once. A sentence changed after that goes through 2 to 4 again, that sentence alone.
