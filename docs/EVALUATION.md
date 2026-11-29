# Evaluation

Scripts write results, seeds, sample sizes and failures to `evals/results/`.

    export PYTHONPATH=backend
    python -m evals.compare hash     # retrieval quality and leaks
    python -m evals.compare bge      # the same with a real embedding model
    python -m evals.ablate           # remove each protection
    python -m evals.faults 100000 1  # refund fault runs
    python -m evals.kills 40         # kill real processes
    python -m evals.demo             # end to end, needs the app running

**Data.** 10 customers, 60 invoices, 210 documents from seed 7, including malicious emails. Labels come from the
generator, so they are exact but synthetic. 200 questions: 50 dev, 150 held out with different wording.

**What these numbers do not show**
- Nothing here measures a real model's answers. The fake model is a set of rules, so its correctness is not a result.
- The same author wrote the data and the system. Real documents are messier.
- Zero failures is not zero risk. The stated upper bounds hold only for the fault mix that was generated.
- In-process crashes are simulated; only `evals.kills` kills processes, and its sample is small.
- Race counts vary between runs. Latency was measured on a laptop also running other evaluations.
