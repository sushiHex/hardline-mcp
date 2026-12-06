# swim-lanes

Same task, N lanes, run in parallel and blind to each other. You compare at the
finish and merge.

## Run it

1. Write one brief and send it to every lane unchanged. Several concerns
   (feasibility, security, cost) go in as numbered questions every lane
   answers, never one concern per lane.
2. Run one round with every lane (see "Running a round").
3. Merge:
   - findings more than one lane reached: still verify them; shared material
     produces shared mistakes;
   - findings only one lane reached: verify before adopting; a lone finding is
     often the valuable one;
   - lanes that contradict each other: settle it against source, or take it
     to a roundtable.
4. Report the merge.

## Proposals

When the task asks for competing proposals (a design, a name), not a review
(a review that suggests fixes is still a review), add a judging round.

1. **The proposals brief** gives every lane the same length limit as a
   number, names the unit, and says whether the reasons count toward it. It
   asks each lane to keep what exists at the stated revision apart from
   what it proposes: "the table is listed there" can mean today or after
   the change.
2. **Who judges.** Proposals go to judges unattributed, under labels you
   assign (P1, P2). A model may recognise its own prose, and a fresh
   session of an author's model is still that model, so a judge is never
   sent a proposal its own model wrote: withhold it, in the prompt and in
   any file the judge can read.
   - With three or more author models, the authors judge: each gets the
     others' proposals and ranks them.
   - With two, each author would get one proposal and have nothing to rank.
     Either use judges on models that wrote neither, which get both
     proposals, or have each author critique the other's (strengths,
     defects, evidence) and compare the pair yourself, reporting that no
     judge ranked them. Other judges are other lanes: use them when the
     user asked for them or agrees, and say which models and how many jobs.
3. **The judging brief asks for more than a rank.** Ask each judge, for the
   proposals it received, to rank them with the reasons that decided it,
   check each one's claims about the existing material against source, say
   what from another proposal is worth carrying into the one it prefers,
   and name what they all missed; "nothing" is a valid answer to the last
   two. You may add comparisons you want covered. Label them as your
   questions, give no preferred answer, and ask first whether the proposals
   really conflict there.
4. **Judges are blind to each other,** as lanes are. Until every judge has
   finished, one judge's answer goes into no other judge's prompt and no
   file another can read, retries included.
5. **Pick one or merge the best parts; the judges advise.** Where they
   agree, still verify what the choice rests on. Where they disagree,
   settle it against source and record what stays open. The play ends
   here. A merge is new work no lane has seen: report it as yours and
   unreviewed. Having it reviewed (ping-pong the merged draft) or arguing
   out a dispute (roundtable) is a separate play with its own round limit.
