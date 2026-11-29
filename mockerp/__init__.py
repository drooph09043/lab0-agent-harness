"""A small mock ERP with an append-only audit log.

Deliberately a separate, durable process from the harness: the crash/resume
demo only means something if the target system outlives the agent.
"""
