# Served HMC command output limit

The optional MCP tool `hmc_run_command` collects at most 1 MiB (1,048,576
bytes) of stdout and stderr combined. The allowance applies to the SSH payload
before text decoding on success and failure, including stderr that the tool
discards on success. A response exactly at the boundary is allowed. This
fixed allowance matches the existing ST63 SSH read budget. The 62 checked-in
CLI captures in `tests/fixtures/live/cli-*.json` on the issue base include up
to 6,426 combined UTF-8 output bytes (the slot inventory). The optical storage
reader already uses a narrower 64 KiB limit. These captures establish scale for
the choice, while the allowance gives larger inventories room to grow. Operators can narrow the inventory when the response is too
large. No per-call override is provided.

The handler builds the selected profile and uses the existing bounded SSH
collector. The tool keeps its existing arguments, authorization, result text
and process-error handling for complete responses. Other command consumers
retain their own collection policies. When the aggregate exceeds the allowance,
the collector aborts the connection and reports that command completion is
unknown. The overflow diagnostic names the limit and omits the command and
partial response. Remove the command interpolation from the shared collector's
overflow error itself so all bounded consumers receive this safe diagnostic.
Preserve the first observed overflow, invalid UTF-8, or missing exit status
through reader cleanup, disconnect and command deadline handling. Each yields
a command-free incomplete-response diagnostic. A new external cancellation
request takes precedence, including when it races a reader's failure.
Completed nonzero exits retain their existing handler.
Callers must check the outcome before retrying a command
that can change state.

Offline tests dispatch the registered MCP tool through the SSH boundary. They
cover fragmented stdout and stderr, exact combined size and one-byte overflow
on each stream, nonzero exit, and suppressed successful stderr. Tests observe
one remote command and connection abort on overflow. Existing tests cover the
command policy and independently exercise SSH flow control.
