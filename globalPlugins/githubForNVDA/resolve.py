# GitHub for NVDA
# Copyright (C) 2025-2026 Mahadeesh and contributors
# This file is covered by the GNU General Public License, version 2.

"""Resolve the merge conflicts of a pull request without leaving the add-on.

GitHub has no request that does this, so the add-on merges the target branch into the pull request
branch itself: it compares both with their common starting point, asks you about every part that both
changed, and makes one merge commit on the pull request branch. The target branch is not touched."""

import difflib

import addonHandler
import wx

from .core import AccessibleDialog, Result, confirm, gh, open_url, say, show_modal
from .repos import create_blob, q

addonHandler.initTranslation()

FILE_MODES = ("100644", "100755")


class Unsupported(Exception):
	pass


class Failed(Exception):
	pass


# --- merging text -------------------------------------------------------
def merge_lines(base, ours, theirs):
	"""Three way merge. Returns a list of str (merged text) and (ours, theirs) tuples (conflicts)."""
	a, b, c = (t.splitlines(True) for t in (base, ours, theirs))
	hunks = []
	for side, other in enumerate((b, c)):
		for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, other, autojunk=False).get_opcodes():
			if tag != "equal":
				hunks.append((i1, i2, side, other[j1:j2]))
	hunks.sort(key=lambda h: (h[0], h[1]))
	groups = []
	for hunk in hunks:
		# Changes that overlap or touch are decided together.
		if groups and hunk[0] <= groups[-1][1]:
			groups[-1][1] = max(groups[-1][1], hunk[1])
			groups[-1][2].append(hunk)
		else:
			groups.append([hunk[0], hunk[1], [hunk]])

	def version(lo, hi, found):
		out, at = [], lo
		for i1, i2, _side, new in found:
			out += a[at:i1] + new
			at = i2
		return "".join(out + a[at:hi])

	parts, done = [], 0
	for lo, hi, found in groups:
		parts.append("".join(a[done:lo]))
		mine = [h for h in found if h[2] == 0]
		other = [h for h in found if h[2] == 1]
		x, y = version(lo, hi, mine), version(lo, hi, other)
		if not other or x == y:
			parts.append(x)
		elif not mine:
			parts.append(y)
		else:
			parts.append((x, y))
		done = hi
	parts.append("".join(a[done:]))
	return parts


def join_both(ours, theirs):
	if ours and theirs and not ours.endswith("\n"):
		ours += "\n"
	return ours + theirs


# --- reading from GitHub -------------------------------------------------
def _get(url, **kwargs):
	res = gh("GET", url, **kwargs)
	if not res.ok:
		raise Failed(res.message)
	return res.data


def _tree(repo, sha):
	data = _get(f"/repos/{repo}/git/trees/{sha}", params={"recursive": "1"})
	if data.get("truncated"):
		raise Unsupported(_("The repository is too large to resolve here."))
	return {e["path"]: (e["sha"], e["mode"], e["type"]) for e in data["tree"] if e["type"] != "tree"}


def _blob(repo, sha):
	return _get(f"/repos/{repo}/git/blobs/{sha}", accept="application/vnd.github.raw+json", binary=True)


def _text(repo, entry):
	data = _blob(repo, entry[0])
	try:
		if b"\0" in data:
			raise ValueError
		return data.decode("utf-8")
	except ValueError:
		raise Unsupported(_("A conflicting file is not a UTF-8 text file."))


def analyze(full, number):
	"""Worker thread. Works out the merged files and which parts need your decision."""
	pr = _get(f"/repos/{full}/pulls/{number}")
	head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
	if not head_repo:
		raise Unsupported(_("The repository of this pull request no longer exists."))
	branch, target = pr["head"]["ref"], pr["base"]["ref"]
	info = _get(f"/repos/{head_repo}")
	if not (info.get("permissions") or {}).get("push"):
		raise Unsupported(_("You need write access to {name}, where the pull request branch is.").format(name=head_repo))
	ours_sha = pr["head"]["sha"]
	theirs_sha = _get(f"/repos/{full}/git/ref/heads/{q(target, '/')}")["object"]["sha"]
	start_sha = _get(f"/repos/{full}/compare/{theirs_sha}...{ours_sha}")["merge_base_commit"]["sha"]
	start, ours, theirs = _tree(full, start_sha), _tree(head_repo, ours_sha), _tree(full, theirs_sha)
	plan = {
		"repo": head_repo, "source": full, "branch": branch, "target": target,
		"parents": [ours_sha, theirs_sha], "changes": [], "files": [],
	}
	for path in sorted(set(start) | set(ours) | set(theirs)):
		s, o, t = start.get(path), ours.get(path), theirs.get(path)
		if o == t or t == s:
			continue  # the pull request branch already has the right thing
		if o == s:  # only the target branch changed it
			kept = t or o
			plan["changes"].append({"path": path, "mode": kept[1], "type": kept[2], "sha": t[0] if t else None})
			continue
		if not o or not t:
			raise Unsupported(_("{path} was deleted or renamed on one side and changed on the other.").format(path=path))
		if o[1] not in FILE_MODES or t[1] not in FILE_MODES:
			raise Unsupported(_("{path} is a link or a submodule.").format(path=path))
		parts = merge_lines(_text(full, s) if s else "", _text(head_repo, o), _text(full, t))
		# Keep the target branch's file mode if the pull request did not change it.
		mode = t[1] if s and o[1] == s[1] else o[1]
		plan["files"].append({"path": path, "mode": mode, "parts": parts})
	return plan


def commit(plan):
	"""Worker thread. One merge commit on the pull request branch."""
	repo, source = plan["repo"], plan["source"]
	entries = []
	for change in plan["changes"]:
		# A fork may not have the target branch's newer files yet.
		if change["sha"] and change["type"] == "blob" and repo.lower() != source.lower():
			made = create_blob(repo, _blob(source, change["sha"]))
			if not made.ok:
				raise Failed(made.message)
		entries.append(change)
	for item in plan["files"]:
		made = create_blob(repo, "".join(item["parts"]).encode("utf-8"))
		if not made.ok:
			raise Failed(made.message)
		entries.append({"path": item["path"], "mode": item["mode"], "type": "blob", "sha": made.data})
	tree = _get(f"/repos/{repo}/git/commits/{plan['parents'][0]}")["tree"]["sha"]
	if entries:
		res = gh("POST", f"/repos/{repo}/git/trees", body={"base_tree": tree, "tree": entries})
		if not res.ok:
			raise Failed(res.message)
		tree = res.data["sha"]
	res = gh("POST", f"/repos/{repo}/git/commits", body={
		"message": f"Merge branch '{plan['target']}' into {plan['branch']}",
		"tree": tree, "parents": plan["parents"],
	})
	if not res.ok:
		raise Failed(res.message)
	# Not forced: if someone pushed to the branch meanwhile, GitHub refuses and nothing is lost.
	res = gh("PATCH", f"/repos/{repo}/git/refs/heads/{q(plan['branch'], '/')}", body={"sha": res.data["sha"]})
	if not res.ok:
		raise Failed(res.message)


# --- windows --------------------------------------------------------------
class ConflictDialog(AccessibleDialog):
	def __init__(self, parent, title, ours, theirs, target):
		super().__init__(parent, title, (700, 500))
		self.ours, self.theirs = ours, theirs
		self.result = None
		self.crlf = "\r\n" in ours + theirs
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("&Both versions:")), 0, wx.ALL, 6)
		shown = _("Pull request version:\n{ours}\n\nVersion from {target}:\n{theirs}").format(
			ours=ours or _("(these lines were removed)"), theirs=theirs or _("(these lines were removed)"), target=target)
		view = wx.TextCtrl(self, value=shown, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP)
		sizer.Add(view, 1, wx.EXPAND | wx.ALL, 6)
		sizer.Add(wx.StaticText(self, label=_("Or &write the final text here:")), 0, wx.ALL, 6)
		self.edit = wx.TextCtrl(self, value=join_both(ours, theirs), style=wx.TE_MULTILINE | wx.TE_DONTWRAP)
		sizer.Add(self.edit, 1, wx.EXPAND | wx.ALL, 6)
		row = wx.WrapSizer(wx.HORIZONTAL)
		self.add_button(row, _("Keep &pull request version"), lambda e: self.choose(self.ours))
		self.add_button(row, _("Keep &target version"), lambda e: self.choose(self.theirs))
		self.add_button(row, _("Keep b&oth"), lambda e: self.choose(join_both(self.ours, self.theirs)))
		self.add_button(row, _("&Use my text"), lambda e: self.choose(self.written()))
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 6)
		self.layout(sizer, focus=view)

	def written(self):
		text = self.edit.GetValue().replace("\r\n", "\n")
		if text and not text.endswith("\n") and (self.ours + self.theirs).endswith("\n"):
			text += "\n"
		return text.replace("\n", "\r\n") if self.crlf else text

	def choose(self, text):
		self.result = text
		self.EndModal(wx.ID_OK)


def resolve(window, full, number, after):
	"""Start resolving from the pull request window. after() is called when the commit is made."""
	say(_("Checking the conflicts."))

	def attempt(function):
		def work():
			try:
				return Result(200, function(), {})
			except Unsupported as e:
				return Result(-1, str(e), {})
			except Exception as e:
				return Result(-2, str(e), {})
		return work

	def analyzed(res):
		if res.code == -1:
			if confirm(window, res.data + " " + _("Open the conflict page on GitHub instead?"), _("Resolve Conflicts")):
				open_url(f"https://github.com/{full}/pull/{number}/conflicts")
			return
		if res.code != 200:
			say(_("Could not check the conflicts.") + " " + str(res.data or res.message))
			return
		plan = res.data
		total = sum(isinstance(p, tuple) for f in plan["files"] for p in f["parts"])
		count = 0
		for item in plan["files"]:
			for index, part in enumerate(item["parts"]):
				if not isinstance(part, tuple):
					continue
				count += 1
				title = _("Conflict {count} of {total}: {path}").format(count=count, total=total, path=item["path"])
				dialog = ConflictDialog(window, title, part[0], part[1], plan["target"])
				show_modal(dialog)
				if dialog.result is None:
					say(_("Cancelled. Nothing was changed."))
					return
				item["parts"][index] = dialog.result
		text = _("Commit the result to the branch {branch} of {repo}? The pull request is not merged yet.").format(
			branch=plan["branch"], repo=plan["repo"])
		if not confirm(window, text, _("Resolve Conflicts"), default_no=True):
			say(_("Cancelled. Nothing was changed."))
			return
		say(_("Saving."))
		window.run(attempt(lambda: commit(plan)), committed)

	def committed(res):
		if res.code != 200:
			say(_("The conflicts were not resolved.") + " " + str(res.data or res.message))
			return
		say(_("Conflicts resolved. GitHub may take a moment to allow merging."))
		after()

	window.run(attempt(lambda: analyze(full, number)), analyzed)
