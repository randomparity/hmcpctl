# Served HMC command output limit

The optional MCP tool `hmc_run_command` collects at most 1 MiB (1,048,576
bytes) of stdout and stderr combined. The allowance applies to the SSH payload
before text decoding on success and failure, including stderr that the tool
discards on success. A response exactly at the boundary is allowed. This
fixed allowance lets callers request ordinary inventory while bounding memory
per invocation. Operators can narrow the inventory when the response is too
large. No per-call override is provided.

The handler builds the selected profile and uses the existing bounded SSH
collector. The tool keeps its existing arguments, authorization, result text
and process-error handling for complete responses. Other command consumers
retain their own collection policies. When the aggregate exceeds the allowance,
the collector aborts the connection and reports that command completion is
unknown. The overflow diagnostic names the limit and omits the command and
partial response. Callers must check the outcome before retrying a command
that can change state.

Offline tests dispatch the registered MCP tool through the SSH boundary. They
cover fragmented stdout and stderr, exact combined size and one-byte overflow
on each stream, nonzero exit, and suppressed successful stderr. Tests observe
one remote command and connection abort on overflow. Existing tests cover the
command policy and independently exercise SSH flow control.
