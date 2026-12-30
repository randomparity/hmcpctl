# Testing system capabilities

- Start with the decision the operation must make. Use the real readers and
  operation code. Mock only external I/O and compare the result with independent
  evidence of the target and effect. Avoid assertions about the fixture itself.
- Choose cases that change a decision or its consequences. For example, if the
  saved CPU count differs from the approved count, deletion must not occur.
  Check recovery, forbidden writes and any order that protects the target.
- Let harmless extra reads return the same state. Avoid entire request transcripts
  and matrices of spelling variants. Put parser regressions with the reader that
  owns them, using evidence from that reader or its provider. Do not build
  another parser or runner in the test.
- Review the whole operation and its tests across related changes. Remove
  redundant cases when the same decision and failure are already covered.
