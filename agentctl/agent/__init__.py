"""agentctl/agent/ — the agent loop that runs in the builder.

The loop calls the Workers' model endpoint with the builder's own
credential, executes each tool call in a Sandbox, and records every
request, response and tool call. The endpoint, its key and the
transcript never enter the Sandbox.
"""