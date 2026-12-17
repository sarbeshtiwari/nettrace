"""Ground-truth evaluation of investigations.

Every incident the simulator produces carries a ``truth.json`` that no agent can read, which
is what makes an investigation gradeable at all. This package is the only code that opens it.

Grading is deterministic Python. Nothing here asks a model whether an answer is right: a judge
model's mistakes correlate with the system's - both misread the same ambiguous evidence - and
a score that moves when the judge is upgraded cannot be used to detect a regression in the
thing being judged. Comparing a label to a label is boring, reproducible, and free.

Two groups of measurements, because they answer different questions:

* **Did it reach the right answer?** Root-cause label, root entity, whether the truth appears
  anywhere in the top three, and - separately - whether it abstained. Abstaining on a real
  fault and concluding the wrong cause are both failures, but one is safe and one is not, so
  they are never summed into a single accuracy figure.
* **Was the answer derivable from the context it built?** Entity coverage, context precision,
  whether the true root entity had any evidence at all, citation integrity. A run that
  concluded correctly from a context that never contained the root entity got lucky, and a
  run that failed with a complete context failed at reasoning rather than at collection. One
  accuracy number cannot distinguish those; this is the "context quality" the milestone is
  named for.

No number produced here is written down anywhere until a real run produces it.
"""

from __future__ import annotations
