"""Canonical pending reasons for scheduler policy, queue audit and UI."""
import re

RESOURCE_REASONS = frozenset({'Resources', 'Priority', 'None', 'NodeResources'})
# Slurm 25.11 job_scheduler.c uses WAIT_RESOURCES with this state_desc.
# squeue %r keeps spaces, %R adds parentheses; scontrol replaces spaces with _.
_NODE_DESCRIPTION = re.compile(
    r"Nodes required for job are DOWN, DRAINED(?:, REBOOTING)?"
    r" or reserved for jobs in higher priority partitions",
    re.IGNORECASE,
)


def normalize(reason):
    """Only known Slurm descriptions may become eligible scheduling codes."""
    text = str(reason or '').strip()
    if text.startswith('Reason='):
        text = text[7:].strip()
    if text.startswith('(') and text.endswith(')') and text != '(null)':
        text = text[1:-1].strip()
    if _NODE_DESCRIPTION.fullmatch(re.sub(r'[\s_]+', ' ', text)):
        return 'NodeResources'
    return text
