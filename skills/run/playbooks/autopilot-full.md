# autopilot-full

1. Split the request into task contracts small enough to verify one at a time.
2. Get approval for each contract before its worker starts.
3. For each contract: implement, run the four gates, run the independent review.
4. Carry only verified results into the next contract; stop the chain on the first BLOCKED task.
5. End at AWAITING_CI with a list of commits, evidence and remaining work. Never merge.

Apply the task contract scope, approval, time limits and evidence rules first. Do not publish, push, merge, delete or write to external systems without explicit approval. Record actual commands and results; stop and report when a prerequisite is missing.
