"""agentctl — the Scheduler.

The package that holds the builder, the queue, the Sandbox, the gates and the
command line. It claims a released Task from the queue, runs each Stage's
Worker in a sealed Sandbox, decides every gate mechanically, makes every
commit itself, and opens the Task's one pull request.
"""
