# GitHub for NVDA
# Copyright (C) 2025-2026 Mahadeesh and contributors
# This file is covered by the GNU General Public License, version 2.

"""Delete one commit from a branch, or clear the whole history of a branch."""

import time

import addonHandler

from .core import Result, confirm, gh, say
from .repos import q
from .resolve import Failed, Unsupported, _get, _tree

addonHandler.initTranslation()

MAX_NEWER = 30


def _send(method, url, body):
	res = gh(method, url, body=body)
	if not res.ok:
		raise Failed(res.message)
	return res.data


def _branch(full, ref):
	info = _get(f"/repos/{full}")
	if not (info.get("permissions") or {}).get("push"):
		raise Unsupported(_("You need write access to change the history of this repository."))
	name = ref or info["default_branch"]
	head = gh("GET", f"/repos/{full}/git/ref/heads/{q(name, '/')}")
	if not head.ok:
		raise Unsupported(_("History can only be changed while you are on a branch."))
	return name, head.data["object"]["sha"]


def _diff(old, new):
	return {path for path in set(old) | set(new) if old.get(path) != new.get(path)}


def _move(full, branch, expected, new):
	if _get(f"/repos/{full}/git/ref/heads/{q(branch, '/')}")["object"]["sha"] != expected:
		raise Failed(_("The branch changed while working. Nothing was done. Try again."))
	_send("PATCH", f"/repos/{full}/git/refs/heads/{q(branch, '/')}", {"sha": new, "force": True})


def plan_delete(full, ref, sha):
	"""Works out the newer commits without the deleted one. Changes nothing yet."""
	branch, head = _branch(full, ref)
	listed = {c["sha"]: c for c in _get(f"/repos/{full}/commits", params={"sha": head, "per_page": 100})}
	chain, at = [], head
	while True:
		item = listed.get(at)
		if item is None or len(chain) > MAX_NEWER:
			raise Unsupported(_("Only one of the last {count} commits of the branch can be deleted.").format(count=MAX_NEWER))
		if len(item["parents"]) != 1:
			raise Unsupported(_("A merge commit, or the first commit, is in the way, so this commit cannot be deleted."))
		chain.append(item)
		if at == sha:
			break
		at = item["parents"][0]["sha"]
	base = chain[-1]["parents"][0]["sha"]
	before = _tree(full, base)
	previous = _tree(full, sha)
	changed = _diff(before, previous)
	newer = list(reversed(chain[:-1]))
	for commit in newer:
		tree = _tree(full, commit["sha"])
		clash = changed & _diff(previous, tree)
		if clash:
			raise Unsupported(_("A newer commit also changed {path}, so this commit cannot be deleted safely.").format(
				path=sorted(clash)[0]))
		previous = tree
	return {"branch": branch, "head": head, "base": base, "newer": newer, "before": before, "changed": changed}


def apply_delete(full, plan):
	parent = plan["base"]
	for commit in plan["newer"]:
		tree = commit["commit"]["tree"]["sha"]
		entries = []
		for path in sorted(plan["changed"]):
			old = plan["before"].get(path)
			entries.append({
				"path": path, "sha": old[0] if old else None,
				"mode": old[1] if old else "100644", "type": old[2] if old else "blob",
			})
		if entries:
			tree = _send("POST", f"/repos/{full}/git/trees", {"base_tree": tree, "tree": entries})["sha"]
		parent = _send("POST", f"/repos/{full}/git/commits", {
			"message": commit["commit"]["message"], "tree": tree, "parents": [parent],
			"author": commit["commit"]["author"],
		})["sha"]
	_move(full, plan["branch"], plan["head"], parent)


def apply_clear(full, plan):
	tree = _get(f"/repos/{full}/git/commits/{plan['head']}")["tree"]["sha"]
	new = _send("POST", f"/repos/{full}/git/commits", {"message": "Initial commit", "tree": tree, "parents": []})["sha"]
	_move(full, plan["branch"], plan["head"], new)


def _run(window, function, after):
	def work():
		try:
			return Result(200, function(), {})
		except Exception as e:
			return Result(-1, str(e), {})

	def done(res):
		if res.code == 200:
			after(res.data)
		else:
			say(_("History was not changed.") + " " + str(res.data or res.message))

	window.run(work, done)


def _ask_and_apply(window, full, plan, question, title, apply):
	if not confirm(window, question, title, warning=True, default_no=True):
		say(_("Cancelled. Nothing was changed."))
		return
	backup = confirm(window, _("Keep a backup branch with the old history? Choose No only if the old commits must not stay on any branch."), title)

	def work():
		if backup:
			name = f"backup-{int(time.time())}"
			_send("POST", f"/repos/{full}/git/refs", {"ref": f"refs/heads/{name}", "sha": plan["head"]})
		apply(full, plan)

	def finished(_data):
		say(_("History changed."))
		window.reload()

	say(_("Working..."))
	_run(window, work, finished)


def delete_commit(window, full, ref, commit):
	say(_("Checking."))
	subject = commit["commit"]["message"].split("\n")[0]
	_run(window, lambda: plan_delete(full, ref, commit["sha"]), lambda plan: _ask_and_apply(
		window, full, plan,
		_("Delete the commit '{subject}' and its changes from branch {branch}? This rewrites history, also in every file and folder it changed.").format(
			subject=subject, branch=plan["branch"]),
		_("Delete From History"), apply_delete,
	))


def clear_history(window, full, ref):
	say(_("Checking."))

	def plan():
		branch, head = _branch(full, ref)
		return {"branch": branch, "head": head}

	_run(window, plan, lambda found: _ask_and_apply(
		window, full, found,
		_("Clear the whole history of branch {branch}, for every file and folder? The files stay as they are now, in one new commit. This rewrites history.").format(
			branch=found["branch"]),
		_("Clear All History"), apply_clear,
	))
