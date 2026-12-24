"""Operator choices for queued pool jobs: which go first, and which worker they should use.

A choice applies to a profile (GitHub account), a repository, a branch (shown as its pull request) or one job.
The most specific choice wins. Choices for a profile, repository or branch stay until they are undone, so later jobs
inherit them. They only change the order and placement of new runners. Running jobs are never interrupted, and worker
admission, allow-lists, labels, slots and headroom still apply.

GitHub assigns a queued job to any runner of the repository whose labels include the job's. A job that asks for its own
label (`cipool-job-<run ID>-<attempt>-<job>-<matrix index>`, see maint.EXACT_CONTRACT) can only be taken by the runner started for it.
"""
import re

SCOPES = ("owner", "repo", "branch", "job")
RANK = {"owner": 1, "repo": 2, "branch": 3, "job": 4}
MODES = ("any", "prefer", "only")
EXACT_LABEL = re.compile(r"cipool-job-([0-9]{1,20})-[a-z0-9_-]{1,140}")


def exact_label(labels, run_id):
    """The job's own label, or None. A label naming another run is not this job's, so it stays an unmet requirement."""
    for label in sorted(labels):
        match = EXACT_LABEL.fullmatch(label)
        if match and run_id is not None and int(match.group(1)) == run_id:
            return label
    return None


def own_label_only(labels):
    """Whether a job asks for nothing but one label of its own (the own-label contract, maint.OWN_CONTRACT)."""
    labels = list(labels or [])
    return len(labels) == 1 and isinstance(labels[0], str) and EXACT_LABEL.fullmatch(labels[0].lower()) is not None


def load(db):
    return {(r["scope"], r["target"], r["branch"]): r for r in db.q("SELECT * FROM queue_rules")}


def resolve(job, rules):
    """Add boost (0 to 4), boost_scope and placement to a job row that has id, repo, owner, head_branch, prioritized."""
    keys = [("job", str(job["id"]), "")]
    if job["head_branch"]:
        keys.append(("branch", job["repo"], job["head_branch"]))
    keys += [("repo", job["repo"], ""), ("owner", job["owner"], "")]
    found = [rules[key] for key in keys if key in rules]
    # A job's own boost is time-limited and lives on the job row.
    scope = "job" if job["prioritized"] else next((r["scope"] for r in found if r["prioritized"]), "")
    job["boost_scope"], job["boost"] = scope, RANK.get(scope, 0)
    job["placement"] = next(({"machine": r["machine"], "mode": r["machine_mode"], "scope": r["scope"]}
                             for r in found if r["machine"]), None)
    return job


def order(job):
    return -job["boost"], -(job["priority"] or 0), job["created_at"] or 0, job["id"]
