import addonHandler
import base64
import difflib
import html
import io
import json
import mimetypes
import os
import re
import time
import tones
import ui
import wx
import zipfile

from collections import namedtuple
from logHandler import log
from urllib.parse import quote
from .core import (
	AccessibleDialog,
	apply_access_keys,
	ask_choice,
	ask_commit_message,
	ask_form,
	ask_yes_no,
	clean_branch_name,
	config_dir,
	confirm,
	confirm_typed,
	copy_to_clipboard,
	decode_text,
	downloads_dir,
	encode_text,
	escape_label,
	format_date,
	format_size,
	get_pref,
	gh,
	gh_paged,
	has_token,
	inform,
	items_per_page,
	local_fetch,
	open_url,
	PAD,
	PagedListDialog,
	parse_github_link,
	prompt_text,
	Result,
	run_async,
	run_parallel,
	run_with_progress,
	ProgressVoice,
	safe_filename,
	say,
	show_modal,
	split_names,
	TextViewDialog,
	truncate,
	unique_path,
	ask_multi_choice,
	current_login,
	FilteredPager,
	format_datetime,
	login_problem,
	make_label,
	tail,
)


addonHandler.initTranslation()

from .core import _, _retranslators


FileContext = namedtuple("FileContext", "full ref can_write")


def q(text, safe=""):
	return quote(str(text), safe=safe)


def content_url(full, path):
	return f"/repos/{full}/contents/{q(path, '/')}" if path else f"/repos/{full}/contents"


def access_level(repo):
	perms = repo.get("permissions") or {}
	if perms.get("admin"):
		return "admin"
	if perms.get("maintain"):
		return "maintain"
	if perms.get("push"):
		return "write"
	if perms.get("triage"):
		return "triage"
	return "read"


def permissions(repo):
	level = access_level(repo)
	can_admin = level == "admin"
	can_write = level in ("admin", "maintain", "write") and not repo.get("archived")
	return can_write, can_admin


def commit_file(full, path, ref, message, data_bytes, sha=None, retries=2):
	body = {"message": message, "content": base64.b64encode(data_bytes).decode("ascii")}
	if ref:
		body["branch"] = ref
	if sha:
		body["sha"] = sha
	result = Result(0, "", {})
	for attempt in range(retries + 1):
		result = gh("PUT", content_url(full, path), body=body)
		if result.code == 409 and attempt < retries:
			time.sleep(1.0 + attempt)
			continue
		break
	return result


def delete_file(full, path, ref, message, sha):
	body = {"message": message, "sha": sha}
	if ref:
		body["branch"] = ref
	return gh("DELETE", content_url(full, path), body=body)


def find_sha(full, path, ref):
	res = gh("GET", content_url(full, path), params={"ref": ref} if ref else None)
	if res.ok and isinstance(res.data, dict) and res.data.get("type") == "file":
		return True, res.data.get("sha"), False
	if res.ok and isinstance(res.data, list):
		return False, None, True
	return False, None, False


def list_branches(full):
	return gh_paged(f"/repos/{full}/branches", max_items=1000)


def fetch_tree(full, ref):
	return gh("GET", f"/repos/{full}/git/trees/{q(ref, '/')}", params={"recursive": "1"}, timeout=60)


def resolve_ref_path(full, segments):
	segments = [s for s in segments if s]
	for cut in range(1, min(len(segments), 4) + 1):
		branch = "/".join(segments[:cut])
		path = "/".join(segments[cut:])
		res = gh("GET", content_url(full, path), params={"ref": branch})
		if res.ok:
			return branch, path, res.data
	return None


def create_blob(full, data_bytes, on_sent=None):
	if data_bytes:
		body = {"content": base64.b64encode(data_bytes).decode("ascii"), "encoding": "base64"}
	else:
		body = {"content": "", "encoding": "utf-8"}
	res = gh("POST", f"/repos/{full}/git/blobs", body=body, timeout=120, retries=1, on_sent=on_sent)
	if res.ok and isinstance(res.data, dict):
		return Result(res.code, res.data.get("sha"), res.headers)
	return res


def tree_items(full, ref, path):
	res = fetch_tree(full, ref)
	if not res.ok or not isinstance(res.data, dict):
		return res
	if res.data.get("truncated"):
		return Result(-2, _("This repository is too large for GitHub to list in one request, so this cannot be done here."), {})
	prefix = path.strip("/")
	items = [
		e for e in res.data.get("tree", [])
		if e.get("type") in ("blob", "commit") and (e["path"] == prefix or e["path"].startswith(prefix + "/"))
	]
	return Result(200, items, res.headers)


def commit_tree(full, ref, message, entries, retries=2):
	result = Result(0, "", {})
	for attempt in range(retries + 1):
		branch = gh("GET", f"/repos/{full}/branches/{q(ref, '/')}")
		if not branch.ok:
			return branch
		head = branch.data["commit"]["sha"]
		base_tree = branch.data["commit"]["commit"]["tree"]["sha"]
		tree = gh("POST", f"/repos/{full}/git/trees", body={"base_tree": base_tree, "tree": entries}, timeout=120)
		if not tree.ok:
			return tree
		commit = gh(
			"POST", f"/repos/{full}/git/commits",
			body={"message": message, "tree": tree.data["sha"], "parents": [head]},
		)
		if not commit.ok:
			return commit
		result = gh("PATCH", f"/repos/{full}/git/refs/heads/{q(ref, '/')}", body={"sha": commit.data["sha"]})
		if result.code in (409, 422) and attempt < retries:
			time.sleep(1.0 + attempt)
			continue
		break
	return result


def download_file(url, name, accept=None, params=None, done=None):

	def work():
		res = gh("GET", url, params=params, accept=accept, stream=True, timeout=60)
		if not res.ok:
			return res
		response = res.data
		destination = unique_path(downloads_dir(), safe_filename(name))
		try:
			total = int(response.headers.get("Content-Length") or 0)
		except ValueError:
			total = 0
		received, last_note = 0, 0.0
		voice = ProgressVoice()
		ok = False
		try:
			with open(destination, "wb") as f:
				for chunk in response.iter_content(65536):
					f.write(chunk)
					received += len(chunk)
					if total:
						voice.set(received * 100 // total)
					elif time.time() - last_note >= 1:
						last_note = time.time()
						if get_pref("uploadProgressBeep"):
							tones.beep(600, 30)
						say(_("{size} downloaded").format(size=format_size(received)))
			ok = True
		except Exception as e:
			return Result(-2, _("The file could not be saved: {error}").format(error=e), {})
		finally:
			response.close()
			voice.finish(ok and bool(total))
			voice.wait()
		return Result(200, destination, {})

	def finished(res):
		if res.ok:
			say(_("Download complete. Saved to {path}").format(path=res.data))
		else:
			say(_("Download failed.") + " " + res.message)
		if done:
			done(res)

	say(_("Downloading {name}").format(name=name))
	run_async(work, finished)


def _bookmarks_path():
	return os.path.join(config_dir(), "bookmarks.json")


def get_bookmarks():
	try:
		with open(_bookmarks_path(), "r", encoding="utf-8") as f:
			data = json.load(f)
		return [x for x in data if isinstance(x, str)] if isinstance(data, list) else []
	except FileNotFoundError:
		return []
	except Exception:
		log.debugWarning("GitHub for NVDA: could not read bookmarks", exc_info=True)
		return []


def _save_bookmarks(items):
	try:
		temporary = _bookmarks_path() + ".tmp"
		with open(temporary, "w", encoding="utf-8") as f:
			json.dump(items, f, indent=1)
		os.replace(temporary, _bookmarks_path())
		return True
	except OSError as e:
		log.error("GitHub for NVDA: could not save bookmarks", exc_info=True)
		ui.message(_("Could not save bookmarks: {reason}").format(reason=e.strerror or e))
		return False


def is_bookmarked(full_name):
	return full_name.lower() in [b.lower() for b in get_bookmarks()]


def toggle_bookmark(full_name):
	items = get_bookmarks()
	lowered = [b.lower() for b in items]
	if full_name.lower() in lowered:
		items.pop(lowered.index(full_name.lower()))
		_save_bookmarks(items)
		return False
	items.append(full_name)
	_save_bookmarks(items)
	return True


def rename_bookmark(old_name, new_name):
	items = get_bookmarks()
	changed = False
	for index, name in enumerate(items):
		if name.lower() == old_name.lower():
			items[index] = new_name
			changed = True
	if changed:
		_save_bookmarks(items)


def remove_bookmark(full_name):
	items = [b for b in get_bookmarks() if b.lower() != full_name.lower()]
	_save_bookmarks(items)


def show_bookmarks(parent):
	pass

	def fetch(page, selections):
		return local_fetch(sorted(get_bookmarks(), key=str.lower))(page, selections)

	def remove_action(dlg, name):
		toggle_bookmark(name)
		ui.message(_("Removed {name}").format(name=name))
		dlg.reload()

	actions = [
		(_("&Open"), lambda d, n: open_repo(d, n)),
		(_("&Remove Bookmark"), remove_action),
		(_("Open in &Browser"), lambda d, n: open_url(f"https://github.com/{n}")),
	]
	show_modal(PagedListDialog(
		parent, _("Bookmarked Repositories"), fetch, lambda n: n, actions,
		empty=_("You have no bookmarks. Press the Applications key on a repository in My Repositories or in search results, and choose Add Bookmark."),
	))


MAX_DIFF_CHARS = 200000


def commit_label(c):
	commit = c.get("commit") or {}
	lines = (commit.get("message") or "").splitlines()
	first = lines[0] if lines else _("(no message)")
	author = (commit.get("author") or {}).get("name") or _("unknown")
	date = format_date((commit.get("author") or {}).get("date"))
	return _("{sha}, {message}, by {author}, {date}").format(
		sha=c.get("sha", "")[:7], message=first, author=author, date=date
	)


def commit_summary(c):
	commit = c.get("commit") or {}
	author = commit.get("author") or {}
	stats = c.get("stats") or {}
	files = c.get("files") or []
	lines = [
		_("Commit {sha}").format(sha=c.get("sha", "")),
		_("Author: {name} on {date}").format(name=author.get("name", _("unknown")), date=author.get("date", "")),
		_("Changes: {additions} additions, {deletions} deletions in {count} files").format(
			additions=stats.get("additions", 0), deletions=stats.get("deletions", 0), count=len(files)
		),
		"",
		commit.get("message", ""),
		"",
		_("Files changed:"),
	]
	for f in files:
		lines.append(
			f"{f.get('status', 'changed')}: {f.get('filename')} (+{f.get('additions', 0)} -{f.get('deletions', 0)})"
		)
	if len(files) >= 300:
		lines.append(_("GitHub lists at most 300 files here. Use Show Full Diff or the browser for the rest."))
	return "\n".join(lines)


def show_commit(parent, full, sha):
	ui.message(_("Loading commit..."))

	def done(res):
		if not res.ok or not isinstance(res.data, dict):
			ui.message(_("Could not load the commit.") + " " + res.message)
			return
		commit = res.data

		def load_diff(dialog):
			ui.message(_("Loading full diff..."))

			def got(result):
				if not result.ok:
					ui.message(_("Could not load the diff.") + " " + result.message)
					return
				text = result.data if isinstance(result.data, str) else str(result.data)
				dialog.set_text(truncate(text, MAX_DIFF_CHARS, "\n\n" + _("[Diff truncated. Open in browser for the rest.]")))
				dialog.text.SetFocus()
				ui.message(_("Diff loaded"))

			run_async(
				lambda: gh("GET", f"/repos/{full}/commits/{commit['sha']}", accept="application/vnd.github.diff"),
				got,
			)

		show_modal(TextViewDialog(
			parent, _("Commit {sha}").format(sha=commit["sha"][:7]), commit_summary(commit),
			buttons=[
				(_("Show Full &Diff"), load_diff),
				(_("Copy &SHA"), lambda d: copy_to_clipboard(commit["sha"], _("Commit SHA copied."))),
				(_("Open in &Browser"), lambda d: open_url(commit.get("html_url"))),
			],
			label=_("Commit &details:"),
		))

	run_async(lambda: gh("GET", f"/repos/{full}/commits/{sha}"), done)


def show_commits(parent, full, ref="", path=""):
	def fetch(page, selections):
		params = {"per_page": items_per_page(), "page": page}
		if ref:
			params["sha"] = ref
		if path:
			params["path"] = path
		return gh("GET", f"/repos/{full}/commits", params=params)

	actions = [
		(_("&View Commit"), lambda d, c: show_commit(d, full, c["sha"])),
		(_("Copy &SHA"), lambda d, c: copy_to_clipboard(c["sha"], _("Commit SHA copied."))),
		(_("Open in &Browser"), lambda d, c: open_url(c.get("html_url"))),
		(_("&Delete From History"), lambda d, c: delete_commit(d, full, ref, c)),
		(_("C&lear All History"), lambda d, c: clear_history(d, full, ref), False),
	]
	pass
	branch = ref or _("default branch")
	if path:
		title = _("Commits for {path} on {branch}").format(path=path, branch=branch)
	else:
		title = _("Commits on {branch}").format(branch=branch)
	show_modal(PagedListDialog(parent, title, fetch, commit_label, actions, empty=_("No commits.")))


def release_label(r):
	name = r.get("name") or r.get("tag_name")
	flags = []
	if r.get("prerelease"):
		flags.append(_("pre-release"))
	if r.get("draft"):
		flags.append(_("draft"))
	text = _("{name}, tag {tag}, {date}, {count} files").format(
		name=name, tag=r.get("tag_name"), date=format_date(r.get("published_at") or r.get("created_at")),
		count=len(r.get("assets") or []),
	)
	return text + (", " + ", ".join(flags) if flags else "")


def release_text(r):
	lines = [
		f"{r.get('name') or r.get('tag_name')}",
		_("Tag: {tag}").format(tag=r.get("tag_name")),
		_("Published: {date} by {author}").format(
			date=r.get("published_at") or _("not published"), author=(r.get("author") or {}).get("login", _("unknown"))
		),
		"", r.get("body") or _("No release notes."), "", _("Files:"),
	]
	assets = r.get("assets") or []
	if not assets:
		lines.append(_("No downloadable files attached."))
	for a in assets:
		lines.append(_("{name}, {size}, downloaded {count} times").format(
			name=a["name"], size=format_size(a.get("size")), count=a.get("download_count", 0)
		))
		if a.get("browser_download_url"):
			lines.append(_("Download link: {url}").format(url=a["browser_download_url"]))
	lines += ["", _("Source code is also available as ZIP and tar.gz from the web page.")]
	return "\n".join(lines)


def download_asset(parent, full, release):
	assets = release.get("assets") or []
	if not assets:
		ui.message(_("This release has no downloadable files."))
		return
	names = [f"{a['name']} ({format_size(a.get('size'))})" for a in assets]
	index = ask_choice(parent, _("Download Release File"), _("Choose a file to download:"), names)
	if index is not None:
		asset = assets[index]
		download_file(
			f"/repos/{full}/releases/assets/{asset['id']}", asset["name"], accept="application/octet-stream"
		)


MAX_RELEASE_FILE_BYTES = 2 * 1024 ** 3


def copy_download_link(parent, release):
	assets = [a for a in release.get("assets") or [] if a.get("browser_download_url")]
	if not assets:
		ui.message(_("This release has no files with a download link."))
		return
	index = 0
	if len(assets) > 1:
		index = ask_choice(parent, _("Copy Download Link"), _("Choose a file:"), [a["name"] for a in assets])
		if index is None:
			return
	copy_to_clipboard(assets[index]["browser_download_url"], _("Download link copied."))


def make_add_files_controls(
	list_label, chooser_title, too_big_text, max_bytes, wrap_label=0, relayout=True,
):

	def build(dialog, sizer):
		label = wx.StaticText(dialog, label=list_label)
		if wrap_label:
			label.Wrap(wrap_label)
		sizer.Add(label, 0, wx.LEFT | wx.TOP, PAD)
		listbox = wx.ListBox(dialog, size=(-1, 90))
		sizer.Add(listbox, 0, wx.EXPAND | wx.ALL, PAD)
		row = wx.BoxSizer(wx.HORIZONTAL)
		add_button = wx.Button(dialog, label=_("&Add Files..."))
		remove_button = wx.Button(dialog, label=_("Remove &Selected File"))
		row.Add(add_button, 0, wx.ALL, 3)
		row.Add(remove_button, 0, wx.ALL, 3)
		sizer.Add(row, 0)

		def show_state():
			has_files = bool(dialog.files)
			label.Show(has_files)
			listbox.Show(has_files)
			remove_button.Show(has_files)
			row.Layout()
			sizer.Layout()
			if relayout:
				apply_access_keys(dialog)
				dialog.Fit()
			dialog.Layout()

		def refresh():
			listbox.Set([
				f"{os.path.basename(p)} ({format_size(os.path.getsize(p))})" if os.path.isfile(p) else os.path.basename(p)
				for p in dialog.files
			])
			if dialog.files:
				listbox.SetSelection(len(dialog.files) - 1)
			show_state()

		def add(event):
			chooser = wx.FileDialog(
				dialog, chooser_title, style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST
			)
			try:
				if chooser.ShowModal() != wx.ID_OK:
					return
				paths = chooser.GetPaths()
			finally:
				chooser.Destroy()
			added = 0
			for path in paths:
				if not os.path.isfile(path) or path in dialog.files:
					continue
				if os.path.getsize(path) > max_bytes:
					ui.message(too_big_text.format(name=os.path.basename(path)))
					continue
				dialog.files.append(path)
				added += 1
			refresh()
			if added == 1:
				ui.message(_("1 file added. {total} in the list.").format(total=len(dialog.files)))
			else:
				ui.message(_("{count} files added. {total} in the list.").format(count=added, total=len(dialog.files)))

		def remove(event):
			index = listbox.GetSelection()
			if index == wx.NOT_FOUND or index >= len(dialog.files):
				ui.message(_("Select a file first."))
				return
			name = os.path.basename(dialog.files.pop(index))
			refresh()
			if dialog.files:
				listbox.SetFocus()
			else:
				add_button.SetFocus()
			ui.message(_("{name} removed.").format(name=name))

		add_button.Bind(wx.EVT_BUTTON, add)
		remove_button.Bind(wx.EVT_BUTTON, remove)
		label.Hide()
		listbox.Hide()
		remove_button.Hide()

	return build


_add_files_controls = make_add_files_controls(
	_("Files to attach to the release:"), _("Choose files to add to the release"),
	_("{name} is larger than 2 GB, so GitHub does not accept it."), MAX_RELEASE_FILE_BYTES,
)


def upload_release_files(full, release, files, progress=None, cancel=None):
	base = re.sub(r"\{.*$", "", release.get("upload_url") or "")
	if not base:
		base = f"https://uploads.github.com/repos/{full}/releases/{release['id']}/assets"
	done, failed = [], []
	for number, path in enumerate(files, 1):
		if cancel is not None and cancel.is_set():
			break
		name = os.path.basename(path)
		if progress:
			progress(number, len(files), name)
		content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
		try:
			with open(path, "rb") as handle:
				res = gh(
					"POST", base, params={"name": name}, data=handle,
					headers={"Content-Type": content_type}, timeout=900, retries=0,
					on_sent=(lambda f, n=number, m=name: progress(n, len(files), m, f)) if progress else None,
				)
		except OSError as e:
			failed.append(f"{name} ({e.strerror or e})")
			continue
		if res.ok:
			done.append(name)
		else:
			failed.append(f"{name} ({res.message})")
	return done, failed


def create_release(parent, full, branch, on_done=None):
	values = ask_form(
		parent, _("New Release"),
		[
			(_("&Tag (for example v1.0.0):"), "tag", False, "", True),
			(_("Release &title (optional):"), "name", False, ""),
			(_("&Target branch:"), "target", False, branch or ""),
			(_("Release &notes:"), "notes", True, ""),
		],
		radios=[(_("Release type"), "kind", [_("Publish as a normal release"), _("Set as draft"), _("Set as pre-release")], 0)],
		ok_label=_("&Create Release"), extra=_add_files_controls,
	)
	if not values:
		return
	files = values.get("files") or []
	body = {
		"tag_name": values["tag"].strip(), "name": values["name"].strip() or values["tag"].strip(),
		"body": values["notes"], "draft": values["kind"] == 1, "prerelease": values["kind"] == 2,
	}
	if values["target"].strip():
		body["target_commitish"] = values["target"].strip()
	progress = None
	cancel = None
	ui.message(_("Creating release..."))

	def work():
		res = gh("POST", f"/repos/{full}/releases", body=body)
		if not res.ok or not isinstance(res.data, dict) or not files:
			return Result(res.code, (res, [], []), res.headers)
		uploaded, failed = upload_release_files(full, res.data, files, progress, cancel)
		return Result(res.code, (res, uploaded, failed), res.headers)

	def done(result):
		if not isinstance(result, Result) or not isinstance(result.data, tuple):
			ui.message(_("Could not create the release.") + " " + getattr(result, "message", ""))
			return
		res, uploaded, failed = result.data
		if not res.ok:
			ui.message(_("Could not create the release.") + " " + res.message)
			return
		text = _("Release created.")
		if files:
			if cancel is not None and cancel.is_set():
				text += " " + _("Upload cancelled.")
			text += " " + _("Uploaded {ok} of {total} files.").format(ok=len(uploaded), total=len(files))
			if failed:
				text += " " + _("Not uploaded: {names}").format(names="; ".join(failed[:5]))
			elif uploaded:
				text += " " + _("Open View Release to copy the download links.")
		ui.message(text)
		if on_done:
			on_done()

	if not files:
		run_async(work, done)
		return

	sizes = []
	for path in files:
		try:
			sizes.append(os.path.getsize(path) + 2048)
		except OSError:
			sizes.append(2048)

	def with_progress(post, cancel_event):
		nonlocal progress, cancel
		cancel = cancel_event
		total_weight = float(sum(sizes)) or 1.0

		def progress(number, total, name, fraction=0.0):
			before = sum(sizes[:number - 1]) + sizes[number - 1] * fraction
			post(5 + int(before / total_weight * 94),
				_("Uploading {number} of {total}: {name}").format(number=number, total=total, name=name))

		post(2, _("Creating release..."))
		return work()

	run_with_progress(parent, _("Creating Release"), _("Creating release..."), with_progress, done)


class ReleaseViewDialog(AccessibleDialog):
	def __init__(self, parent, full, release):
		super().__init__(parent, release.get("name") or release.get("tag_name"), (700, 560))
		sizer = wx.BoxSizer(wx.VERTICAL)

		self.order = []

		def field(label, value, lines=False):
			sizer.Add(wx.StaticText(self, label=label), 0, wx.LEFT | wx.TOP, 6)
			style = wx.TE_READONLY | (wx.TE_MULTILINE if lines else 0)
			box = wx.TextCtrl(self, value=str(value), style=style)
			box.SetName(label)
			sizer.Add(box, 1 if lines else 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
			self.order.append(box)
			return box

		if release.get("draft"):
			kind = _("Draft")
		elif release.get("prerelease"):
			kind = _("Pre-release")
		else:
			kind = _("Published release")
		first = field(_("Release title:"), release.get("name") or release.get("tag_name") or "")
		field(_("Release tag:"), release.get("tag_name") or "")
		field(_("Release type:"), kind)
		field(_("Published by:"), (release.get("author") or {}).get("login", ""))
		field(_("Published:"), format_datetime(release.get("published_at")) if release.get("published_at") else "")
		field(_("Target branch:"), release.get("target_commitish") or "")
		field(_("Release notes:"), release.get("body") or "", True)
		files = "\n".join(
			_("{name}, {size}, downloaded {count} times").format(
				name=a["name"], size=format_size(a.get("size")), count=a.get("download_count", 0))
			for a in release.get("assets") or [])
		field(_("Attached files:"), files or _("No downloadable files attached."), True)
		row = wx.BoxSizer(wx.HORIZONTAL)
		self.add_button(row, _("&Download File"), lambda e: download_asset(self, full, release))
		self.add_button(row, _("Copy Download &Link"), lambda e: copy_download_link(self, release))
		self.add_button(row, _("Open in &Browser"), lambda e: open_url(release.get("html_url")))
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 6)
		self.order += [item.GetWindow() for item in row.GetChildren()]
		self.Bind(wx.EVT_CHAR_HOOK, self._on_tab)
		self.layout(sizer, focus=first)

	def _on_tab(self, event):
		focus = wx.Window.FindFocus()
		if event.GetKeyCode() != wx.WXK_TAB or event.ControlDown() or event.AltDown() or focus not in self.order:
			event.Skip()
			return
		step = -1 if event.ShiftDown() else 1
		self.order[(self.order.index(focus) + step) % len(self.order)].SetFocus()


def show_releases(parent, full, can_write=False, branch=""):
	def fetch(page, selections):
		return gh("GET", f"/repos/{full}/releases", params={"per_page": items_per_page(), "page": page})

	def view(dlg, r):
		show_modal(ReleaseViewDialog(dlg, full, r))

	def new(dlg, _item):
		create_release(dlg, full, branch, dlg.reload)

	def delete(dlg, r):
		if not confirm_typed(
			dlg, _("Delete Release"),
			_("This permanently deletes the release {name}, its files and its tag {tag} from GitHub.").format(
				name=r.get("name") or r.get("tag_name"), tag=r.get("tag_name")
			),
			"DELETE",
		):
			ui.message(_("Deletion cancelled."))
			return

		def done(res):
			if not res.ok:
				ui.message(_("Could not delete the release.") + " " + res.message)
				return
			release, tag = res.data
			if tag.ok or tag.code in (404, 422):
				ui.message(_("Release and tag deleted."))
			else:
				ui.message(_("Release deleted, but its tag could not be deleted.") + " " + tag.message)
			dlg.forget(r)
			dlg.reload()

		def work():
			release = gh("DELETE", f"/repos/{full}/releases/{r['id']}")
			if not release.ok:
				return release
			if r.get("draft"):
				tag = Result(404, None, {})
			else:
				tag = gh("DELETE", f"/repos/{full}/git/refs/tags/{quote(r['tag_name'])}")
			return Result(release.code, (release, tag), release.headers)

		run_async(work, done)

	actions = [
		(_("&View Release"), view),
		(_("&Download File"), lambda d, r: download_asset(d, full, r)),
		(_("Copy Download &Link"), lambda d, r: copy_download_link(d, r)),
		(_("Open in &Browser"), lambda d, r: open_url(r.get("html_url"))),
	]
	if can_write:
		actions += [(_("&New Release"), new, False), (_("De&lete Release"), delete)]
	releases = PagedListDialog(
		parent, _("Releases: {repo}").format(repo=full), fetch, release_label, actions,
		empty=_("No releases."),
	)
	if can_write:
		def delete_selected():
			chosen = releases.selected()
			if chosen:
				delete(releases, chosen)

		releases.listbox.delete_action = delete_selected
	show_modal(releases)


def valid_repo_name(name):
	return bool(re.fullmatch(r"[A-Za-z0-9._-]+", name or "")) and name not in (".", "..")


class CreateRepoDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("Create Repository"), (520, 460), resizable=False)
		self.created = None
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("Repository &name:")), 0, wx.ALL, PAD)
		self.name = wx.TextCtrl(self)
		self.name.Bind(wx.EVT_TEXT, lambda e: self.btn_create.Enable(bool(self.name.GetValue().strip())))
		sizer.Add(self.name, 0, wx.EXPAND | wx.ALL, PAD)
		sizer.Add(wx.StaticText(self, label=_("&Description (optional):")), 0, wx.ALL, PAD)
		self.desc = wx.TextCtrl(self, style=wx.TE_MULTILINE, size=(-1, 70))
		sizer.Add(self.desc, 0, wx.EXPAND | wx.ALL, PAD)
		self.visibility = wx.RadioBox(self, label=_("Visibility"), choices=[_("&Private"), _("P&ublic")], majorDimension=1, style=wx.RA_SPECIFY_COLS)
		sizer.Add(self.visibility, 0, wx.ALL, PAD)
		self.readme = wx.CheckBox(self, label=_("Add a &README file"))
		sizer.Add(self.readme, 0, wx.ALL, PAD)
		sizer.Add(wx.StaticText(self, label=_("&License:")), 0, wx.LEFT | wx.TOP, PAD)
		self.licenses = [(_("None"), ""), ("MIT", "mit"), ("Apache 2.0", "apache-2.0"), ("GPL 3.0", "gpl-3.0"), ("GPL 2.0", "gpl-2.0"), ("BSD 3-Clause", "bsd-3-clause"), ("Unlicense", "unlicense")]
		self.license = wx.Choice(self, choices=[n for n, _k in self.licenses])
		self.license.SetSelection(0)
		sizer.Add(self.license, 0, wx.ALL, PAD)
		row = wx.BoxSizer(wx.HORIZONTAL)
		self.btn_create = wx.Button(self, wx.ID_OK, _("C&reate"))
		self.btn_create.SetDefault()
		self.btn_create.Bind(wx.EVT_BUTTON, self.on_create)
		self.btn_create.Disable()
		row.Add(self.btn_create, 0, wx.ALL, PAD)
		row.Add(wx.Button(self, wx.ID_CANCEL, _("&Cancel")), 0, wx.ALL, PAD)
		sizer.Add(row, 0, wx.ALIGN_RIGHT)
		self.layout(sizer, focus=self.name)

	def on_create(self, event):
		name = self.name.GetValue().strip()
		if not valid_repo_name(name):
			ui.message(_("Use only letters, numbers, dots, hyphens and underscores in the name."))
			self.name.SetFocus()
			return
		body = {"name": name, "private": self.visibility.GetSelection() == 0, "auto_init": self.readme.GetValue()}
		description = self.desc.GetValue().strip()
		if description:
			body["description"] = description
		key = self.licenses[self.license.GetSelection()][1]
		if key:
			body["license_template"] = key
			body["auto_init"] = True
		ui.message(_("Creating repository..."))
		self.btn_create.Disable()

		def done(res):
			self.btn_create.Enable()
			if res.ok and isinstance(res.data, dict):
				self.created = res.data
				inform(self, _("Repository '{name}' created.").format(name=res.data["full_name"]), _("Success"))
				self.EndModal(wx.ID_OK)
			elif res.code == 422:
				ui.message(_("A repository with that name already exists, or the name is not allowed. Choose a different name."))
				self.name.SetFocus()
			else:
				ui.message(_("Could not create the repository.") + " " + res.message)

		self.run(lambda: gh("POST", "/user/repos", body=body), done)


def create_repository(parent=None):
	dialog = CreateRepoDialog(parent)
	try:
		if dialog.ShowModal() == wx.ID_OK:
			return dialog.created
	finally:
		dialog.Destroy()
	return None


MAX_VIEW_BYTES = 1024 * 1024


class SaveChangesDialog(AccessibleDialog):

	def __init__(self, parent, name):
		super().__init__(parent, _("Save changes?"), resizable=False)
		sizer = wx.BoxSizer(wx.VERTICAL)
		question = _("Do you want to save changes to {name}?").format(name=name)
		sizer.Add(wx.StaticText(self, label=escape_label(question)), 0, wx.ALL, 12)
		row = wx.BoxSizer(wx.HORIZONTAL)
		save = wx.Button(self, wx.ID_YES, _("&Yes, save and go back"))
		discard = wx.Button(self, wx.ID_NO, _("&No, discard and go back"))
		for button in (save, discard):
			button.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(e.GetId()))
			row.Add(button, 0, wx.ALL, 5)
		save.SetDefault()
		sizer.Add(row, 0, wx.ALIGN_CENTER | wx.ALL, 6)
		self.Bind(wx.EVT_CHAR_HOOK, self._on_escape)
		self.layout(sizer, fit=True, focus=save)

	def _on_escape(self, event):
		if event.GetKeyCode() == wx.WXK_ESCAPE:
			self.EndModal(wx.ID_CANCEL)
		else:
			event.Skip()


class FileViewDialog(AccessibleDialog):

	def __init__(self, parent, ctx, entry):
		super().__init__(parent, entry["name"], (780, 600))
		self.ctx, self.entry = ctx, entry
		self.sha = entry.get("sha")
		self.encoding, self.crlf = "utf-8", False
		self.is_text = False
		self.can_edit = False
		self._last_search = ""

		sizer = wx.BoxSizer(wx.VERTICAL)
		label = _("File &content (editable)") if ctx.can_write else _("File &content (read only)")
		sizer.Add(wx.StaticText(self, label=label), 0, wx.ALL, PAD)
		wrap = get_pref("wrapFileText")
		style = wx.TE_MULTILINE | (wx.TE_BESTWRAP if wrap else wx.TE_DONTWRAP | wx.HSCROLL)
		self.text = wx.TextCtrl(self, style=style)
		sizer.Add(self.text, 1, wx.EXPAND | wx.ALL, PAD)

		row = wx.WrapSizer(wx.HORIZONTAL)
		self.btn_save = None
		self._saving = False
		if ctx.can_write:
			self.btn_save = self.add_button(row, _("Sa&ve Changes (Commit)"), self.on_save)
			self.btn_save.Enable(False)
		self.add_button(row, _("&Find..."), self.on_find)
		self.add_button(row, _("Find &Next"), self.on_find_next)
		self.add_button(row, _("&Go to Line..."), self.on_goto)
		self.add_button(row, _("Copy Raw &URL"), self.on_copy_url)
		self.add_button(row, _("Copy C&ontent"), self.on_copy_content)
		self.add_button(row, _("&Download"), self.on_download)
		self.add_button(row, _("File &History"), self.on_history)
		self.add_button(row, _("Open in &Browser"), self.on_browser)
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALIGN_CENTER)
		self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)
		self.layout(sizer, focus=self.text)

		self.text.SetEditable(False)
		if (entry.get("size") or 0) > MAX_VIEW_BYTES:
			self.text.SetValue(
				_("This file is larger than {size}. Use Download or Copy Raw URL.").format(
					size=format_size(MAX_VIEW_BYTES)
				)
			)
		else:
			self.text.SetValue(_("Loading..."))
			self._load()

	def _load(self):
		def work():
			return gh(
				"GET", content_url(self.ctx.full, self.entry["path"]),
				params={"ref": self.ctx.ref} if self.ctx.ref else None,
				accept="application/vnd.github.raw+json", binary=True,
			)

		def done(res):
			if not res.ok:
				self.text.SetValue(_("Could not load the file.") + " " + res.message)
				return
			decoded = decode_text(res.data) if isinstance(res.data, bytes) else None
			if decoded is None:
				self.text.SetValue(_("This is a binary file. Use Download to save it."))
				return
			self.is_text = True
			self.encoding, self.crlf = decoded.encoding, decoded.crlf
			self.can_edit = self.ctx.can_write and decoded.editable
			self.text.SetValue(decoded.text)
			self.text.DiscardEdits()
			self.text.SetInsertionPoint(0)
			self.text.SetEditable(self.can_edit)
			if self.btn_save:
				self.btn_save.Enable(self.can_edit)
			self.text.SetFocus()
			if self.ctx.can_write and not decoded.editable:
				ui.message(_("File loaded. It is not UTF-8 text, so it is read only."))
			else:
				ui.message(_("File loaded"))

		self.run(work, done)

	def _on_char_hook(self, event):
		code = event.GetKeyCode()
		if event.ControlDown() and code == ord("F"):
			self.on_find(None)
		elif event.ControlDown() and code == ord("G"):
			self.on_goto(None)
		elif event.ControlDown() and code == ord("S") and self.can_edit:
			self.on_save(None)
		elif code == wx.WXK_F3:
			self.on_find_next(None)
		else:
			event.Skip()

	def on_find(self, event):
		if not self.is_text:
			ui.message(_("There is no text to search."))
			return
		term = prompt_text(self, _("Find"), _("&Find text (not case sensitive):"), self._last_search)
		if term:
			self._last_search = term
			self._find_from_caret()

	def on_find_next(self, event):
		if not self._last_search:
			self.on_find(event)
		else:
			self._find_from_caret()

	def _find_from_caret(self):
		content = self.text.GetValue()
		pattern = re.compile(re.escape(self._last_search), re.IGNORECASE)
		start_sel, end_sel = self.text.GetSelection()
		start = end_sel if end_sel > start_sel else self.text.GetInsertionPoint()
		match = pattern.search(content, start)
		wrapped = False
		if match is None and start > 0:
			match = pattern.search(content)
			wrapped = True
		if match is None:
			ui.message(_("Not found."))
			return
		index = match.start()
		self.text.SetFocus()
		self.text.SetSelection(index, match.end())
		self.text.ShowPosition(index)
		line = content.count("\n", 0, index) + 1
		if wrapped:
			ui.message(_("Search wrapped. Line {line}").format(line=line))
		else:
			ui.message(_("Line {line}").format(line=line))

	def on_goto(self, event):
		if not self.is_text:
			ui.message(_("There is no text to move through."))
			return
		total = self.text.GetNumberOfLines()
		answer = prompt_text(
			self, _("Go to Line"), _("&Line number (1 to {total}):").format(total=total)
		)
		if not answer:
			return
		try:
			number = int(answer.strip())
		except ValueError:
			ui.message(_("Enter a whole number."))
			return
		if not 1 <= number <= total:
			ui.message(_("The file has {total} lines.").format(total=total))
			return
		position = self.text.XYToPosition(0, number - 1)
		self.text.SetFocus()
		self.text.SetInsertionPoint(position)
		self.text.ShowPosition(position)
		ui.message(_("Line {line}: {text}").format(line=number, text=self.text.GetLineText(number - 1)))

	def can_close(self):
		if not (self.is_text and self.can_edit and self.text.IsModified()):
			return True
		if self._saving:
			ui.message(_("Saving..."))
			return False
		answer = show_modal(SaveChangesDialog(self, self.entry["name"]))
		if answer == wx.ID_NO:
			return True
		if answer == wx.ID_YES:
			wx.CallAfter(self.on_save, None, True)
		return False

	def on_save(self, event, close_after=False):
		if self._saving or not (self.is_text and self.can_edit):
			return
		if not self.text.IsModified():
			ui.message(_("No changes to save."))
			return
		default = _("Update {name}").format(name=self.entry["name"])
		message = ask_commit_message(self, default)
		if message is None:
			return
		data = encode_text(self.text.GetValue(), self.encoding, self.crlf)
		ui.message(_("Saving..."))
		self.btn_save.Enable(False)
		self._saving = True
		saved_text = self.text.GetValue()

		def done(res):
			self.btn_save.Enable(True)
			self._saving = False
			if res.ok and isinstance(res.data, dict):
				self.sha = (res.data.get("content") or {}).get("sha", self.sha)
				self.entry["sha"] = self.sha
				self.text.DiscardEdits()
				ui.message(
					_("Changes committed to {branch}").format(branch=self.ctx.ref or _("the default branch"))
				)
				if close_after and self.text.GetValue() == saved_text:
					self.request_close()
			else:
				ui.message(_("Save failed.") + " " + res.message)

		self.run(
			lambda: commit_file(
				self.ctx.full, self.entry["path"], self.ctx.ref, message.strip() or default, data, self.sha
			),
			done,
		)

	def on_copy_url(self, event):
		url = self.entry.get("download_url") or (
			f"https://raw.githubusercontent.com/{self.ctx.full}/{q(self.ctx.ref, '/')}/"
			f"{q(self.entry['path'], '/')}"
		)
		copy_to_clipboard(url, _("Raw URL copied."))

	def on_copy_content(self, event):
		if self.is_text:
			copy_to_clipboard(self.text.GetValue(), _("File content copied."))
		else:
			ui.message(_("There is no text content to copy."))

	def on_download(self, event):
		pass
		download_file(
			content_url(self.ctx.full, self.entry["path"]), self.entry["name"],
			accept="application/vnd.github.raw+json",
			params={"ref": self.ctx.ref} if self.ctx.ref else None,
		)

	def on_history(self, event):
		pass
		show_commits(self, self.ctx.full, self.ctx.ref, self.entry["path"])

	def on_browser(self, event):
		open_url(
			f"https://github.com/{self.ctx.full}/blob/{q(self.ctx.ref or 'HEAD', '/')}/"
			f"{q(self.entry['path'], '/')}"
		)


MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_FOLDER_FILES = 3000
MAX_COPY_BYTES = 1024 * 1024
SKIPPED_FOLDERS = {".git"}


def _join(base, name):
	return (base.strip("/") + "/" if base else "") + name.strip("/")


def collect_folder(root):
	files, too_big, truncated = [], [], False
	for current, dirs, names in os.walk(root):
		dirs[:] = sorted(d for d in dirs if d not in SKIPPED_FOLDERS and not os.path.islink(os.path.join(current, d)))
		for name in sorted(names):
			full = os.path.join(current, name)
			if os.path.islink(full) or not os.path.isfile(full):
				continue
			rel = os.path.relpath(full, root).replace(os.sep, "/")
			try:
				size = os.path.getsize(full)
			except OSError:
				continue
			if size > MAX_UPLOAD_BYTES:
				too_big.append(rel)
			elif len(files) >= MAX_FOLDER_FILES:
				truncated = True
				return files, too_big, truncated
			else:
				files.append((full, rel, size))
	return files, too_big, truncated


class ItemActions:

	def __init__(self, dlg):
		self.dlg = dlg

	@property
	def full(self):
		return self.dlg.full

	@property
	def ref(self):
		return self.dlg.ref

	def web_url(self, entry):
		kind = "tree" if entry.get("type") == "dir" else "blob"
		return f"https://github.com/{self.full}/{kind}/{q(self.ref or 'HEAD', '/')}/{q(entry['path'], '/')}"

	def raw_url(self, entry):
		return entry.get("download_url") or (
			f"https://raw.githubusercontent.com/{self.full}/{q(self.ref, '/')}/{q(entry['path'], '/')}"
		)

	def menu_entries(self, entry):
		d = self.dlg
		write = d.can_write
		kind = entry.get("type")
		if kind == "dir":
			items = [
				(_("&Open Folder"), lambda: d.open_entry(entry)),
				(_("Open Folder in &Browser"), lambda: open_url(self.web_url(entry))),
				None,
				(_("Copy Folder &Location"), lambda: copy_to_clipboard(entry["path"], _("Folder location copied."))),
				(_("Copy GitHub &Link"), lambda: copy_to_clipboard(self.web_url(entry), _("GitHub link copied."))),
				None,
				(_("Download Folder as &ZIP"), lambda: self.download_folder(entry)),
				(_("Folder &History"), lambda: self.history(entry)),
			]
			if write:
				items += [
					None,
					(_("&Upload Folder to GitHub..."), lambda: self.upload_folder(entry["path"])),
					(_("Upload &Files to This Folder..."), lambda: self.upload_files(entry["path"])),
					(_("Create &New File in This Folder..."), lambda: d.on_new_file(entry["path"])),
					(_("Create New F&older in This Folder..."), lambda: d.on_new_folder(entry["path"])),
					None,
					(_("Re&name or Move Folder..."), lambda: self.rename(entry)),
					(_("Dup&licate Folder..."), lambda: self.rename(entry, duplicate=True)),
					(_("&Delete Folder..."), lambda: self.delete_folder(entry)),
				]
		elif kind == "submodule":
			items = [
				(_("Copy &Location"), lambda: copy_to_clipboard(entry["path"], _("Location copied."))),
				(_("Open in &Browser"), lambda: open_url(entry.get("html_url") or self.web_url(entry))),
			]
		else:
			items = [
				(_("&Open File"), lambda: d.open_entry(entry)),
				(_("Open in &Browser"), lambda: open_url(self.web_url(entry))),
				None,
				(_("Copy File &Location"), lambda: copy_to_clipboard(entry["path"], _("File location copied."))),
				(_("Copy GitHub &Link"), lambda: copy_to_clipboard(self.web_url(entry), _("GitHub link copied."))),
				(_("Copy &Raw URL"), lambda: copy_to_clipboard(self.raw_url(entry), _("Raw URL copied."))),
				(_("Copy File &Content"), lambda: self.copy_content(entry)),
				None,
				(_("&Download File"), lambda: self.download_file(entry)),
				(_("File &History"), lambda: self.history(entry)),
				(_("&Properties"), lambda: self.properties(entry)),
			]
			if write:
				items += [
					None,
					(_("Re&name or Move File..."), lambda: self.rename(entry)),
					(_("Dup&licate File..."), lambda: self.rename(entry, duplicate=True)),
					(_("&Delete File..."), d.on_delete_file),
					None,
					(_("&Upload Files to This Folder..."), lambda: self.upload_files(d.path)),
					(_("Upload Fol&der to GitHub..."), lambda: self.upload_folder(d.path)),
				]
		return items

	def history(self, entry):
		pass
		show_commits(self.dlg, self.full, self.ref, entry["path"])

	def properties(self, entry):
		lines = [
			_("Name: {name}").format(name=entry.get("name")),
			_("Location in repository: {path}").format(path=entry.get("path")),
			_("Branch: {branch}").format(branch=self.ref or _("default")),
			_("Size: {size}").format(size=format_size(entry.get("size"))),
			_("Git object ID: {sha}").format(sha=entry.get("sha")),
			_("GitHub link: {url}").format(url=self.web_url(entry)),
			_("Raw URL: {url}").format(url=self.raw_url(entry)),
		]
		show_modal(TextViewDialog(self.dlg, entry.get("name", _("Properties")), "\n".join(lines), label=_("&Properties:")))

	def copy_content(self, entry):
		if (entry.get("size") or 0) > MAX_COPY_BYTES:
			ui.message(_("This file is larger than {size}. Use Download or Copy Raw URL.").format(size=format_size(MAX_COPY_BYTES)))
			return
		ui.message(_("Copying..."))

		def work():
			return gh(
				"GET", content_url(self.full, entry["path"]),
				params={"ref": self.ref} if self.ref else None,
				accept="application/vnd.github.raw+json", binary=True,
			)

		def done(res):
			if not res.ok:
				ui.message(_("Could not load the file.") + " " + res.message)
				return
			decoded = decode_text(res.data) if isinstance(res.data, bytes) else None
			if decoded is None:
				ui.message(_("This is a binary file. Use Download to save it."))
				return
			copy_to_clipboard(decoded.text, _("File content copied."))

		self.dlg.run(work, done)

	def download_file(self, entry):
		pass
		download_file(
			content_url(self.full, entry["path"]), entry["name"],
			accept="application/vnd.github.raw+json",
			params={"ref": self.ref} if self.ref else None,
		)

	def download_folder(self, entry):
		full, ref, root = self.full, self.ref, entry["path"]
		ui.message(_("Preparing {name}...").format(name=entry["name"]))

		def work():
			listing = tree_items(full, ref, root)
			if not listing.ok:
				return listing
			items = [e for e in listing.data if e["type"] == "blob"]
			if not items:
				return Result(-1, None, {})
			destination = unique_path(downloads_dir(), safe_filename(entry["name"]) + ".zip")
			failed = 0
			voice = ProgressVoice()
			try:
				with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
					for number, item in enumerate(items, 1):
						voice.set((number - 1) * 100 // len(items))
						blob = gh(
							"GET", f"/repos/{full}/git/blobs/{item['sha']}",
							accept="application/vnd.github.raw+json", binary=True, timeout=60,
						)
						if not blob.ok:
							failed += 1
							continue
						inside = entry["name"] + item["path"][len(root):]
						archive.writestr(inside, blob.data)
			except Exception as e:
				voice.finish(False)
				return Result(-2, _("The ZIP file could not be saved: {error}").format(error=e), {})
			voice.finish()
			voice.wait()
			return Result(200, (destination, len(items) - failed, failed), {})

		def done(res):
			if res.code == -1:
				ui.message(_("This folder has no files to download."))
			elif res.ok:
				path, saved, failed = res.data
				text = _("Download complete. {count} files saved to {path}").format(count=saved, path=path)
				if failed:
					text += " " + _("{count} files could not be downloaded.").format(count=failed)
				ui.message(text)
			else:
				ui.message(_("Download failed.") + " " + res.message)

		self.dlg.run(work, done)

	def upload_files(self, target=None):
		d = self.dlg
		base = d.path if target is None else target
		dialog = wx.FileDialog(
			d, _("Choose files to upload"), style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST
		)
		try:
			if dialog.ShowModal() != wx.ID_OK:
				return
			paths = dialog.GetPaths()
		finally:
			dialog.Destroy()
		files, skipped = [], []
		for p in paths:
			if os.path.isfile(p) and os.path.getsize(p) <= MAX_UPLOAD_BYTES:
				files.append(p)
			else:
				skipped.append(os.path.basename(p))
		if skipped:
			ui.message(_("Skipping files over 50 MB: {names}").format(names=", ".join(skipped)))
		if not files:
			return
		message = ask_commit_message(d, _("Upload files via GitHub for NVDA"))
		if message is None:
			return
		self._commit_local_files(
			[(p, _join(base, os.path.basename(p))) for p in files], message.strip() or _("Upload file"),
			_("Uploaded {ok} of {total} files."),
		)

	def upload_folder(self, target=None):
		d = self.dlg
		base = d.path if target is None else target
		dialog = wx.DirDialog(d, _("Choose the folder to upload"), style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST)
		try:
			if dialog.ShowModal() != wx.ID_OK:
				return
			root = dialog.GetPath()
		finally:
			dialog.Destroy()
		root = os.path.normpath(root)
		name = os.path.basename(root) or safe_filename(root.replace(":", "").replace("\\", ""))
		ui.message(_("Reading the folder..."))
		files, too_big, truncated = collect_folder(root)
		if not files:
			ui.message(_("There are no files to upload in that folder."))
			return
		total_size = sum(f[2] for f in files)
		where = "/" + _join(base, name)
		text = _(
			"Upload the folder '{name}' with {count} files ({size}) to {where} on branch {branch}? "
			"All files go in one commit. Files with the same name there are replaced."
		).format(name=name, count=len(files), size=format_size(total_size), where=where, branch=self.ref)
		if too_big:
			text += "\n" + _("{count} files over 50 MB will be skipped.").format(count=len(too_big))
		if truncated:
			text += "\n" + _("Only the first {count} files will be uploaded.").format(count=MAX_FOLDER_FILES)
		if not confirm(d, text, _("Upload Folder")):
			ui.message(_("Cancelled. Nothing was uploaded."))
			return
		default = _("Upload folder {name} via GitHub for NVDA").format(name=name)
		message = ask_commit_message(d, default)
		if message is None:
			return
		self._commit_local_files(
			[(path, _join(base, name + "/" + rel)) for path, rel, size in files],
			message.strip() or default, _("Uploaded {ok} of {total} files."),
		)

	def _commit_local_files(self, pairs, message, summary):
		d = self.dlg
		full, ref = self.full, self.ref
		total = len(pairs)

		def work(post, cancel):
			failed = []
			weights = []
			for path, _remote in pairs:
				try:
					weights.append(os.path.getsize(path) + 2048)
				except OSError:
					weights.append(2048)
			weight_total = float(sum(weights)) or 1.0
			state = {"done": 0.0}

			def show(number, name, limit, fraction=0.0):
				post(int((state["done"] + weights[number - 1] * fraction) / weight_total * limit),
					_("Uploading {number} of {total}: {name}").format(number=number, total=total, name=name))

			branch = gh("GET", f"/repos/{full}/branches/{q(ref, '/')}") if ref else Result(404, None, {})
			if not branch.ok and branch.code in (404, 409, 422):
				ok = 0
				cancelled = False
				for number, (path, remote) in enumerate(pairs, 1):
					if cancel.is_set():
						cancelled = True
						break
					show(number, os.path.basename(path), 100)
					try:
						with open(path, "rb") as f:
							data = f.read()
						res = commit_file(full, remote, ref, message, data, None)
						if res.ok:
							ok += 1
						else:
							failed.append(f"{os.path.basename(path)} ({res.message})")
					except Exception as e:
						failed.append(f"{os.path.basename(path)} ({e})")
					state["done"] += weights[number - 1]
				return Result(200, (ok, failed, cancelled), {})
			if not branch.ok:
				return branch
			entries = []
			for number, (path, remote) in enumerate(pairs, 1):
				if cancel.is_set():
					return Result(200, (0, failed, True), {})
				show(number, os.path.basename(path), 95)
				try:
					with open(path, "rb") as f:
						data = f.read()
					blob = create_blob(
						full, data,
						lambda f, n=number, p=path: show(n, os.path.basename(p), 95, f),
					)
					if blob.ok:
						entries.append({"path": remote, "mode": "100644", "type": "blob", "sha": blob.data})
					else:
						failed.append(f"{os.path.basename(path)} ({blob.message})")
				except Exception as e:
					failed.append(f"{os.path.basename(path)} ({e})")
				state["done"] += weights[number - 1]
			if not entries:
				return Result(200, (0, failed, False), {})
			post(95, _("Saving the commit..."))
			res = commit_tree(full, ref, message, entries)
			if not res.ok:
				return res
			return Result(200, (len(entries), failed, False), {})

		def done(res):
			if not isinstance(res.data, tuple):
				ui.message(_("Upload failed.") + " " + res.message)
				return
			ok, failed, cancelled = res.data
			if cancelled:
				text = _("Upload cancelled.") + " " + (summary.format(ok=ok, total=total) if ok else _("Nothing was uploaded."))
			else:
				text = summary.format(ok=ok, total=total)
			if failed:
				text += " " + _("Not uploaded: {names}").format(names="; ".join(failed[:10]))
			ui.message(text)
			d.load_dir(d.path)

		run_with_progress(d, _("Uploading"), _("Uploading {count} files...").format(count=total), work, done)

	def rename(self, entry, duplicate=False):
		d = self.dlg
		full, ref, old = self.full, self.ref, entry["path"]
		is_folder = entry.get("type") == "dir"
		if duplicate:
			title = _("Duplicate Folder") if is_folder else _("Duplicate File")
			label = _("&New location and name, from the top of the repository:")
			suggestion = old + "-copy" if is_folder else self._copy_name(old)
		else:
			title = _("Rename or Move Folder") if is_folder else _("Rename or Move File")
			label = _("&New location and name, from the top of the repository (change the folders to move it):")
			suggestion = old
		answer = prompt_text(d, title, label, suggestion)
		if answer is None:
			return
		new = answer.strip().strip("/")
		if not new or new == old:
			ui.message(_("Nothing was changed."))
			return
		if is_folder and (new + "/").startswith(old + "/"):
			ui.message(_("A folder cannot be moved into itself."))
			return
		verb = _("Duplicate {name}") if duplicate else _("Move {name} to {new}")
		default = verb.format(name=entry["name"], new=new)
		message = ask_commit_message(d, default)
		if message is None:
			return
		ui.message(_("Working..."))

		def work():
			source = tree_items(full, ref, old)
			if not source.ok:
				return source
			if not source.data:
				return Result(-1, None, {})
			clash = tree_items(full, ref, new)
			if clash.ok and clash.data:
				return Result(-2, None, {})
			changes = []
			for item in source.data:
				target = new + item["path"][len(old):]
				changes.append({"path": target, "mode": item["mode"], "type": item["type"], "sha": item["sha"]})
				if not duplicate:
					changes.append({"path": item["path"], "mode": item["mode"], "type": item["type"], "sha": None})
			return commit_tree(full, ref, message.strip() or default, changes)

		def done(res):
			if res.code == -1:
				ui.message(_("That item no longer exists. Refreshing."))
			elif res.code == -2:
				ui.message(_("Something with that name already exists. Choose another name."))
			elif res.ok:
				ui.message(_("Duplicated.") if duplicate else _("Moved to {new}.").format(new=new))
			else:
				ui.message(_("The change failed.") + " " + res.message)
				return
			d.load_dir(d.path, select_name=entry["name"])

		d.run(work, done)

	@staticmethod
	def _copy_name(path):
		folder, name = os.path.split(path)
		base, ext = os.path.splitext(name)
		return (folder + "/" if folder else "") + base + "-copy" + ext

	def delete_folder(self, entry):
		d = self.dlg
		full, ref, path = self.full, self.ref, entry["path"]
		if not confirm_typed(
			d, _("Delete Folder"),
			_("This deletes the folder {path} and everything in it from branch {branch}. It creates a commit and can be restored from history.").format(
				path=path, branch=ref
			),
			entry["name"],
		):
			ui.message(_("Deletion cancelled."))
			return
		default = _("Delete folder {name}").format(name=entry["name"])
		message = ask_commit_message(d, default)
		if message is None:
			return
		ui.message(_("Deleting..."))

		def work():
			listing = tree_items(full, ref, path)
			if not listing.ok:
				return listing
			if not listing.data:
				return Result(-1, None, {})
			changes = [
				{"path": i["path"], "mode": i["mode"], "type": i["type"], "sha": None} for i in listing.data
			]
			return commit_tree(full, ref, message.strip() or default, changes)

		def done(res):
			if res.code == -1:
				ui.message(_("That folder no longer exists. Refreshing."))
			elif res.ok:
				d._gone[path] = time.time()
				ui.message(_("{name} deleted.").format(name=entry["name"]))
			else:
				ui.message(_("Delete failed.") + " " + res.message)
				return
			d.load_dir(d.path)

		d.run(work, done)


class RepoActions:

	def __init__(self, dialog, repo, on_changed=None, on_deleted=None, ref_fn=None):
		self.dialog = dialog
		self.repo = repo
		self.on_changed = on_changed
		self.on_deleted = on_deleted
		self.ref_fn = ref_fn
		self.starred = None

	@property
	def full(self):
		return self.repo["full_name"]

	def ref(self):
		return (self.ref_fn() if self.ref_fn else None) or self.repo.get("default_branch") or ""

	def _need_maintain(self):
		if access_level(self.repo) in ("admin", "maintain"):
			return True
		ui.message(_("You need maintain or admin access to {name} to do that.").format(name=self.full))
		return False

	def _need_admin(self):
		if permissions(self.repo)[1]:
			return True
		ui.message(_("You need admin access to {name} to do that.").format(name=self.full))
		return False

	def _patch(self, body, success, after=None):
		old_full = self.full

		def done(res):
			if res.ok and isinstance(res.data, dict):
				self.repo.update(res.data)
				if old_full.lower() != self.full.lower():
					rename_bookmark(old_full, self.full)
				ui.message(success)
				if self.on_changed:
					self.on_changed(self.repo)
				if after:
					after()
			else:
				ui.message(_("That did not work.") + " " + res.message)

		self.dialog.run(lambda: gh("PATCH", f"/repos/{old_full}", body=body), done)

	def open(self):
		open_repo(self.dialog, self.full)

	def rename(self):
		if not self._need_admin():
			return
		new = prompt_text(self.dialog, _("Rename Repository"), _("&New repository name:"), self.repo["name"])
		if new and new.strip() and new.strip() != self.repo["name"]:
			self._patch({"name": new.strip()}, _("Repository renamed."))

	def edit_description(self):
		if not self._need_maintain():
			return
		new = prompt_text(
			self.dialog, _("Edit Description"), _("New &description:"), self.repo.get("description") or ""
		)
		if new is not None:
			self._patch({"description": new.strip()}, _("Description updated."))

	def edit_homepage(self):
		if not self._need_maintain():
			return
		new = prompt_text(
			self.dialog, _("Edit Website Address"), _("&Website address:"), self.repo.get("homepage") or ""
		)
		if new is not None:
			self._patch({"homepage": new.strip()}, _("Website address updated."))

	def edit_topics(self):
		if not self._need_maintain():
			return
		new = prompt_text(
			self.dialog, _("Edit Topics"), _("&Topics, separated by commas:"),
			", ".join(self.repo.get("topics") or []),
		)
		if new is None:
			return
		names = [t.lower().replace(" ", "-") for t in split_names(new)]

		def done(res):
			if res.ok and isinstance(res.data, dict):
				self.repo["topics"] = res.data.get("names", names)
				ui.message(_("Topics updated."))
				if self.on_changed:
					self.on_changed(self.repo)
			else:
				ui.message(_("Could not update topics.") + " " + res.message)

		self.dialog.run(lambda: gh("PUT", f"/repos/{self.full}/topics", body={"names": names}), done)

	def delete(self):
		if not self._need_admin():
			return
		if not confirm_typed(
			self.dialog, _("Delete Repository"),
			_("This permanently deletes {name} and cannot be undone.").format(name=self.full), self.repo["name"],
		):
			ui.message(_("Deletion cancelled."))
			return
		full = self.full
		ui.message(_("Deleting {name}...").format(name=full))

		def done(res):
			if res.ok:
				note_repo_deleted(full)
				ui.message(_("Repository deleted."))
				if self.on_deleted:
					self.on_deleted()
			else:
				ui.message(
					_("Delete failed.") + " " + res.message + " "
					+ _("Deleting needs the delete_repo permission on your token.")
				)

		self.dialog.run(lambda: gh("DELETE", f"/repos/{full}"), done)

	def open_in_browser(self):
		open_url(self.repo.get("html_url") or f"https://github.com/{self.full}")

	def view_readme(self):
		ui.message(_("Loading README..."))
		ref = self.ref()

		def done(res):
			if not res.ok:
				ui.message(_("This repository has no README.") if res.code == 404 else res.message)
				return
			text = res.data.decode("utf-8", "replace") if isinstance(res.data, bytes) else str(res.data)
			show_modal(TextViewDialog(self.dialog, _("README"), text, label=_("&README:")))

		self.dialog.run(lambda: gh(
			"GET", f"/repos/{self.full}/readme", params={"ref": ref} if ref else None,
			accept="application/vnd.github.raw+json", binary=True,
		), done)

	def edit_readme(self):
		if not permissions(self.repo)[0]:
			ui.message(_("You need write access to {name} to edit its README here.").format(name=self.full))
			return
		ui.message(_("Loading README..."))
		ref = self.ref()

		def done(res):
			if not res.ok or not isinstance(res.data, dict):
				ui.message(_("This repository has no README.") if res.code == 404 else res.message)
				return
			context = FileContext(self.full, ref, True)
			show_modal(FileViewDialog(self.dialog, context, res.data))

		self.dialog.run(
			lambda: gh("GET", f"/repos/{self.full}/readme", params={"ref": ref} if ref else None), done
		)

	def toggle_bookmark(self):
		ui.message(_("Bookmark added") if toggle_bookmark(self.full) else _("Bookmark removed"))

	def fork(self):
		if not confirm(self.dialog, _("Fork {name} into your account?").format(name=self.full), _("Fork Repository")):
			return
		ui.message(_("Forking..."))

		def done(res):
			if res.code in (200, 201, 202) and isinstance(res.data, dict):
				ui.message(_("Fork created: {name}. It may take a moment to appear.").format(
					name=res.data.get("full_name", "")
				))
			else:
				ui.message(_("Fork failed.") + " " + res.message)

		self.dialog.run(lambda: gh("POST", f"/repos/{self.full}/forks", body={}), done)

	def copy_clone_url(self):
		copy_to_clipboard(self.repo.get("clone_url", f"https://github.com/{self.full}.git"), _("Clone URL copied."))

	def copy_link(self):
		copy_to_clipboard(self.repo.get("html_url") or f"https://github.com/{self.full}", _("Link copied."))

	def change_default_branch(self):
		if not self._need_admin():
			return
		ui.message(_("Loading branches..."))

		def got(res):
			if not res.ok or not res.data:
				ui.message(_("Could not load branches.") + " " + res.message)
				return
			names = [b["name"] for b in res.data]
			current = self.repo.get("default_branch")
			index = ask_choice(
				self.dialog, _("Change Default Branch"), _("Choose the new default branch:"), names,
				names.index(current) if current in names else 0,
			)
			if index is not None and names[index] != current:
				self._patch({"default_branch": names[index]}, _("Default branch is now {name}.").format(name=names[index]))

		self.dialog.run(lambda: list_branches(self.full), got)

	def toggle_archive(self):
		if not self._need_admin():
			return
		archive = not self.repo.get("archived")
		question = (
			_("Archive this repository? Archived repositories are read only.") if archive
			else _("Unarchive this repository?")
		)
		if confirm(self.dialog, question, _("Archive Repository") if archive else _("Unarchive Repository"), default_no=True):
			self._patch({"archived": archive}, _("Repository archived.") if archive else _("Repository unarchived."))

	def toggle_visibility(self):
		if not self._need_admin():
			return
		to_private = not self.repo.get("private")
		question = (
			_("Make this repository private?") if to_private
			else _("Make this repository public? Everyone will be able to see its code.")
		)
		if confirm(self.dialog, question, _("Change Visibility"), default_no=True):
			self._patch({"private": to_private}, _("Repository is now private.") if to_private else _("Repository is now public."))

	def download(self):
		ref = self.ref()
		name = self.repo.get("name", "repo")
		download_file(f"/repos/{self.full}/zipball/{q(ref, '/')}", f"{name}-{ref.replace('/', '-')}.zip")

	def copy_zip_link(self):
		branch = self.ref() or "main"
		copy_to_clipboard(f"https://github.com/{self.full}/archive/refs/heads/{q(branch, '/')}.zip", _("ZIP link copied."))

	def check_star(self, done=None):
		if not has_token():
			if done:
				done()
			return

		def got(res):
			if res.code in (204, 404):
				self.starred = res.code == 204
			if done:
				done()

		self.dialog.run(lambda: gh("GET", f"/user/starred/{self.full}"), got)

	def toggle_star(self, after=None):
		if self.starred is None:
			ui.message(_("Still checking star status."))
			return
		method = "DELETE" if self.starred else "PUT"

		def done(res):
			if res.code == 204:
				self.starred = not self.starred
				ui.message(_("Starred") if self.starred else _("Unstarred"))
				if after:
					after()
			else:
				ui.message(_("Star action failed.") + " " + res.message)

		self.dialog.run(lambda: gh(method, f"/user/starred/{self.full}"), done)

	def menu_entries(self):
		entries = [
			(_("&Open Repository"), self.open),
			(_("Re&name Repository"), self.rename),
			(_("Edit &Description"), self.edit_description),
			(_("Edit &Topics"), self.edit_topics),
			(_("Edit &Website Address"), self.edit_homepage),
			(_("De&lete Repository"), self.delete),
			(_("Open in &Browser"), self.open_in_browser),
			(_("View &README"), self.view_readme),
			(_("&Edit README"), self.edit_readme),
			(_("Remove &Bookmark") if is_bookmarked(self.full) else _("Add &Bookmark"), self.toggle_bookmark),
		]
		if has_token():
			entries.append((_("Un&star") if self.starred else _("&Star"), self.toggle_star))
		entries += [
			(_("&Fork Repository"), self.fork),
			(_("Copy &Clone URL"), self.copy_clone_url),
			(_("Copy Repository &Link"), self.copy_link),
			(_("Copy ZIP L&ink"), self.copy_zip_link),
			(_("Change Default Bra&nch"), self.change_default_branch),
		]
		if permissions(self.repo)[1]:
			entries.append((_("Make &Public") if self.repo.get("private") else _("Make Pri&vate"), self.toggle_visibility))
		entries += [
			(_("&Archive Repository") if not self.repo.get("archived") else _("Un&archive Repository"), self.toggle_archive),
			(_("Download Repo&sitory"), self.download),
		]
		return entries


def star_count_text(count):
	try:
		count = int(count or 0)
	except (TypeError, ValueError):
		count = 0
	return _("1 star") if count == 1 else _("{count} stars").format(count=count)


def repo_label(r):
	description = r.get("description") or _("No description")
	parts = [
		str(r.get("full_name")), r.get("language") or _("no language"),
		star_count_text(r.get("stargazers_count", 0)),
	]
	if r.get("private"):
		parts.append(_("Private"))
	parts.append(description)
	return ", ".join(parts)


def repo_info_text(repo, can_write=None, can_admin=None):
	license_name = (repo.get("license") or {}).get("name") or _("none")
	topics = ", ".join(repo.get("topics") or []) or _("none")
	flags = (_(", archived") if repo.get("archived") else "") + (_(", fork") if repo.get("fork") else "")
	updated = (repo.get("updated_at") or "")[:10].replace("-", " / ") or _("unknown")
	return "\n".join([
		str(repo.get("full_name")),
		"",
		_("description: {description}").format(description=repo.get("description") or _("No description")),
		"",
		_("visibility: {visibility}{flags}.").format(
			visibility=_("Private") if repo.get("private") else _("Public"), flags=flags,
		),
		_("Default branch: {branch}.").format(branch=repo.get("default_branch") or _("unknown")),
		_("Stars: {stars}.").format(stars=repo.get("stargazers_count", 0)),
		_("Forks: {forks}.").format(forks=repo.get("forks_count", 0)),
		_("Open issues and pull requests: {issues}.").format(issues=repo.get("open_issues_count", 0)),
		_("Language: {language}.").format(language=repo.get("language") or _("unknown")),
		_("License: {license}.").format(license=license_name),
		_("Topics: {topics}.").format(topics=topics),
		_("Last updated: {date}.").format(date=updated),
		_("Your access: {access}.").format(access=access_level(repo)),
	])


class RepoBrowserDialog(AccessibleDialog):

	def __init__(self, parent, repo, ref=None, path="", open_file=None):
		super().__init__(parent, repo["full_name"], (800, 660))
		self.repo = repo
		self.full = repo["full_name"]
		self.ref = ref or repo.get("default_branch") or ""
		self.path = ""
		self.entries, self.shown = [], []
		self._search_timer = None
		self.can_write, self.can_admin = permissions(repo)
		self.has_token = has_token()
		self._open_after_load = open_file
		self._load_id = 0
		self._gone = {}
		self.items = ItemActions(self)
		self.actions = RepoActions(
			self, repo, on_changed=self._repo_changed, on_deleted=lambda: self.EndModal(wx.ID_CANCEL),
			ref_fn=lambda: self.ref,
		)

		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("Repository &information:")), 0, wx.ALL, PAD)
		self.info = wx.TextCtrl(
			self, value=repo_info_text(repo, self.can_write, self.can_admin),
			style=wx.TE_MULTILINE | wx.TE_READONLY, size=(-1, 120),
		)
		sizer.Add(self.info, 0, wx.EXPAND | wx.ALL, PAD)
		sizer.Add(wx.StaticText(self, label=_("&Search files in this folder:")), 0, wx.LEFT, PAD)
		self.search = wx.TextCtrl(self)
		self.search.Bind(wx.EVT_TEXT, self._on_search_text)
		sizer.Add(self.search, 0, wx.EXPAND | wx.ALL, PAD)
		self.lbl_path = wx.StaticText(self, label=_("&Files"))
		sizer.Add(self.lbl_path, 0, wx.LEFT, PAD)
		self.listbox = wx.ListBox(self)
		self.listbox.Bind(wx.EVT_LISTBOX_DCLICK, self.on_open)
		self.listbox.Bind(wx.EVT_KEY_DOWN, self.on_key)
		self.listbox.enter_action = lambda: self.on_open(None)
		self.listbox.delete_action = self.on_delete_file
		self.listbox.Bind(wx.EVT_CONTEXT_MENU, self.on_item_menu)
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, PAD)

		row = wx.WrapSizer(wx.HORIZONTAL)
		self.add_button(row, _("Go &Up"), self.on_up)
		self.add_button(row, _("Switch &Branch"), self.on_branch)
		self.add_button(row, _("Commit &History"), self.on_commits)
		self.add_button(row, _("&Issues"), self.on_issues)
		self.add_button(row, _("Pull &Requests"), self.on_pulls)
		self.add_button(row, _("A&ctions"), self.on_actions)
		self.add_button(row, _("Rel&eases"), self.on_releases)
		self.add_button(row, _("&View Stars"), self.on_stars)
		self.btn_star = self.add_button(row, _("&Star"), self.on_star)
		self.btn_star.Enable(False)
		self.btn_star.Show(self.has_token)
		self.btn_more = self.add_button(row, _("&More Options"), self.on_more_options)
		self.btn_more.Show(bool(self._more_entries()))
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALIGN_CENTER)
		self._button_row = row
		self.layout(sizer)
		if self.has_token:
			self.actions.check_star(self._update_star_button)
		self.load_dir(path)

	def context(self):
		return FileContext(self.full, self.ref, self.can_write)

	def load_dir(self, path, select_name=None, _attempt=0):
		if not _attempt:
			ui.message(_("Loading files..."))
		self._load_id += 1
		load_id = self._load_id
		params = {"ref": self.ref} if self.ref else None

		def done(res):
			if load_id != self._load_id:
				return
			message = str(res.data.get("message", "")).lower() if isinstance(res.data, dict) else ""
			if res.code in (404, 409) and "empty" in message:
				data = []
			elif res.ok and isinstance(res.data, dict) and res.data.get("type") == "file":
				parent_path = os.path.dirname(path)
				self._open_after_load = res.data
				self.load_dir(parent_path, select_name=res.data.get("name"))
				return
			elif not res.ok or not isinstance(res.data, list):
				ui.message(_("Could not load files.") + " " + res.message)
				return
			else:
				data = res.data
			now = time.time()
			listed = {e.get("path") for e in data}
			for gone in list(self._gone):
				if gone not in listed or now - self._gone[gone] > 120:
					self._gone.pop(gone, None)
			data = [e for e in data if e.get("path") not in self._gone]
			if select_name and _attempt < 4 and all(e.get("name") != select_name for e in data):
				wx.CallLater(1500, lambda: self.alive and load_id == self._load_id and self.load_dir(path, select_name, _attempt + 1))
			data = sorted(data, key=lambda e: (e.get("type") != "dir", e.get("name", "").lower()))
			self.entries, self.path = data, path
			where = "/" + path if path else _("/ (top folder)")
			self.lbl_path.SetLabel(
				_("&Files in {where} on branch {branch}").format(
					where=escape_label(where), branch=escape_label(self.ref or _("default"))
				)
			)
			if not _attempt:
				self.search.ChangeValue("")
			self._show_entries(select_name)
			if data and not _attempt:
				self.listbox.SetFocus()
			if not _attempt:
				ui.message(_("{count} items").format(count=len(data)) if data else _("This folder is empty"))
			pending, self._open_after_load = self._open_after_load, None
			if pending:
				wx.CallAfter(self.open_entry, pending)

		self.run(lambda: gh("GET", content_url(self.full, path), params=params), done)

	@staticmethod
	def _entry_label(e):
		kind = e.get("type")
		if kind == "dir":
			return _("Folder: {name}").format(name=e["name"])
		if kind == "submodule":
			return _("Submodule: {name}").format(name=e["name"])
		return _("File: {name}, {size}").format(name=e["name"], size=format_size(e.get("size")))

	def _show_entries(self, select_name=None):
		words = self.search.GetValue().lower().split()
		self.shown = [e for e in self.entries if all(w in e.get("name", "").lower() for w in words)]
		self.listbox.Set([self._entry_label(e) for e in self.shown])
		if self.shown:
			index = next((i for i, e in enumerate(self.shown) if e["name"] == select_name), 0)
			self.listbox.SetSelection(index)

	def _on_search_text(self, event):
		self._show_entries()
		if self._search_timer is not None:
			self._search_timer.Stop()
		self._search_timer = wx.CallLater(700, self._announce_search)

	def _announce_search(self):
		if self.alive:
			ui.message(_("{count} matching items").format(count=len(self.shown)))

	def _selected(self):
		i = self.listbox.GetSelection()
		return self.shown[i] if 0 <= i < len(self.shown) else None

	def on_key(self, event):
		code = event.GetKeyCode()
		if code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
			self.on_open(None)
		elif code in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE):
			self.on_delete_file()
		elif code == wx.WXK_BACK:
			self.on_up(None)
		elif code == wx.WXK_F5:
			self.load_dir(self.path)
		elif code == ord("F") and event.ControlDown():
			self.search.SetFocus()
		else:
			event.Skip()

	def open_entry(self, entry):
		if not self.alive:
			return
		kind = entry.get("type")
		if kind == "dir":
			self.load_dir(entry["path"])
		elif kind == "submodule":
			ui.message(_("This is a submodule. Open its repository separately."))
		else:
			show_modal(FileViewDialog(self, self.context(), entry))

	def on_open(self, event):
		entry = self._selected()
		if entry:
			self.open_entry(entry)
		else:
			ui.message(_("Select a file or folder first."))

	def on_up(self, event):
		if self.path:
			parts = self.path.split("/")
			self.load_dir("/".join(parts[:-1]), select_name=parts[-1])
		else:
			ui.message(_("Already at the top folder."))

	def on_branch(self, event):
		ui.message(_("Loading branches..."))

		def done(res):
			if not res.ok or not res.data:
				ui.message(_("Could not load branches.") + " " + res.message)
				return
			names = [b["name"] for b in res.data]
			index = ask_choice(
				self, _("Switch Branch"), _("Choose a branch:"), names,
				names.index(self.ref) if self.ref in names else 0,
			)
			if index is not None:
				self.ref = names[index]
				ui.message(_("Branch {name}").format(name=self.ref))
				self.load_dir("")

		self.run(lambda: list_branches(self.full), done)

	def on_new_branch(self):
		name = prompt_text(
			self, _("Create Branch"), _("&New branch name (created from {branch}):").format(branch=escape_label(self.ref))
		)
		name = clean_branch_name(name)
		if not name:
			return

		def work():
			branch = gh("GET", f"/repos/{self.full}/branches/{q(self.ref, '/')}")
			if not branch.ok:
				return branch
			return gh(
				"POST", f"/repos/{self.full}/git/refs",
				body={"ref": f"refs/heads/{name}", "sha": branch.data["commit"]["sha"]},
			)

		def done(res):
			if res.ok:
				self.ref = name
				ui.message(_("Branch {name} created and selected.").format(name=name))
				self.load_dir("")
			else:
				ui.message(_("Could not create the branch.") + " " + res.message)

		self.run(work, done)

	def on_delete_branch(self):
		default = self.repo.get("default_branch")
		if not self.ref or self.ref == default:
			ui.message(_("The default branch cannot be deleted. Switch to another branch first."))
			return
		if not confirm_typed(
			self, _("Delete Branch"),
			_("This permanently deletes the branch {name}.").format(name=self.ref), self.ref,
		):
			ui.message(_("Deletion cancelled."))
			return
		deleted = self.ref

		def done(res):
			if res.ok:
				self.ref = default
				ui.message(_("Branch {name} deleted. Showing {default}.").format(name=deleted, default=default))
				self.load_dir("")
			else:
				ui.message(_("Could not delete the branch.") + " " + res.message)

		self.run(lambda: gh("DELETE", f"/repos/{self.full}/git/refs/heads/{q(deleted, '/')}"), done)

	def on_commits(self, event):
		pass
		show_commits(self, self.full, self.ref, self.path)

	def on_issues(self, event):
		pass
		show_issues(self, self.full, self.can_write)

	def on_pulls(self, event):
		pass
		show_pulls(self, self.full, self.ref, self.repo.get("default_branch", ""), self.can_write)

	def on_actions(self, event):
		pass
		show_runs(self, self.full, self.ref, self.can_write)

	def on_releases(self, event):
		pass
		show_releases(self, self.full, self.can_write, self.ref)

	def on_stars(self, event):
		from .notify import show_user_list
		show_user_list(
			self, "", "stargazers", _("People who starred {repo}").format(repo=self.full),
			url=f"/repos/{self.full}/stargazers", empty=_("Nobody has starred this repository yet."),
			expected=int(self.repo.get("stargazers_count", 0) or 0),
		)

	def _repo_changed(self, repo):
		self.repo = repo
		self.actions.repo = repo
		self.full = repo["full_name"]
		self.can_write, self.can_admin = permissions(repo)
		self.SetTitle(self.full)
		self.info.SetValue(repo_info_text(repo, self.can_write, self.can_admin))
		show_more = bool(self._more_entries())
		if self.btn_more.IsShown() != show_more:
			self.btn_more.Show(show_more)
			apply_access_keys(self)
			self._button_row.Layout()
			self.Layout()

	def _update_star_button(self):
		if self._dead or self.actions.starred is None:
			return
		self.btn_star.SetLabel(_("Un&star") if self.actions.starred else _("&Star"))
		self.btn_star.Enable(True)
		apply_access_keys(self)

	def on_star(self, event):
		def changed():
			delta = 1 if self.actions.starred else -1
			count = max(0, int(self.repo.get("stargazers_count", 0) or 0) + delta)
			self.repo["stargazers_count"] = count
			self.info.SetValue(repo_info_text(self.repo, self.can_write, self.can_admin))
			self._update_star_button()

		self.actions.toggle_star(after=changed)

	def _more_entries(self):
		if not self.can_write:
			return []
		return [
			(_("Create &New File..."), self.on_new_file),
			(_("Create New F&older..."), self.on_new_folder),
			(_("&Upload Files..."), self.on_upload),
			(_("Upload Fol&der..."), self.on_upload_folder),
			(_("Create &Branch..."), self.on_new_branch),
			(_("Delete Current B&ranch..."), self.on_delete_branch),
		]

	def on_more_options(self, event):
		entries = self._more_entries()
		if not entries:
			ui.message(_("You need write access to this repository to use More Options."))
			return
		if event is not None and isinstance(event, wx.ContextMenuEvent):
			self.popup_menu(entries, self.menu_position(event, self.listbox))
		else:
			self.popup_menu(entries)

	def on_item_menu(self, event):
		entry = self._selected()
		if entry is None:
			self.on_more_options(event)
			return
		entries = self.items.menu_entries(entry)
		self.popup_menu(entries, self.menu_position(event, self.listbox))

	def on_new_file(self, target=None):
		base = self.path if target is None else target
		values = ask_form(
			self, _("Create New File in {name}").format(name=self.repo.get("name")),
			[
				(_("File &name with extension (for example notes.txt, index.html, script.py, data.json or README.md):"), "name", False, "", True),
				(_("File &content:"), "content", True, ""),
				(_("Commit &message:"), "message", False, _("Create file via GitHub for NVDA")),
			],
			ok_label=_("&Create File"),
		)
		if not values:
			return
		relative = (base + "/" if base else "") + values["name"].strip().strip("/")
		ui.message(_("Saving..."))

		def work():
			exists, sha, is_folder = find_sha(self.full, relative, self.ref)
			if is_folder:
				return Result(-3, None, {})
			if exists and not ask_yes_no(self, _("'{path}' already exists. Overwrite it?").format(path=relative), _("File Exists")):
				return Result(-2, None, {})
			return commit_file(
				self.full, relative, self.ref, values["message"].strip() or _("Create file"),
				values["content"].encode("utf-8"), sha,
			)

		def done(res):
			if res.code == -2:
				ui.message(_("Cancelled. Nothing was changed."))
			elif res.code == -3:
				ui.message(_("A folder with that name already exists."))
			elif res.ok:
				ui.message(_("File saved."))
				self.load_dir(self.path)
			else:
				ui.message(_("Could not save the file.") + " " + res.message)

		self.run(work, done)

	def on_new_folder(self, target=None):
		base = self.path if target is None else target
		values = ask_form(
			self, _("Create New Folder in {name}").format(name=self.repo.get("name")),
			[
				(_("Folder &name (for example docs, or docs/images for a nested folder):"), "name", False, "", True),
				(_("Commit &message:"), "message", False, _("Create folder via GitHub for NVDA")),
			],
			ok_label=_("Create &Folder"),
		)
		if not values:
			return
		folder = values["name"].strip().strip("/")
		if not folder:
			ui.message(_("Type a folder name."))
			return
		relative = (base + "/" if base else "") + folder
		placeholder = relative + "/.gitkeep"
		ui.message(_("Creating folder..."))

		def work():
			exists, sha, is_folder = find_sha(self.full, relative, self.ref)
			if is_folder:
				return Result(-3, None, {})
			if exists:
				return Result(-4, None, {})
			return commit_file(
				self.full, placeholder, self.ref, values["message"].strip() or _("Create folder"), b"", None,
			)

		def done(res):
			if res.code == -3:
				ui.message(_("A folder with that name already exists."))
			elif res.code == -4:
				ui.message(_("A file with that name already exists."))
			elif res.ok:
				ui.message(_("Folder created. It contains an empty .gitkeep file, because Git cannot store empty folders."))
				self.load_dir(self.path)
			else:
				ui.message(_("Could not create the folder.") + " " + res.message)

		self.run(work, done)

	def on_upload(self):
		self.items.upload_files()

	def on_upload_folder(self):
		self.items.upload_folder()

	def on_delete_file(self):
		if not self.can_write:
			ui.message(_("You do not have write access to this repository, so files and folders cannot be deleted."))
			return
		entry = self._selected()
		if entry and entry.get("type") == "dir":
			self.items.delete_folder(entry)
			return
		if not entry or entry.get("type") != "file":
			ui.message(_("Select a file or folder to delete."))
			return
		if not confirm(
			self,
			_("Delete '{path}' from branch {branch}? This creates a commit; it can be restored from history.").format(
				path=entry["path"], branch=self.ref
			),
			_("Delete File"), warning=True, default_no=True,
		):
			return
		default = _("Delete {name}").format(name=entry["name"])
		message = ask_commit_message(self, default)
		if message is None:
			return

		def done(res):
			if res.ok:
				self._gone[entry["path"]] = time.time()
				ui.message(_("{name} deleted.").format(name=entry["name"]))
				self.load_dir(self.path)
			else:
				ui.message(_("Delete failed.") + " " + res.message)

		self.run(
			lambda: delete_file(self.full, entry["path"], self.ref, message.strip() or default, entry["sha"]), done
		)


def show_repo_list(parent, title, url, params=None, empty=None, unwrap_items=False):
	from .core import PagedListDialog

	def fetch(page, selections):
		query = dict(params or {})
		query.update(per_page=items_per_page(), page=page)
		res = gh("GET", url, params=query)
		if unwrap_items and res.ok and isinstance(res.data, dict):
			return Result(res.code, res.data.get("items", []), res.headers)
		return res

	def bookmark(dlg, repo):
		ui.message(_("Bookmark added") if toggle_bookmark(repo["full_name"]) else _("Bookmark removed"))

	stars = {}
	problems = {}

	def star_label(repo):
		if repo is not None and stars.get(repo["full_name"].lower()):
			return _("Un&star")
		return _("&Star")

	def check_star(full):
		key = full.lower()
		if key not in stars:
			checked = gh("GET", f"/user/starred/{full}")
			if checked.code in (204, 404):
				stars[key] = checked.code == 204
			else:
				problems[key] = checked.message
		return stars.get(key)

	def on_select(dlg, repo):
		if not has_token() or repo["full_name"].lower() in stars:
			return
		full = repo["full_name"]
		dlg.run(lambda: check_star(full), lambda _result: dlg.refresh_actions())

	def star(dlg, repo):
		if not has_token():
			ui.message(_("Set your token first to star repositories."))
			return
		full = repo["full_name"]

		def work():
			current = check_star(full)
			if current is None:
				return Result(0, "", {}), None
			return gh("DELETE" if current else "PUT", f"/user/starred/{full}"), current

		def done(outcome):
			if not isinstance(outcome, tuple):
				ui.message(_("Star action failed.") + " " + outcome.message)
				return
			res, was_starred = outcome
			if was_starred is None:
				ui.message(_("Could not check whether you starred {name}.").format(name=full) + " " + problems.get(full.lower(), ""))
			elif res.code == 204:
				stars[full.lower()] = not was_starred
				ui.message(_("Unstarred") if was_starred else _("Starred"))
				dlg.refresh_actions()
			else:
				ui.message(_("Star action failed.") + " " + res.message)

		dlg.run(work, done)

	actions = [
		(_("&Open"), lambda d, r: open_repo(d, r["full_name"])),
		(_("Open in &Browser"), lambda d, r: open_url(r.get("html_url"))),
		(_("Add or Remove &Bookmark"), bookmark),
	]
	if has_token():
		actions.append((star_label, star))
	show_modal(PagedListDialog(
		parent, title, fetch, repo_label, actions, empty=empty or _("No repositories."),
		on_select=on_select,
	))


_sort_index = 0

_created_repos = {}
_deleted_repos = {}
_GHOST_SECONDS = 120
_my_repos_dialog = None


def _expire_ghosts():
	now = time.time()
	for name in [n for n, (_d, t) in _created_repos.items() if now - t > _GHOST_SECONDS]:
		_created_repos.pop(name, None)
	for name in [n for n, t in _deleted_repos.items() if now - t > _GHOST_SECONDS]:
		_deleted_repos.pop(name, None)


def note_repo_created(repo):
	_created_repos[repo["full_name"]] = (repo, time.time())
	_deleted_repos.pop(repo["full_name"], None)
	dlg = _my_repos_dialog
	if dlg is not None and dlg.alive:
		dlg.show_local_changes(keep=repo["full_name"])


def note_repo_deleted(full_name):
	_deleted_repos[full_name] = time.time()
	_created_repos.pop(full_name, None)
	dlg = _my_repos_dialog
	if dlg is not None and dlg.alive:
		dlg.show_local_changes()


def apply_repo_changes(repos):
	_expire_ghosts()
	names = {r.get("full_name") for r in repos}
	waiting = False
	for name in list(_deleted_repos):
		if name not in names:
			_deleted_repos.pop(name, None)
		else:
			waiting = True
	result = [r for r in repos if r.get("full_name") not in _deleted_repos]
	for name, (payload, _t) in list(_created_repos.items()):
		if name in names:
			_created_repos.pop(name, None)
		else:
			result.insert(0, payload)
			waiting = True
	return result, waiting


def sort_names():
	return [
		_("Name (Ascending)"), _("Name (Descending)"), _("Recently updated"), _("Least recently updated"),
		_("Private only"), _("Public only"), _("Forks only"), _("Archived only"),
	]


def sort_repos(repos, sort_index, query=""):
	query = (query or "").strip().lower()
	out = [r for r in repos if query in r.get("full_name", "").lower()] if query else list(repos)
	if sort_index == 4:
		out = [r for r in out if r.get("private")]
	elif sort_index == 5:
		out = [r for r in out if not r.get("private")]
	elif sort_index == 6:
		out = [r for r in out if r.get("fork")]
	elif sort_index == 7:
		out = [r for r in out if r.get("archived")]
	if sort_index == 1:
		out.sort(key=lambda r: r.get("name", "").lower(), reverse=True)
	elif sort_index == 2:
		out.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
	elif sort_index == 3:
		out.sort(key=lambda r: r.get("updated_at", ""))
	else:
		out.sort(key=lambda r: r.get("name", "").lower())
	return out


def repo_row(r, my_login=""):
	visibility = _("Private") if r.get("private") else _("Public")
	owner = (r.get("owner") or {}).get("login", "")
	name = r["name"] if not owner or owner.lower() == my_login.lower() else r["full_name"]
	extras = []
	if r.get("fork"):
		extras.append(_("fork"))
	if r.get("archived"):
		extras.append(_("archived"))
	return (
		f"{name}, {r.get('language') or _('no language')}, {star_count_text(r.get('stargazers_count', 0))}, {visibility}"
		+ (", " + ", ".join(extras) if extras else "")
	)


class MyReposDialog(AccessibleDialog):
	def __init__(self, parent):
		super().__init__(parent, _("My Repositories"), (680, 580))
		self._retry_timer = None
		self.server_raw = []
		self.raw, self.display, self.my_login = [], [], ""
		sizer = wx.BoxSizer(wx.VERTICAL)
		row = wx.BoxSizer(wx.HORIZONTAL)
		row.Add(wx.StaticText(self, label=_("S&ort by:")), 0, wx.ALIGN_CENTER_VERTICAL | wx.ALL, PAD)
		self.sort = wx.Choice(self, choices=sort_names())
		self.sort.SetSelection(_sort_index)
		self.sort.Bind(wx.EVT_CHOICE, self.on_sort)
		row.Add(self.sort, 0, wx.ALL, PAD)
		row.Add(wx.StaticText(self, label=_("&Search:")), 0, wx.ALIGN_CENTER_VERTICAL | wx.ALL, PAD)
		self.search = wx.TextCtrl(self)
		self.search.Bind(wx.EVT_TEXT, lambda e: self.render())
		row.Add(self.search, 1, wx.ALL, PAD)
		sizer.Add(row, 0, wx.EXPAND)
		sizer.Add(
			wx.StaticText(self, label=_("&Repositories (Enter opens, Delete deletes, Applications key for more):")),
			0, wx.LEFT, PAD,
		)
		self.listbox = wx.ListBox(self)
		self.listbox.Bind(wx.EVT_LISTBOX_DCLICK, self.on_open)
		self.listbox.Bind(wx.EVT_KEY_DOWN, self.on_key)
		self.listbox.enter_action = lambda: self.on_open(None)
		self.listbox.delete_action = lambda: self.on_delete(None)
		self.listbox.Bind(wx.EVT_CONTEXT_MENU, self.on_context_menu)
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, PAD)
		buttons = wx.WrapSizer(wx.HORIZONTAL)
		self.add_button(buttons, _("&New Repository"), self.on_create)
		self.add_button(buttons, _("Re&fresh"), lambda e: self.load())
		buttons.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(buttons, 0, wx.ALIGN_CENTER)
		self.layout(sizer, focus=self.search)
		global _my_repos_dialog
		_my_repos_dialog = self
		self.load()

	def _on_destroy(self, event):
		global _my_repos_dialog
		if event.GetEventObject() is self:
			if _my_repos_dialog is self:
				_my_repos_dialog = None
			if self._retry_timer is not None:
				self._retry_timer.Stop()
		super()._on_destroy(event)

	def _selected_name(self):
		i = self.listbox.GetSelection()
		if i != wx.NOT_FOUND and 0 <= i < len(self.display):
			return self.display[i].get("full_name")
		return None

	def show_local_changes(self, keep=None):
		old_index = self.listbox.GetSelection()
		keep = keep or self._selected_name()
		self.raw, waiting = apply_repo_changes(self.server_raw)
		self.render(keep)
		names = [r.get("full_name") for r in self.display]
		if self.display and keep not in names and old_index != wx.NOT_FOUND:
			self.listbox.SetSelection(min(old_index, len(self.display) - 1))
		if waiting:
			self._schedule_recheck(1)

	def _schedule_recheck(self, attempt):
		if attempt > 6:
			return
		if self._retry_timer is not None:
			self._retry_timer.Stop()
		self._retry_timer = wx.CallLater(2500, lambda: self.alive and self.load(quiet=True, attempt=attempt))

	def load(self, quiet=False, attempt=0):
		if not quiet:
			ui.message(_("Fetching repositories..."))

		def work():
			me, repos = run_parallel([
				lambda: gh("GET", "/user"),
				lambda: gh_paged("/user/repos", {"sort": "updated", "affiliation": "owner,collaborator,organization_member"}, max_items=3000),
			])
			if not isinstance(repos, Result):
				return Result(-9, "The repository list could not be read", {})
			return Result(200, (me, repos), {})

		def done(res):
			if not res.ok:
				if not quiet:
					ui.message(_("Could not load repositories.") + " " + res.message)
				return
			me, repos = res.data
			if not repos.ok:
				if not quiet:
					ui.message(_("Could not load repositories.") + " " + repos.message)
				return
			self.my_login = me.data.get("login", "") if me.ok and isinstance(me.data, dict) else ""
			keep = self._selected_name() if quiet else None
			self.server_raw = list(repos.data)
			self.raw, waiting = apply_repo_changes(self.server_raw)
			self.render(keep)
			if waiting:
				self._schedule_recheck(attempt + 1)
			if not quiet:
				ui.message(_("{count} repositories").format(count=len(self.raw)))
				self.listbox.SetFocus()

		self.run(work, done)

	def render(self, keep=None):
		self.display = sort_repos(self.raw, self.sort.GetSelection(), self.search.GetValue())
		self.listbox.Set([repo_row(r, self.my_login) for r in self.display])
		if self.display:
			names = [r.get("full_name") for r in self.display]
			self.listbox.SetSelection(names.index(keep) if keep in names else 0)

	def on_sort(self, event):
		global _sort_index
		_sort_index = self.sort.GetSelection()
		self.render()

	def on_key(self, event):
		code = event.GetKeyCode()
		if code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
			self.on_open(None)
		elif code in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE):
			self.on_delete(None)
		elif code == wx.WXK_F5:
			self.load()
		else:
			event.Skip()

	def _selected(self):
		i = self.listbox.GetSelection()
		if i == wx.NOT_FOUND or i >= len(self.display):
			ui.message(_("Select a repository first."))
			return None
		return self.display[i]

	def _actions(self, repo):
		return RepoActions(self, repo, on_changed=lambda r: self.render(r.get("full_name")), on_deleted=lambda: None)

	def on_open(self, event):
		repo = self._selected()
		if repo:
			open_repo(self, repo["full_name"])

	def on_context_menu(self, event):
		repo = self._selected()
		if not repo:
			return
		position = self.menu_position(event, self.listbox)
		actions = self._actions(repo)
		actions.check_star(lambda: self.popup_menu(actions.menu_entries(), position))

	def on_create(self, event):
		created = create_repository(self)
		if created and isinstance(created, dict) and created.get("full_name"):
			note_repo_created(created)
			ui.message(_("Repository {name} created and added to the list.").format(name=created["full_name"]))
			self.listbox.SetFocus()
		elif created:
			self.load()

	def on_delete(self, event):
		repo = self._selected()
		if repo:
			self._actions(repo).delete()


def show_my_repos(parent=None):
	show_modal(MyReposDialog(parent))


def open_repo(parent, full_name, ref=None, path="", open_file=None):

	ui.message(_("Opening {name}...").format(name=full_name))

	def done(res):
		if res.ok and isinstance(res.data, dict):
			show_modal(RepoBrowserDialog(parent, res.data, ref, path, open_file))
		else:
			ui.message(_("Could not open {name}.").format(name=full_name) + " " + res.message)

	run_async(lambda: gh("GET", f"/repos/{full_name}"), done)


def open_blob_or_tree(parent, ref):
	full = ref.full_name
	ui.message(_("Opening {name}...").format(name=full))

	def work():
		repo = gh("GET", f"/repos/{full}")
		if not repo.ok:
			return repo
		resolved = resolve_ref_path(full, ref.rest)
		return Result(200, (repo.data, resolved), {})

	def done(res):
		if not res.ok:
			ui.message(_("Could not open {name}.").format(name=full) + " " + res.message)
			return
		repo, resolved = res.data
		if not resolved:
			show_modal(RepoBrowserDialog(parent, repo))
			return
		branch, path, payload = resolved
		if isinstance(payload, dict) and payload.get("type") == "file":
			show_modal(RepoBrowserDialog(parent, repo, branch, path.rpartition("/")[0], payload))
		else:
			show_modal(RepoBrowserDialog(parent, repo, branch, path))

	run_async(work, done)


def open_link(parent, text):
	ref = parse_github_link(text)
	if ref is None:
		return False
	if ref.kind == "repo":
		open_repo(parent, ref.full_name)
	elif ref.kind == "user":
		from .notify import show_user
		show_user(parent, ref.owner)
	elif ref.kind in ("issue", "pull"):
		pass
		show_conversation(parent, ref.full_name, ref.number, ref.kind == "pull")
	elif ref.kind == "commit":
		pass
		show_commit(parent, ref.full_name, ref.number)
	elif ref.kind in ("blob", "tree"):
		open_blob_or_tree(parent, ref)
	elif ref.kind == "run":
		pass
		show_run(parent, ref.full_name, ref.number)
	return True


_MERGE_STATES = {
	"clean": lambda: _("Ready to merge."),
	"dirty": lambda: _("Has merge conflicts that must be resolved."),
	"blocked": lambda: _("Merging is blocked by required reviews or checks."),
	"behind": lambda: _("The branch is behind its base branch."),
	"unstable": lambda: _("Some checks are failing, but merging is possible."),
	"draft": lambda: _("This is a draft and cannot be merged yet."),
	"has_hooks": lambda: _("Ready to merge."),
}


def user_login(item):
	return (item.get("user") or {}).get("login", _("unknown"))


def conversation_state(issue, pr):
	if pr and pr.get("merged"):
		return _("merged")
	if issue.get("state") == "open":
		return _("open, draft") if pr and pr.get("draft") else _("open")
	return _("closed")


def review_summary(reviews):
	latest = {}
	for review in reviews or []:
		who = (review.get("user") or {}).get("login")
		state = review.get("state")
		if not who or state in ("PENDING", "COMMENTED"):
			continue
		if state == "DISMISSED":
			latest.pop(who, None)
		else:
			latest[who] = state
	approved = sorted(w for w, s in latest.items() if s == "APPROVED")
	changes = sorted(w for w, s in latest.items() if s == "CHANGES_REQUESTED")
	return approved, changes


def compose_conversation(issue, pr=None, comments=(), files=None, reviews=(), inline=()):
	pr = pr or {}
	lines = [
		f"#{issue['number']} {issue['title']}",
		_("State: {state}. Opened by {author} on {date}.").format(
			state=conversation_state(issue, pr), author=user_login(issue), date=format_date(issue.get("created_at"))
		),
	]
	labels = ", ".join(label["name"] for label in issue.get("labels") or [] if isinstance(label, dict))
	if labels:
		lines.append(_("Labels: {labels}").format(labels=labels))
	assignees = ", ".join(a["login"] for a in issue.get("assignees") or [])
	if assignees:
		lines.append(_("Assigned to: {names}").format(names=assignees))
	if issue.get("milestone"):
		lines.append(_("Milestone: {title}").format(title=issue["milestone"].get("title", "")))
	if issue.get("locked"):
		lines.append(_("This conversation is locked."))
	if pr:
		lines.append(_("Branches: {head} into {base}.").format(
			head=(pr.get("head") or {}).get("label", "?"), base=(pr.get("base") or {}).get("label", "?")
		))
		lines.append(_("Changes: {additions} additions, {deletions} deletions in {files} files, {commits} commits.").format(
			additions=pr.get("additions", 0), deletions=pr.get("deletions", 0),
			files=pr.get("changed_files", 0), commits=pr.get("commits", 0),
		))
		if pr.get("merged"):
			lines.append(_("This pull request has been merged."))
		elif issue.get("state") == "open":
			state = pr.get("mergeable_state")
			if pr.get("mergeable") is None and state in (None, "unknown"):
				lines.append(_("Merge status is still being calculated. Refresh in a moment."))
			elif state in _MERGE_STATES:
				lines.append(_MERGE_STATES[state]())
			elif pr.get("mergeable") is False:
				lines.append(_("Has merge conflicts that must be resolved."))
		approved, changes = review_summary(reviews)
		if approved:
			lines.append(_("Approved by: {names}").format(names=", ".join(approved)))
		if changes:
			lines.append(_("Changes requested by: {names}").format(names=", ".join(changes)))
	lines += ["", _("Description:"), issue.get("body") or _("No description provided.")]
	for number, comment in enumerate(comments, 1):
		lines += [
			"", _("Comment {number} by {author} on {date}:").format(
				number=number, author=user_login(comment), date=format_date(comment.get("created_at"))
			),
			comment.get("body") or "",
		]
	written = [r for r in reviews or [] if r.get("state") != "PENDING" and (r.get("body") or r.get("state") != "COMMENTED")]
	if written:
		lines += ["", _("Reviews:")]
		for review in written:
			lines += [
				_("Review by {author} on {date}: {state}").format(
					author=user_login(review), date=format_date(review.get("submitted_at")),
					state=(review.get("state") or "").replace("_", " ").lower(),
				),
				review.get("body") or "",
			]
	if inline:
		lines += ["", _("Comments on the code:")]
		for comment in inline:
			where = comment.get("path", "")
			line = comment.get("line") or comment.get("original_line")
			if line:
				where += _(" line {line}").format(line=line)
			lines += [
				_("{where}, by {author} on {date}:").format(
					where=where, author=user_login(comment), date=format_date(comment.get("created_at"))
				),
				comment.get("body") or "",
			]
	if files:
		lines += ["", _("Files changed:")]
		for f in files:
			lines.append(f"{f['status']}: {f['filename']} (+{f['additions']} -{f['deletions']})")
		if len(files) >= 100:
			lines.append(_("Only the first 100 files are listed."))
	return "\n".join(lines)


class ConversationDialog(AccessibleDialog):

	def __init__(self, parent, full, number, is_pr=False, thread_id=None):
		title = _("Pull request #{number}") if is_pr else _("Issue #{number}")
		super().__init__(parent, title.format(number=number), (800, 620))
		self.full, self.number, self.is_pr, self.thread_id = full, number, is_pr, thread_id
		self.issue, self.pr = {}, {}
		self._marked_read = False
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("&Details and conversation:")), 0, wx.ALL, PAD)
		self.text = wx.TextCtrl(self, value=_("Loading..."), style=wx.TE_MULTILINE | wx.TE_READONLY)
		sizer.Add(self.text, 1, wx.EXPAND | wx.ALL, PAD)
		row = wx.WrapSizer(wx.HORIZONTAL)
		self.btn_comment = self.add_button(row, _("Add &Comment"), self.on_comment)
		self.btn_state = self.add_button(row, _("Close or Re&open"), self.on_toggle_state)
		self.btn_review = self.btn_merge = None
		if is_pr:
			self.btn_review = self.add_button(row, _("Submit &Review"), self.on_review)
			self.btn_merge = self.add_button(row, _("&Merge Pull Request"), self.on_merge)
		self.btn_conflicts = None
		if is_pr:
			self.btn_conflicts = self.add_button(row, _("Resolve Con&flicts"), self.on_conflicts)
			self.btn_conflicts.Show(False)
		self.btn_more = self.add_button(row, _("M&ore Actions..."), self.on_more)
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALIGN_CENTER)
		self.layout(sizer, focus=self.text)
		self._set_actions_enabled(False)
		self.load()

	def _set_actions_enabled(self, enabled):
		for button in (self.btn_comment, self.btn_state, self.btn_review, self.btn_merge):
			if button:
				button.Enable(enabled)

	def _url(self):
		kind = "pull" if self.is_pr else "issues"
		return f"https://github.com/{self.full}/{kind}/{self.number}"

	@property
	def _api(self):
		return f"/repos/{self.full}"

	def load(self):
		ui.message(_("Loading..."))

		def work():
			issue = gh("GET", f"{self._api}/issues/{self.number}")
			if not issue.ok:
				return issue
			payload = {
				"issue": issue.data,
				"comments": gh_paged(f"{self._api}/issues/{self.number}/comments", max_items=200),
				"pr": None, "files": None, "reviews": None, "inline": None,
			}
			if self.is_pr:
				payload["pr"] = gh("GET", f"{self._api}/pulls/{self.number}")
				payload["files"] = gh("GET", f"{self._api}/pulls/{self.number}/files", params={"per_page": 100})
				payload["reviews"] = gh_paged(f"{self._api}/pulls/{self.number}/reviews", max_items=100)
				payload["inline"] = gh_paged(f"{self._api}/pulls/{self.number}/comments", max_items=200)
			return Result(200, payload, {})

		def data_of(result, default):
			return result.data if result is not None and result.ok else default

		def done(res):
			if not res.ok:
				self.text.SetValue(_("Could not load.") + " " + res.message)
				ui.message(res.message)
				return
			payload = res.data
			self.issue = payload["issue"]
			self.pr = data_of(payload["pr"], {})
			self.text.SetValue(compose_conversation(
				self.issue, self.pr, data_of(payload["comments"], []), data_of(payload["files"], None),
				data_of(payload["reviews"], []), data_of(payload["inline"], []),
			))
			self.text.SetInsertionPoint(0)
			self._update_buttons()
			self.text.SetFocus()
			ui.message(_("Loaded"))
			self._mark_read()

		self.run(work, done)

	def _update_buttons(self):
		merged = bool(self.pr.get("merged"))
		closed = self.issue.get("state") == "closed"
		self._set_actions_enabled(True)
		self.btn_state.Enable(not merged)
		if self.is_pr:
			self.btn_state.SetLabel(_("Re&open Pull Request") if closed else _("Close Pull &Request"))
		else:
			self.btn_state.SetLabel(_("Re&open Issue") if closed else _("Close &Issue"))
		if self.btn_merge:
			self.btn_merge.Enable(bool(self.pr) and not closed and not merged)
		if self.btn_conflicts:
			conflicts = bool(self.pr) and self.pr.get("mergeable") is False and not closed and not merged
			self.btn_conflicts.Show(conflicts)
			self.Layout()
		if self.btn_review:
			self.btn_review.Enable(bool(self.pr) and not merged)
		apply_access_keys(self)

	def _mark_read(self):
		if self.thread_id and not self._marked_read and get_pref("markReadOnView"):
			self._marked_read = True
			thread = self.thread_id
			run_async(lambda: gh("PATCH", f"/notifications/threads/{thread}"))

	def on_comment(self, event):
		body = prompt_text(self, _("Add Comment"), _("Your &comment:"), multiline=True)
		if not body or not body.strip():
			return
		ui.message(_("Posting comment..."))

		def done(res):
			if res.ok:
				ui.message(_("Comment posted."))
				self.load()
			else:
				ui.message(_("Could not post the comment.") + " " + res.message)

		self.run(lambda: gh("POST", f"{self._api}/issues/{self.number}/comments", body={"body": body}), done)

	def on_toggle_state(self, event):
		closing = self.issue.get("state") == "open"
		payload = {"state": "closed" if closing else "open"}
		if closing and not self.is_pr:
			reason = ask_choice(
				self, _("Close Issue"), _("Why is this issue being closed?"),
				[_("Completed"), _("Not planned")],
			)
			if reason is None:
				return
			payload["state_reason"] = ("completed", "not_planned")[reason]
		else:
			question = _("Do you want to close #{number}?") if closing else _("Do you want to reopen #{number}?")
			if not confirm(
				self, question.format(number=self.number), yes=_("Close") if closing else _("Reopen"), no=_("Cancel")):
				return
			if not closing and not self.is_pr:
				payload["state_reason"] = "reopened"

		def done(res):
			if res.ok:
				text = _("#{number} closed.") if closing else _("#{number} reopened.")
				ui.message(text.format(number=self.number))
				self.load()
			else:
				ui.message(_("Could not change the state.") + " " + res.message)

		self.run(lambda: gh("PATCH", f"{self._api}/issues/{self.number}", body=payload), done)

	def on_conflicts(self, event):
		pass
		resolve(self, self.pr["base"]["repo"]["full_name"], self.number, self.load)

	def on_merge(self, event):
		methods = [
			(_("Merge commit"), "merge"), (_("Squash and merge"), "squash"), (_("Rebase and merge"), "rebase"),
		]
		index = ask_choice(
			self, _("Merge Pull Request"), _("How should this pull request be merged?"), [m[0] for m in methods]
		)
		if index is None:
			return
		base = (self.pr.get("base") or {}).get("ref", "")
		if not confirm(
			self, _("Merge pull request #{number} into {base}? This cannot be undone.").format(
				number=self.number, base=base
			), _("Confirm Merge"), warning=True, default_no=True, yes=_("Merge Pull Request"),
		):
			return
		ui.message(_("Merging..."))

		def done(res):
			if res.ok:
				ui.message(_("Pull request merged."))
				self.load()
			else:
				ui.message(_("Could not merge.") + " " + res.message)

		body = {"merge_method": methods[index][1], "sha": (self.pr.get("head") or {}).get("sha")}
		self.run(lambda: gh("PUT", f"{self._api}/pulls/{self.number}/merge", body=body), done)

	def on_review(self, event):
		kinds = [
			(_("Comment only"), "COMMENT"), (_("Approve"), "APPROVE"), (_("Request changes"), "REQUEST_CHANGES"),
		]
		values = ask_form(
			self, _("Submit Review"),
			[(_("Review &comment (required unless you approve):"), "body", True, "")],
			choices=[(_("Review &type:"), "kind", [k[0] for k in kinds], 0)],
			ok_label=_("&Submit Review"),
		)
		if not values:
			return
		event_name = kinds[values["kind"]][1]
		if event_name != "APPROVE" and not values["body"].strip():
			ui.message(_("Write a comment for this kind of review."))
			return
		body = {"event": event_name, "body": values["body"]}
		head = (self.pr.get("head") or {}).get("sha")
		if head:
			body["commit_id"] = head
		ui.message(_("Submitting review..."))

		def done(res):
			if res.ok:
				ui.message(_("Review submitted."))
				self.load()
			else:
				ui.message(_("Could not submit the review.") + " " + res.message)

		self.run(lambda: gh("POST", f"{self._api}/pulls/{self.number}/reviews", body=body), done)

	def on_more(self, event):
		locked = bool(self.issue.get("locked"))
		self.popup_menu([
			(_("Edit &Title and Description..."), self.on_edit),
			(_("Edit &Labels..."), self.on_labels),
			(_("Edit &Assignees..."), self.on_assignees),
			(_("&Unlock Conversation") if locked else _("&Lock Conversation"), self.on_lock),
			None,
			(_("Copy Lin&k"), lambda: copy_to_clipboard(self._url(), _("Link copied."))),
			(_("Open in &Browser"), lambda: open_url(self._url())),
			(_("Re&fresh"), self.load),
		])

	def _patch(self, body, success):
		def done(res):
			if res.ok:
				ui.message(success)
				self.load()
			else:
				ui.message(_("That did not work.") + " " + res.message)

		self.run(lambda: gh("PATCH", f"{self._api}/issues/{self.number}", body=body), done)

	def on_edit(self):
		values = ask_form(
			self, _("Edit Title and Description"),
			[
				(_("&Title:"), "title", False, self.issue.get("title", ""), True),
				(_("&Description:"), "body", True, self.issue.get("body") or ""),
			],
			ok_label=_("&Save"),
		)
		if values:
			self._patch({"title": values["title"].strip(), "body": values["body"]}, _("Saved."))

	def on_labels(self):
		current = [lbl["name"] for lbl in self.issue.get("labels") or [] if isinstance(lbl, dict)]
		ui.message(_("Loading labels..."))

		def done(res):
			if not res.ok:
				ui.message(_("Could not load the labels.") + " " + res.message)
				return
			names = [lbl["name"] for lbl in res.data]
			if not names:
				ui.message(_("This repository has no labels yet."))
				return
			picked = ask_multi_choice(
				self, _("Edit Labels"), _("Tick the labels this conversation should have:"), names,
				[i for i, n in enumerate(names) if n in current],
			)
			if picked is None:
				return
			chosen = [names[i] for i in picked]

			def saved(result):
				if result.ok:
					ui.message(_("Labels updated."))
					self.load()
				else:
					ui.message(_("Could not update the labels.") + " " + result.message)

			self.run(
				lambda: gh("PUT", f"{self._api}/issues/{self.number}/labels", body={"labels": chosen}), saved
			)

		self.run(lambda: gh_paged(f"{self._api}/labels", max_items=500), done)

	def on_assignees(self):
		current = [a["login"] for a in self.issue.get("assignees") or []]
		ui.message(_("Loading people..."))

		def done(res):
			if not res.ok:
				ui.message(_("Could not load the people.") + " " + res.message)
				return
			names = [a["login"] for a in res.data]
			if not names:
				ui.message(_("Nobody can be assigned in this repository."))
				return
			picked = ask_multi_choice(
				self, _("Edit Assignees"), _("Tick the people this should be assigned to:"), names,
				[i for i, n in enumerate(names) if n in current],
			)
			if picked is not None:
				self._patch({"assignees": [names[i] for i in picked]}, _("Assignees updated."))

		self.run(lambda: gh_paged(f"{self._api}/assignees", max_items=500), done)

	def on_lock(self):
		locked = bool(self.issue.get("locked"))
		if not confirm(
				self, _("Unlock this conversation?") if locked else _("Lock this conversation?"),
				yes=_("Unlock Conversation") if locked else _("Lock Conversation")):
			return

		def done(res):
			if res.ok:
				ui.message(_("Conversation unlocked.") if locked else _("Conversation locked."))
				self.load()
			else:
				ui.message(_("That did not work.") + " " + res.message)

		self.run(lambda: gh("DELETE" if locked else "PUT", f"{self._api}/issues/{self.number}/lock"), done)


def show_conversation(parent, full, number, is_pr, thread_id=None):
	show_modal(ConversationDialog(parent, full, number, is_pr, thread_id))


STATES = ["open", "closed", "all"]


def state_choices():
	return [_("Open"), _("Closed"), _("All")]


def issue_label(i):
	labels = ", ".join(label["name"] for label in i.get("labels") or [] if isinstance(label, dict))
	text = _("#{number}, {title}, {state}, by {author}, {comments} comments, updated {date}").format(
		number=i["number"], title=i["title"], state=_("open") if i["state"] == "open" else _("closed"),
		author=(i.get("user") or {}).get("login", _("unknown")), comments=i.get("comments", 0),
		date=format_date(i.get("updated_at")),
	)
	return text + (_(", labels: {labels}").format(labels=labels) if labels else "")


def pull_label(p):
	state = _("merged") if p.get("merged_at") else (_("open") if p["state"] == "open" else _("closed"))
	draft = _(", draft") if p.get("draft") else ""
	return _("#{number}, {title}, {state}{draft}, by {author}, {head} into {base}, updated {date}").format(
		number=p["number"], title=p["title"], state=state, draft=draft,
		author=(p.get("user") or {}).get("login", _("unknown")),
		head=(p.get("head") or {}).get("ref", "?"), base=(p.get("base") or {}).get("ref", "?"),
		date=format_date(p.get("updated_at")),
	)


def search_label(i):
	repo = re.sub(r"^.*/repos/", "", i.get("repository_url", ""))
	kind = _("pull request") if "pull_request" in i else _("issue")
	return _("{repo} #{number}, {title}, {kind}, {state}, updated {date}").format(
		repo=repo, number=i["number"], title=i["title"], kind=kind, state=i["state"],
		date=format_date(i.get("updated_at")),
	)


def show_issues(parent, full, can_write=False):
	pager = FilteredPager(f"/repos/{full}/issues", lambda i: "pull_request" not in i)

	def fetch(page, selections):
		return pager.fetch(page, items_per_page(), key=tuple(selections), params={"state": STATES[selections[0]]})

	fetch.sequential = True

	def new_issue(dlg, _item):
		pass
		ui.message(_("Looking for issue templates..."))

		def found(res):
			templates, config = res if isinstance(res, tuple) else ([], {"blank": True, "links": []})
			values = choose_issue_input(dlg, templates, config, web_repo=None if can_write else full)
			if not values:
				return

			def done(result):
				if not isinstance(result, Result) or not isinstance(result.data, tuple):
					ui.message(_("Could not create the issue.") + " " + getattr(result, "message", ""))
					return
				res, text_files, attached, problems = result.data
				if not res.ok or not isinstance(res.data, dict):
					ui.message(_("Could not create the issue.") + " " + res.message)
					return
				text = _("Issue #{number} created.").format(number=res.data["number"])
				if text_files:
					text += " " + _("{count} text files were added to the description.").format(count=len(text_files))
				if attached:
					text += " " + _("{count} files were saved in the repository and linked in the issue.").format(count=attached)
				if problems:
					text += " " + _("Not attached: {names}").format(names="; ".join(problems[:5]))
				ui.message(text)
				dlg.reload()

			if values.get("files"):
				run_with_progress(
					dlg, _("Creating Issue"), _("Creating the issue..."),
					lambda post, cancel: create_issue_with_files(full, values, post, cancel), done,
				)
			else:
				dlg.run(lambda: create_issue_with_files(full, values), done)

		dlg.run(lambda: fetch_templates(full), found)

	def view(dlg, issue):
		show_conversation(dlg, full, issue["number"], False)
		dlg.reload()

	actions = [
		(_("&View Issue"), view),
		(_("&New Issue"), new_issue, False),
		(_("Open in &Browser"), lambda d, i: open_url(i.get("html_url"))),
	]
	show_modal(PagedListDialog(
		parent, _("Issues: {repo}").format(repo=full), fetch, issue_label, actions,
		empty=lambda d: [_("No open issues."), _("No closed issues."), _("No issues.")][d.selections()[0]], choices=[(_("&State:"), state_choices())],
	))


def show_pulls(parent, full, ref="", default_branch="", can_write=False):
	def fetch(page, selections):
		return gh("GET", f"/repos/{full}/pulls", params={
			"state": STATES[selections[0]], "per_page": items_per_page(), "page": page,
		})

	def view(dlg, pull):
		show_conversation(dlg, full, pull["number"], True)
		dlg.reload()

	def new_pull(dlg, _item):
		create_pull_request(dlg, full, ref, default_branch, dlg.reload)

	actions = [
		(_("&View Pull Request"), view),
		(_("&New Pull Request"), new_pull, False),
		(_("Open in &Browser"), lambda d, p: open_url(p.get("html_url"))),
	]
	show_modal(PagedListDialog(
		parent, _("Pull Requests: {repo}").format(repo=full), fetch, pull_label, actions,
		empty=lambda d: [_("No open pull requests."), _("No closed pull requests."), _("No pull requests.")][d.selections()[0]], choices=[(_("&State:"), state_choices())],
	))


def create_pull_request(parent, full, head_hint="", base_hint="", on_done=None):
	ui.message(_("Loading branches..."))

	def got(res):
		if not res.ok or not res.data:
			ui.message(_("Could not load branches.") + " " + res.message)
			return
		names = [b["name"] for b in res.data]
		if len(names) < 2:
			ui.message(_("A pull request needs at least two branches."))
			return
		head_default = names.index(head_hint) if head_hint in names else 0
		if head_hint == base_hint:
			others = [i for i, n in enumerate(names) if n != base_hint]
			head_default = others[0] if others else 0
		head = ask_choice(
			parent, _("New Pull Request"), _("Choose the branch with your changes (the compare branch):"),
			names, head_default,
		)
		if head is None:
			return
		base_default = names.index(base_hint) if base_hint in names else 0
		base = ask_choice(
			parent, _("New Pull Request"), _("Choose the branch to merge into (the base branch):"),
			names, base_default,
		)
		if base is None:
			return
		if head == base:
			ui.message(_("Choose two different branches."))
			return
		values = ask_form(
			parent, _("New Pull Request: {head} into {base}").format(head=names[head], base=names[base]),
			[
				(_("&Title:"), "title", False, names[head].replace("-", " ").replace("_", " "), True),
				(_("&Description:"), "body", True, ""),
			],
			checks=[(_("Open as a &draft"), "draft", False)],
			ok_label=_("&Create Pull Request"),
		)
		if not values:
			return
		body = {
			"title": values["title"].strip(), "body": values["body"], "head": names[head],
			"base": names[base], "draft": values["draft"],
		}
		ui.message(_("Creating pull request..."))

		def created(result):
			if result.ok and isinstance(result.data, dict):
				ui.message(_("Pull request #{number} created.").format(number=result.data["number"]))
				if on_done:
					on_done()
			else:
				ui.message(_("Could not create the pull request.") + " " + result.message)

		run_async(lambda: gh("POST", f"/repos/{full}/pulls", body=body), created)

	run_async(lambda: list_branches(full), got)


def _merge_key(item, sort):
	if sort == "comments":
		return item.get("comments") or 0
	if sort == "reactions":
		return (item.get("reactions") or {}).get("total_count", 0)
	return item.get("created_at" if sort == "created" else "updated_at") or ""


def search_issues(query, page, per_page, sort="updated"):
	params = {"per_page": per_page, "page": page, "order": "desc"}
	if sort:
		params["sort"] = sort
	res = gh("GET", "/search/issues", params=dict(params, q=query))
	if res.code == 422 and "is:issue" in str(res.data):
		parts = [gh("GET", "/search/issues", params=dict(params, q=f"{query} {kind}")) for kind in ("is:issue", "is:pr")]
		if all(p.ok and isinstance(p.data, dict) for p in parts):
			merged = [i for p in parts for i in p.data.get("items", [])]
			merged.sort(key=lambda i: _merge_key(i, sort), reverse=True)
			more = any(p.has_next for p in parts)
			return Result(200, merged, {"Link": '<merged>; rel="next"'} if more else {})
		return next((p for p in parts if not p.ok), res)
	if res.ok and isinstance(res.data, dict):
		return Result(res.code, res.data.get("items", []), res.headers)
	return res


def search_results_dialog(parent, title, query, empty):

	def fetch(page, selections):
		return search_issues(query, page, items_per_page())

	def view(dlg, item):
		repo = re.sub(r"^.*/repos/", "", item.get("repository_url", ""))
		show_conversation(dlg, repo, item["number"], "pull_request" in item)

	actions = [
		(_("&View"), view),
		(_("Open in &Browser"), lambda d, i: open_url(i.get("html_url"))),
	]
	show_modal(PagedListDialog(parent, title, fetch, search_label, actions, empty=empty))


def queries(login):
	return [
		(_("Assigned to me"), f"is:open assignee:{login} archived:false", _("Nothing is assigned to you.")),
		(_("Pull requests waiting for my review"), f"is:open is:pr review-requested:{login} archived:false", _("No review requests.")),
		(_("My open pull requests"), f"is:open is:pr author:{login} archived:false", _("You have no open pull requests.")),
		(_("My open issues"), f"is:open is:issue author:{login} archived:false", _("You have no open issues.")),
		(_("Mentioning me"), f"is:open mentions:{login} archived:false", _("Nobody has mentioned you in open items.")),
		(_("Recently closed or merged by me"), f"is:closed author:{login} archived:false", _("Nothing found.")),
	]


def show_my_work(parent):
	from .core import ask_choice
	ui.message(_("Checking who you are..."))

	def done(login):
		if not login:
			ui.message(_("Could not find your account.") + " " + (login_problem() or _("Check your token.")))
			return
		views = queries(login)
		index = ask_choice(parent, _("My Work"), _("What do you want to see?"), [v[0] for v in views])
		if index is not None:
			title, query, empty = views[index]
			search_results_dialog(parent, title, query, empty)

	run_async(current_login, done)


MAX_LOG_CHARS = 300000
_CONCLUSIONS = {
	"success": lambda: _("succeeded"), "failure": lambda: _("failed"), "cancelled": lambda: _("cancelled"),
	"skipped": lambda: _("skipped"), "timed_out": lambda: _("timed out"), "neutral": lambda: _("neutral"),
	"action_required": lambda: _("action required"), "stale": lambda: _("stale"),
	"startup_failure": lambda: _("failed to start"),
}
_STATUSES = {
	"queued": lambda: _("queued"), "in_progress": lambda: _("running"), "waiting": lambda: _("waiting"),
	"pending": lambda: _("pending"), "requested": lambda: _("requested"),
}


def outcome(item):
	conclusion = item.get("conclusion")
	if conclusion:
		return _CONCLUSIONS.get(conclusion, lambda: conclusion)()
	status = item.get("status") or ""
	return _STATUSES.get(status, lambda: status or _("unknown"))()


def run_label(run):
	title = run.get("display_title") or run.get("name") or _("Workflow run")
	return _("{name}, {title}, {outcome}, branch {branch}, {event}, #{number}, {date}").format(
		name=run.get("name", ""), title=title, outcome=outcome(run), branch=run.get("head_branch") or "?",
		event=(run.get("event") or "").replace("_", " "), number=run.get("run_number", ""),
		date=format_datetime(run.get("created_at")),
	)


def run_text(run, jobs):
	lines = [
		f"{run.get('name', '')}: {run.get('display_title', '')}",
		_("Result: {outcome}").format(outcome=outcome(run)),
		_("Branch: {branch}. Triggered by {event} from {actor}.").format(
			branch=run.get("head_branch") or "?", event=(run.get("event") or "").replace("_", " "),
			actor=(run.get("actor") or {}).get("login", _("unknown")),
		),
		_("Commit: {sha}").format(sha=(run.get("head_sha") or "")[:7]),
		_("Started: {date}. Attempt {attempt}.").format(
			date=format_datetime(run.get("run_started_at") or run.get("created_at")), attempt=run.get("run_attempt", 1)
		),
		"", _("Jobs:"),
	]
	if not jobs:
		lines.append(_("No jobs have started yet."))
	for job in jobs:
		lines.append(f"- {job.get('name')}: {outcome(job)}")
		for step in job.get("steps") or []:
			lines.append("    " + _("Step {number}: {name}, {outcome}").format(
				number=step.get("number"), name=step.get("name"), outcome=outcome(step)
			))
	return "\n".join(lines)


def extract_log(data):
	try:
		with zipfile.ZipFile(io.BytesIO(data)) as archive:
			names = sorted(n for n in archive.namelist() if n.endswith(".txt"))
			parts = []
			for name in names:
				text = archive.read(name).decode("utf-8", "replace")
				parts.append(f"===== {name} =====\n{text}")
		return "\n".join(parts)
	except (zipfile.BadZipFile, OSError):
		return ""


def show_run(parent, full, run_id, can_write=False):
	ui.message(_("Loading workflow run..."))

	def work():
		run = gh("GET", f"/repos/{full}/actions/runs/{run_id}")
		if not run.ok:
			return run
		jobs = gh_paged(f"/repos/{full}/actions/runs/{run_id}/jobs", unwrap="jobs", max_items=100)
		return Result(200, (run.data, jobs.data if jobs.ok else []), {})

	def done(res):
		if not res.ok:
			ui.message(_("Could not load the run.") + " " + res.message)
			return
		run, jobs = res.data

		def show_log(dialog):
			ui.message(_("Loading log..."))

			def got(result):
				if not result.ok:
					message = _("The log is not available. It may have expired or the run is still going.")
					ui.message(message if result.code in (404, 410) else result.message)
					return
				text = extract_log(result.data)
				if not text:
					ui.message(_("The log is empty."))
					return
				show_modal(TextViewDialog(
					dialog, _("Log: {name}").format(name=run.get("name", "")),
					tail(text, MAX_LOG_CHARS, _("[Log shortened. Showing the end.]") + "\n"),
					label=_("&Log (the end comes last):"), wrap=False,
				))

			run_async(lambda: gh("GET", f"/repos/{full}/actions/runs/{run_id}/logs", binary=True, timeout=120), got)

		def rerun(dialog, failed_only):
			if not confirm(dialog, _("Run this workflow again?"), yes=_("Run Again")):
				return
			path = "rerun-failed-jobs" if failed_only else "rerun"

			def got(result):
				ui.message(_("The run was queued again.") if result.ok else _("Could not re-run.") + " " + result.message)

			run_async(lambda: gh("POST", f"/repos/{full}/actions/runs/{run_id}/{path}"), got)

		def cancel(dialog):
			if not confirm(
					dialog, _("Cancel this run?"), warning=True, default_no=True, yes=_("Cancel Run"), no=_("Keep Running")):
				return

			def got(result):
				ui.message(_("Cancel requested.") if result.ok else _("Could not cancel.") + " " + result.message)

			run_async(lambda: gh("POST", f"/repos/{full}/actions/runs/{run_id}/cancel"), got)

		buttons = [(_("Show &Log"), show_log)]
		if can_write:
			buttons += [
				(_("Re-run &All Jobs"), lambda d: rerun(d, False)),
				(_("Re-run &Failed Jobs"), lambda d: rerun(d, True)),
				(_("&Cancel Run"), cancel),
			]
		buttons += [
			(_("Copy Lin&k"), lambda d: copy_to_clipboard(run.get("html_url", ""), _("Link copied."))),
			(_("Open in &Browser"), lambda d: open_url(run.get("html_url"))),
		]
		show_modal(TextViewDialog(
			parent, _("Workflow run #{number}").format(number=run.get("run_number", "")), run_text(run, jobs),
			buttons=buttons, label=_("Run &details:"),
		))

	run_async(work, done)


def show_runs(parent, full, ref="", can_write=False):
	scopes = [_("All branches"), _("Current branch: {branch}").format(branch=ref or _("default"))]
	statuses = ["", "success", "failure", "in_progress"]

	def fetch(page, selections):
		params = {"per_page": items_per_page(), "page": page}
		if selections[0] == 1 and ref:
			params["branch"] = ref
		if statuses[selections[1]]:
			params["status"] = statuses[selections[1]]
		res = gh("GET", f"/repos/{full}/actions/runs", params=params)
		if res.ok and isinstance(res.data, dict):
			return Result(res.code, res.data.get("workflow_runs", []), res.headers)
		return res

	actions = [
		(_("&View Run"), lambda d, r: show_run(d, full, r["id"], can_write)),
		(_("Open in &Browser"), lambda d, r: open_url(r.get("html_url"))),
	]
	show_modal(PagedListDialog(
		parent, _("Actions: {repo}").format(repo=full), fetch, run_label, actions,
		empty=_("No workflow runs found. This repository may not use GitHub Actions."),
		choices=[
			(_("&Show:"), scopes),
			(_("S&tatus:"), [_("Any"), _("Succeeded"), _("Failed"), _("Running")]),
		],
	))


class YamlError(ValueError):
	pass


_BLOCK_HEADER = re.compile(r"^([|>])([+-]?)(\d?)([+-]?)$")
_INT = re.compile(r"^[-+]?\d+$")
_FLOAT = re.compile(r"^[-+]?(\d+\.\d*|\.\d+)([eE][-+]?\d+)?$")


def _strip_comment(text):
	quote = None
	for index, char in enumerate(text):
		if quote:
			if char == quote:
				quote = None
		elif char in "'\"" and (index == 0 or text[index - 1] in " \t[{,:-"):
			quote = char
		elif char == "#" and (index == 0 or text[index - 1] in " \t"):
			return text[:index].rstrip()
	return text.rstrip()


def _unquote(text):
	if text[0] == "'":
		if len(text) < 2 or text[-1] != "'":
			raise YamlError("unterminated quote")
		return text[1:-1].replace("''", "'")
	if len(text) < 2 or text[-1] != '"':
		raise YamlError("unterminated quote")
	try:
		return json.loads(text)
	except ValueError:
		return text[1:-1].replace('\\"', '"').replace("\\n", "\n").replace("\\t", "\t").replace("\\\\", "\\")


def _plain(text):
	if text in ("", "~") or text.lower() == "null":
		return None
	low = text.lower()
	if low == "true":
		return True
	if low == "false":
		return False
	if _INT.match(text):
		return int(text)
	if _FLOAT.match(text):
		return float(text)
	return text


def _flow(text, pos=0):
	length = len(text)
	while pos < length and text[pos] in " \t":
		pos += 1
	if pos >= length:
		return None, pos
	char = text[pos]
	if char == "[":
		items, pos = [], pos + 1
		while True:
			while pos < length and text[pos] in " \t,":
				pos += 1
			if pos >= length:
				raise YamlError("unterminated [")
			if text[pos] == "]":
				return items, pos + 1
			value, pos = _flow(text, pos)
			items.append(value)
	if char == "{":
		result, pos = {}, pos + 1
		while True:
			while pos < length and text[pos] in " \t,":
				pos += 1
			if pos >= length:
				raise YamlError("unterminated {")
			if text[pos] == "}":
				return result, pos + 1
			key, pos = _flow_scalar(text, pos, ":}")
			while pos < length and text[pos] in " \t":
				pos += 1
			value = None
			if pos < length and text[pos] == ":":
				value, pos = _flow(text, pos + 1)
			result[str(key)] = value
	return _flow_scalar(text, pos, ",]}")


def _flow_scalar(text, pos, stops):
	length = len(text)
	if pos < length and text[pos] in "'\"":
		quote, end = text[pos], pos + 1
		while end < length:
			if text[end] == "\\" and quote == '"':
				end += 2
				continue
			if text[end] == quote:
				if quote == "'" and end + 1 < length and text[end + 1] == "'":
					end += 2
					continue
				break
			end += 1
		return _unquote(text[pos:end + 1]), end + 1
	end = pos
	while end < length and text[end] not in stops:
		end += 1
	return _plain(text[pos:end].strip()), end


def _split_key(content):
	if not content or content[0] in "[{":
		return None
	if content[0] in "'\"":
		quote, end = content[0], 1
		while end < len(content) and content[end] != quote:
			end += 2 if content[end] == "\\" and quote == '"' else 1
		rest = content[end + 1:].lstrip()
		if end >= len(content) or not rest.startswith(":"):
			return None
		return _unquote(content[:end + 1]), rest[1:].strip()
	match = re.match(r"^(.*?[^\s]):(?:\s+(.*))?$", content)
	if not match or content.startswith("- "):
		return None
	return match.group(1).strip(), (match.group(2) or "").strip()


class _Reader:
	def __init__(self, text):
		text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
		self.lines = text.split("\n")
		self.i = 0

	def peek(self):
		j = self.i
		while j < len(self.lines):
			raw = self.lines[j]
			content = _strip_comment(raw.strip())
			if not content or (raw[:3] in ("---", "...") and raw.strip() in ("---", "...")):
				j += 1
				continue
			if content.startswith("%"):
				j += 1
				continue
			indent = len(raw) - len(raw.lstrip(" "))
			self.i = j
			return j, indent, content
		self.i = len(self.lines)
		return None

	def node(self, minimum):
		item = self.peek()
		if item is None or item[1] < minimum:
			return None
		_j, indent, content = item
		if content == "-" or content.startswith("- "):
			return self.sequence(indent)
		if _split_key(content):
			return self.mapping(indent)
		self.i += 1
		return self.inline(content)

	def inline(self, text):
		if text[0] in "[{":
			value, pos = _flow(text)
			if text[pos:].strip():
				raise YamlError("unexpected text after flow value")
			return value
		if text[0] in "'\"":
			return _unquote(text)
		return _plain(text)

	def block_scalar(self, header, parent_indent):
		match = _BLOCK_HEADER.match(header)
		style, chomp = match.group(1), (match.group(2) or match.group(4))
		lines = []
		block_indent = None
		while self.i < len(self.lines):
			raw = self.lines[self.i]
			if raw.strip() == "":
				lines.append("")
				self.i += 1
				continue
			indent = len(raw) - len(raw.lstrip(" "))
			if block_indent is None:
				if indent <= parent_indent:
					break
				block_indent = indent
			if indent < block_indent:
				break
			lines.append(raw[block_indent:])
			self.i += 1
		trailing = 0
		while lines and lines[-1] == "":
			lines.pop()
			trailing += 1
		if style == "|":
			text = "\n".join(lines)
		else:
			text, previous_blank = "", False
			for number, line in enumerate(lines):
				if number == 0:
					text = line
				elif line == "":
					text += "\n"
					previous_blank = True
				else:
					text += ("" if previous_blank else " ") + line
					previous_blank = False
		if not lines:
			return ""
		if chomp == "-":
			return text
		if chomp == "+":
			return text + "\n" * (trailing + 1)
		return text + "\n"

	def value(self, rest, indent):
		if rest == "":
			item = self.peek()
			if item is None:
				return None
			_j, next_indent, content = item
			if next_indent > indent:
				return self.node(next_indent)
			if next_indent == indent and (content == "-" or content.startswith("- ")):
				return self.sequence(indent)
			return None
		if _BLOCK_HEADER.match(rest):
			return self.block_scalar(rest, indent)
		value = self.inline(rest)
		if isinstance(value, str) and rest[0] not in "'\"[{":
			while self.i < len(self.lines):
				raw = self.lines[self.i]
				content = _strip_comment(raw.strip())
				if not content or len(raw) - len(raw.lstrip(" ")) <= indent:
					break
				value += " " + content
				self.i += 1
		return value

	def mapping(self, indent):
		result = {}
		while True:
			item = self.peek()
			if item is None:
				break
			_j, current, content = item
			if current != indent:
				if current > indent:
					raise YamlError("bad indentation")
				break
			parts = _split_key(content)
			if not parts:
				break
			self.i += 1
			result[str(parts[0])] = self.value(parts[1], indent)
		return result

	def sequence(self, indent):
		items = []
		while True:
			item = self.peek()
			if item is None:
				break
			j, current, content = item
			if current != indent or not (content == "-" or content.startswith("- ")):
				if current > indent:
					raise YamlError("bad indentation")
				break
			after = content[1:].lstrip()
			offset = len(content) - len(after)
			if after and _split_key(after) and not _BLOCK_HEADER.match(after):
				raw = self.lines[j]
				self.lines[j] = " " * (indent + offset) + raw.strip()[offset:].lstrip()
				items.append(self.mapping(indent + offset))
				continue
			self.i += 1
			items.append(self.value(after, indent))
		return items


def load_yaml(text):
	try:
		return _Reader(text).node(0)
	except YamlError:
		raise
	except Exception as e:
		raise YamlError(str(e))


TEMPLATE_DIRS = (".github/ISSUE_TEMPLATE", "ISSUE_TEMPLATE", "docs/ISSUE_TEMPLATE")
SINGLE_FILES = (".github/ISSUE_TEMPLATE.md", "ISSUE_TEMPLATE.md", "docs/ISSUE_TEMPLATE.md", ".github/issue_template.md")
TEMPLATE_EXTENSIONS = (".md", ".markdown", ".yml", ".yaml")
NO_RESPONSE = "_No response_"


def _text(value):
	return "" if value is None else str(value)


def _as_list(value):
	if isinstance(value, (list, tuple)):
		return [_text(v).strip() for v in value if _text(v).strip()]
	return split_names(_text(value))


def _front_matter_fallback(block):
	data = {}
	for line in block.splitlines():
		match = re.match(r"^([A-Za-z_]+):\s*(.*)$", line)
		if match:
			value = match.group(2).strip()
			if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
				value = value[1:-1]
			data[match.group(1).lower()] = value
	return data


def parse_markdown_template(filename, content):
	content = content.lstrip("﻿").replace("\r\n", "\n")
	data, body = {}, content
	match = re.match(r"^---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)(.*)$", content, re.S)
	if match:
		block, body = match.group(1), match.group(2)
		try:
			loaded = load_yaml(block)
			data = loaded if isinstance(loaded, dict) else {}
		except Exception:
			data = _front_matter_fallback(block)
	name = _text(data.get("name")).strip() or re.sub(r"\.\w+$", "", filename).replace("_", " ").replace("-", " ")
	return {
		"kind": "markdown", "file": filename, "name": name, "about": _text(data.get("about") or data.get("description")).strip(),
		"title": _text(data.get("title")), "labels": _as_list(data.get("labels")),
		"assignees": _as_list(data.get("assignees")), "body": body.strip("\n"), "fields": [],
	}


def parse_form_template(filename, content):
	data = load_yaml(content.lstrip("﻿"))
	if not isinstance(data, dict) or not isinstance(data.get("body"), list):
		return None
	name = _text(data.get("name")).strip() or re.sub(r"\.\w+$", "", filename).replace("_", " ").replace("-", " ")
	fields = [item for item in data["body"] if isinstance(item, dict) and item.get("type") in (
		"markdown", "input", "textarea", "dropdown", "checkboxes")]
	return {
		"kind": "form", "file": filename, "name": name, "about": _text(data.get("description")).strip(),
		"title": _text(data.get("title")), "labels": _as_list(data.get("labels")),
		"assignees": _as_list(data.get("assignees")), "body": "", "fields": fields,
	}


def parse_template(filename, content):
	try:
		if filename.lower().endswith((".yml", ".yaml")):
			return parse_form_template(filename, content)
		return parse_markdown_template(filename, content)
	except Exception:
		log.debugWarning("GitHub for NVDA: could not read issue template %s", filename, exc_info=True)
		return None


def _fetch_text(url):
	res = gh("GET", url, accept="application/vnd.github.raw+json", binary=True)
	if res.ok and isinstance(res.data, (bytes, bytearray)):
		return bytes(res.data).decode("utf-8", errors="replace")
	return None


def fetch_templates(full):
	templates, config = [], {"blank": True, "links": []}
	entries = []
	for candidate in TEMPLATE_DIRS:
		res = gh("GET", f"/repos/{full}/contents/{q(candidate, '/')}")
		if res.ok and isinstance(res.data, list):
			entries = res.data
			break
	for entry in sorted(entries, key=lambda e: e.get("name", "").lower()):
		name = entry.get("name", "")
		lowered = name.lower()
		if entry.get("type") != "file":
			continue
		if lowered in ("config.yml", "config.yaml"):
			text = _fetch_text(entry.get("url"))
			try:
				data = load_yaml(text or "") or {}
			except Exception:
				data = {}
			if isinstance(data, dict):
				config["blank"] = data.get("blank_issues_enabled", True) is not False
				for link in data.get("contact_links") or []:
					if isinstance(link, dict) and link.get("url"):
						config["links"].append((_text(link.get("name")) or _text(link["url"]), _text(link["url"]), _text(link.get("about"))))
			continue
		if not lowered.endswith(TEMPLATE_EXTENSIONS):
			continue
		text = _fetch_text(entry.get("url"))
		template = parse_template(name, text) if text is not None else None
		if template:
			templates.append(template)
	if not entries:
		for candidate in SINGLE_FILES:
			text = _fetch_text(f"/repos/{full}/contents/{q(candidate, '/')}")
			if text is not None:
				template = parse_template(candidate.rsplit("/", 1)[-1], text)
				if template:
					templates.append(template)
				break
	return templates, config


ISSUE_FILE_MAX_BYTES = 25 * 1024 * 1024
INLINE_TEXT_MAX_BYTES = 40 * 1024
ISSUE_BODY_LIMIT = 60000
ATTACHMENT_FOLDER = "issue-attachments"
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def issue_files_controls(wrap_label=0, relayout=True):
	return make_add_files_controls(
		_("Files to attach to the issue (small text files go into the description, other files are saved in the "
		  "issue-attachments folder of the repository):"),
		_("Choose files to attach to the issue"),
		_("{name} is larger than 25 MB, so GitHub does not accept it in an issue."),
		ISSUE_FILE_MAX_BYTES, wrap_label=wrap_label, relayout=relayout,
	)


def _inline_text(path):
	try:
		if os.path.getsize(path) > INLINE_TEXT_MAX_BYTES:
			return None
		with open(path, "rb") as handle:
			raw = handle.read()
		if b"\x00" in raw:
			return None
		return raw.decode("utf-8-sig").replace("\r\n", "\n")
	except (OSError, UnicodeDecodeError):
		return None


def _fenced(text):
	longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
	fence = "`" * max(3, longest + 1)
	return f"{fence}\n{text.rstrip(chr(10))}\n{fence}"


def _remote_name(name, used):
	name = re.sub(r'[\x00-\x1f\\/:*?"<>|]', "_", name).strip(" .") or "file"
	base, extension = os.path.splitext(name)
	candidate, number = name, 2
	while candidate.lower() in used:
		candidate = f"{base} ({number}){extension}"
		number += 1
	used.add(candidate.lower())
	return candidate


def create_issue_with_files(full, values, post=None, cancel=None):
	body_text = (values.get("body") or "").rstrip()
	inline_names, uploads, problems, sections = [], [], [], []
	used = len(body_text)
	for path in values.get("files") or []:
		name = os.path.basename(path)
		try:
			size = os.path.getsize(path)
		except OSError as e:
			problems.append(f"{name} ({e.strerror or e})")
			continue
		if size > ISSUE_FILE_MAX_BYTES:
			problems.append(f"{name} ({_('larger than 25 MB')})")
			continue
		text = _inline_text(path)
		if text is not None:
			block = f"<details><summary>{html.escape(name)}</summary>\n\n{_fenced(text)}\n\n</details>"
			if used + len(block) + 2 <= ISSUE_BODY_LIMIT:
				sections.append(block)
				used += len(block) + 2
				inline_names.append(name)
				continue
		uploads.append(path)
	full_body = "\n\n".join([part for part in [body_text] + sections if part])
	payload = {"title": values["title"], "body": full_body}
	if values.get("labels"):
		payload["labels"] = values["labels"]
	if values.get("assignees"):
		payload["assignees"] = values["assignees"]
	res = gh("POST", f"/repos/{full}/issues", body=payload)
	if not res.ok or not isinstance(res.data, dict) or not uploads:
		return Result(res.code, (res, inline_names, 0, problems), res.headers)
	number = res.data.get("number")
	repo = gh("GET", f"/repos/{full}")
	if repo.ok and isinstance(repo.data, dict):
		if not permissions(repo.data)[0]:
			reason = _("you need write access to this repository to save files that are not small text files")
			problems.extend(f"{os.path.basename(path)} ({reason})" for path in uploads)
			return Result(res.code, (res, inline_names, 0, problems), res.headers)
		branch = repo.data.get("default_branch") or None
	else:
		branch = None
	links, used_names = [], set()
	for position, path in enumerate(uploads, 1):
		name = os.path.basename(path)
		if cancel is not None and cancel.is_set():
			problems.append(_("Upload cancelled before {name}").format(name=name))
			break
		if post:
			post(int((position - 1) / len(uploads) * 90) + 5,
				_("Uploading {number} of {total}: {name}").format(number=position, total=len(uploads), name=name))
		remote = _remote_name(name, used_names)
		try:
			with open(path, "rb") as handle:
				data = handle.read()
		except OSError as e:
			problems.append(f"{name} ({e.strerror or e})")
			continue
		saved = commit_file(full, f"{ATTACHMENT_FOLDER}/{number}/{remote}", branch, f"Attach {remote} to issue #{number}", data)
		url = ((saved.data or {}).get("content") or {}).get("html_url") if saved.ok and isinstance(saved.data, dict) else None
		if not url:
			problems.append(f"{name} ({saved.message if not saved.ok else _('GitHub gave no link')})")
			continue
		shown = name.replace("[", "(").replace("]", ")")
		links.append(f"- ![{shown}]({url}?raw=true)" if name.lower().endswith(IMAGE_EXTENSIONS) else f"- [{shown}]({url})")
	attached = len(links)
	if links:
		if post:
			post(97, _("Adding the links to the issue..."))
		extended = full_body + ("\n\n" if full_body else "") + "### " + _("Attachments") + "\n\n" + "\n".join(links)
		patched = gh("PATCH", f"/repos/{full}/issues/{number}", body={"body": extended})
		if not patched.ok:
			problems.append(_("The files were saved in the repository but the links could not be added to the issue: {reason}").format(reason=patched.message))
	return Result(res.code, (res, inline_names, attached, problems), res.headers)


def _attr(item, key):
	attributes = item.get("attributes")
	return attributes.get(key) if isinstance(attributes, dict) else None


def _required(item):
	validations = item.get("validations")
	return isinstance(validations, dict) and validations.get("required") is True


class IssueFormDialog(AccessibleDialog):

	def __init__(self, parent, template):
		super().__init__(parent, _("New Issue: {name}").format(name=template["name"]), (680, 620))
		self.template = template
		self.result = None
		self.files = []
		self._rows = []
		sizer = wx.BoxSizer(wx.VERTICAL)
		scroller = wx.ScrolledWindow(self, style=wx.VSCROLL)
		scroller.SetScrollRate(0, 20)
		inner = wx.BoxSizer(wx.VERTICAL)
		self._scroller = scroller

		notes = "\n\n".join(
			_text(_attr(i, "value")).strip() for i in template["fields"] if i.get("type") == "markdown" and _text(_attr(i, "value")).strip()
		)
		if template["about"] and template["about"] not in notes:
			notes = (template["about"] + "\n\n" + notes).strip()
		if notes:
			inner.Add(wx.StaticText(scroller, label=_("Template &instructions:")), 0, wx.ALL, PAD)
			box = wx.TextCtrl(scroller, value=notes, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_BESTWRAP, size=(600, 110))
			inner.Add(box, 0, wx.EXPAND | wx.ALL, PAD)
		inner.Add(wx.StaticText(scroller, label=_("&Title:") + " " + _("(required)")), 0, wx.ALL, PAD)
		self.title = wx.TextCtrl(scroller, value=template["title"])
		inner.Add(self.title, 0, wx.EXPAND | wx.ALL, PAD)
		first = self.title

		for item in template["fields"]:
			kind = item.get("type")
			if kind == "markdown":
				continue
			label = _text(_attr(item, "label")).strip() or _text(item.get("id")) or kind
			description = _text(_attr(item, "description")).strip()
			shown = escape_label(label) + (" " + _("(required)") if _required(item) else "")
			if description:
				shown += ". " + escape_label(description)
			inner.Add(make_label(scroller, shown, wrap=600), 0, wx.LEFT | wx.TOP, PAD)
			if kind == "input":
				control = wx.TextCtrl(scroller, value=_text(_attr(item, "value")))
				control.SetHint(_text(_attr(item, "placeholder")))
				inner.Add(control, 0, wx.EXPAND | wx.ALL, PAD)
				self._rows.append((item, control))
			elif kind == "textarea":
				control = wx.TextCtrl(
					scroller, value=_text(_attr(item, "value")), style=wx.TE_MULTILINE | wx.TE_BESTWRAP, size=(600, 140),
				)
				control.SetHint(_text(_attr(item, "placeholder")))
				inner.Add(control, 0, wx.EXPAND | wx.ALL, PAD)
				self._rows.append((item, control))
			elif kind == "dropdown":
				options = [_text(o) for o in (_attr(item, "options") or [])]
				multiple = _attr(item, "multiple") is True
				if multiple:
					controls = []
					for option in options:
						box = wx.CheckBox(scroller, label=escape_label(option))
						inner.Add(box, 0, wx.ALL, PAD)
						controls.append(box)
					self._rows.append((item, controls))
				else:
					choices = options if _required(item) else [_("None")] + options
					control = wx.Choice(scroller, choices=choices)
					default = _attr(item, "default")
					has_default = isinstance(default, int) and not isinstance(default, bool) and 0 <= default < len(options)
					if choices:
						control.SetSelection(default + (0 if _required(item) else 1) if has_default else 0)
					inner.Add(control, 0, wx.ALL, PAD)
					self._rows.append((item, control))
			else:
				controls = []
				for option in _attr(item, "options") or []:
					if not isinstance(option, dict):
						continue
					text = _text(option.get("label")).strip()
					if option.get("required") is True:
						text += " " + _("(required)")
					box = wx.CheckBox(scroller, label=escape_label(text))
					inner.Add(box, 0, wx.ALL, PAD)
					controls.append((option, box))
				self._rows.append((item, controls))
		scroller.SetSizer(inner)
		sizer.Add(scroller, 1, wx.EXPAND)
		issue_files_controls(wrap_label=620, relayout=False)(self, sizer)
		row = wx.BoxSizer(wx.HORIZONTAL)
		ok = wx.Button(self, wx.ID_OK, _("&Create Issue"))
		ok.SetDefault()
		ok.Bind(wx.EVT_BUTTON, self._on_ok)
		row.Add(ok, 0, wx.ALL, PAD)
		row.Add(wx.Button(self, wx.ID_CANCEL, _("Cance&l")), 0, wx.ALL, PAD)
		sizer.Add(row, 0, wx.ALIGN_RIGHT)
		self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)
		self.SetSizer(sizer)
		self.Centre()
		first.SetFocus()

	def _on_char_hook(self, event):
		if event.ControlDown() and event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
			self._on_ok(None)
		else:
			event.Skip()

	def _complain(self, message, control):
		ui.message(message)
		try:
			control.SetFocus()
		except Exception:
			pass

	def _on_ok(self, event):
		title = self.title.GetValue().strip()
		if not title:
			self._complain(_("Title is required."), self.title)
			return
		parts = []
		for item, control in self._rows:
			kind = item.get("type")
			label = _text(_attr(item, "label")).strip() or _text(item.get("id")) or kind
			required = _required(item)
			if kind in ("input", "textarea"):
				value = control.GetValue().strip()
				if required and not value:
					self._complain(_("{field} is required.").format(field=label), control)
					return
				if value and kind == "textarea" and _text(_attr(item, "render")).strip():
					value = "```" + _text(_attr(item, "render")).strip() + "\n" + value + "\n```"
				text = value or NO_RESPONSE
			elif kind == "dropdown":
				if isinstance(control, list):
					chosen = [c.GetLabel().replace("&&", "&") for c in control if c.GetValue()]
					if required and not chosen:
						self._complain(_("{field} is required.").format(field=label), control[0] if control else self)
						return
					text = ", ".join(chosen) or NO_RESPONSE
				else:
					selection = control.GetStringSelection()
					if selection == _("None") and not required:
						selection = ""
					if required and not selection:
						self._complain(_("{field} is required.").format(field=label), control)
						return
					text = selection or NO_RESPONSE
			else:
				lines = []
				for option, box in control:
					if option.get("required") is True and not box.GetValue():
						self._complain(_("You must tick: {name}").format(name=_text(option.get("label")).strip()), box)
						return
					lines.append(f"- [{'x' if box.GetValue() else ' '}] {_text(option.get('label')).strip()}")
				text = "\n".join(lines)
			parts.append(f"### {label}\n\n{text}")
		self.result = {
			"title": title, "body": "\n\n".join(parts), "labels": self.template["labels"],
			"assignees": self.template["assignees"], "files": list(self.files),
		}
		self.EndModal(wx.ID_OK)


def _template_choice_label(template):
	if template["about"]:
		return _("{name}: {about}").format(name=template["name"], about=template["about"])
	return template["name"]


def choose_issue_input(parent, templates, config, web_repo=None):
	from .core import open_url
	entries = [("template", t) for t in templates]
	if config["blank"] or not (templates or config["links"]):
		entries.append(("blank", None))
	for name, url, about in config["links"]:
		entries.append(("link", (name, url, about)))
	labels = []
	for kind, data in entries:
		if kind == "template":
			labels.append(_template_choice_label(data))
		elif kind == "blank":
			labels.append(_("Open a blank issue"))
		else:
			labels.append(_("{name}{about} (opens in your browser)").format(
				name=data[0], about=(": " + data[2]) if data[2] else ""))
	index = 0
	if len(entries) > 1 or entries[0][0] == "link":
		index = ask_choice(parent, _("Choose an Issue Template"), _("Choose a template for the new issue:"), labels)
		if index is None:
			return None
	kind, data = entries[index]
	if kind == "link":
		open_url(data[1])
		return None
	if kind == "template" and web_repo and data["labels"]:
		if confirm(
			parent,
			_("This template adds the label {labels}. You do not have write access to this repository, so the label "
			"is only added if you use the form on GitHub. Open that form in your browser?").format(
				labels=", ".join(data["labels"])),
			_("Label needed"), yes=_("Open in Browser"),
		):
			open_url(f"https://github.com/{web_repo}/issues/new?template={quote(data['file'])}")
		return None
	if kind == "template" and data["kind"] == "form":
		dialog = IssueFormDialog(parent, data)
		try:
			if dialog.ShowModal() == wx.ID_OK:
				return dialog.result
		finally:
			dialog.Destroy()
		return None
	template = data or {"title": "", "body": "", "labels": [], "assignees": [], "name": ""}
	values = ask_form(
		parent, _("New Issue") if not data else _("New Issue: {name}").format(name=template["name"]),
		[
			(_("&Title:"), "title", False, template["title"], True),
			(_("&Description:"), "body", True, template["body"]),
			(_("&Labels (optional, comma separated):"), "labels", False, ", ".join(template["labels"])),
		],
		ok_label=_("&Create Issue"), extra=issue_files_controls(wrap_label=540),
	)
	if not values:
		return None
	return {
		"title": values["title"].strip(), "body": values["body"], "labels": split_names(values["labels"]),
		"assignees": template["assignees"], "files": values.get("files") or [],
	}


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
	backup = confirm(
		window, _("Keep a backup branch with the old history? Choose No Backup only if the old commits must not stay on any branch."),
		title, yes=_("Keep Backup"), no=_("No Backup"))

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


FILE_MODES = ("100644", "100755")


class Unsupported(Exception):
	pass


class Failed(Exception):
	pass


def merge_lines(base, ours, theirs):
	a, b, c = (t.splitlines(True) for t in (base, ours, theirs))
	hunks = []
	for side, other in enumerate((b, c)):
		for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, other, autojunk=False).get_opcodes():
			if tag != "equal":
				hunks.append((i1, i2, side, other[j1:j2]))
	hunks.sort(key=lambda h: (h[0], h[1]))
	groups = []
	for hunk in hunks:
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


def _merge_text(repo, entry):
	data = _blob(repo, entry[0])
	try:
		if b"\0" in data:
			raise ValueError
		return data.decode("utf-8")
	except ValueError:
		raise Unsupported(_("A conflicting file is not a UTF-8 text file."))


def analyze(full, number):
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
			continue
		if o == s:
			kept = t or o
			plan["changes"].append({"path": path, "mode": kept[1], "type": kept[2], "sha": t[0] if t else None})
			continue
		if not o or not t:
			raise Unsupported(_("{path} was deleted or renamed on one side and changed on the other.").format(path=path))
		if o[1] not in FILE_MODES or t[1] not in FILE_MODES:
			raise Unsupported(_("{path} is a link or a submodule.").format(path=path))
		parts = merge_lines(_merge_text(full, s) if s else "", _merge_text(head_repo, o), _merge_text(full, t))
		mode = t[1] if s and o[1] == s[1] else o[1]
		plan["files"].append({"path": path, "mode": mode, "parts": parts})
	return plan


def commit(plan):
	repo, source = plan["repo"], plan["source"]
	entries = []
	for change in plan["changes"]:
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
	res = gh("PATCH", f"/repos/{repo}/git/refs/heads/{q(plan['branch'], '/')}", body={"sha": res.data["sha"]})
	if not res.ok:
		raise Failed(res.message)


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
			if confirm(window, res.data + " " + _("Open the conflict page on GitHub instead?"), _("Resolve Conflicts"), yes=_("Open on GitHub")):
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
		if not confirm(window, text, _("Resolve Conflicts"), default_no=True, yes=_("Commit Resolution")):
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


def _retranslate():
	_MERGE_STATES.clear()
	_MERGE_STATES.update({
	"clean": lambda: _("Ready to merge."),
	"dirty": lambda: _("Has merge conflicts that must be resolved."),
	"blocked": lambda: _("Merging is blocked by required reviews or checks."),
	"behind": lambda: _("The branch is behind its base branch."),
	"unstable": lambda: _("Some checks are failing, but merging is possible."),
	"draft": lambda: _("This is a draft and cannot be merged yet."),
	"has_hooks": lambda: _("Ready to merge."),
})
	_CONCLUSIONS.clear()
	_CONCLUSIONS.update({
	"success": lambda: _("succeeded"), "failure": lambda: _("failed"), "cancelled": lambda: _("cancelled"),
	"skipped": lambda: _("skipped"), "timed_out": lambda: _("timed out"), "neutral": lambda: _("neutral"),
	"action_required": lambda: _("action required"), "stale": lambda: _("stale"),
	"startup_failure": lambda: _("failed to start"),
})
	_STATUSES.clear()
	_STATUSES.update({
	"queued": lambda: _("queued"), "in_progress": lambda: _("running"), "waiting": lambda: _("waiting"),
	"pending": lambda: _("pending"), "requested": lambda: _("requested"),
})


_retranslators.append(_retranslate)
