# GitHub for NVDA
# Copyright (C) 2025-2026 Mahadeesh and contributors
# This file is covered by the GNU General Public License, version 2.

"""Feedback from users to the developer, and private replies. No token is stored in the add-on.

A user's feedback travels as an encrypted issue in the add-on's repository, because users cannot write
files there. The developer's add-on moves it into usersfeedback.json and deletes the issue. That one
file holds the public key, the encrypted feedback, and the replies, each encrypted for one user."""

import base64
import json
import os
import threading
import time

import addonHandler
import globalVars
import wx
from logHandler import log

from .core import (
	AccessibleDialog, TextViewDialog, ask_form, config_dir, confirm, gh, has_token, open_window_count,
	run_async, say, show_modal,
)
from .seal import new_key, seal, unseal
from .updater import REPO

addonHandler.initTranslation()

TITLE = "[Feedback]"
_showing = False
STORE = "usersfeedback.json"
OLD_REPLIES, OLD_KEY = "feedback_replies.json", "feedback_public_key.json"  # used by an earlier test version


class Problem(Exception):
	pass


def alert_sound():
	from .notify import alert_sound as sound
	sound()


def _local(name, value=None):
	path = os.path.join(config_dir(), name)
	if value is None:
		try:
			with open(path, encoding="utf-8") as f:
				return json.load(f)
		except FileNotFoundError:
			return {}
	with open(path + ".tmp", "w", encoding="utf-8") as f:
		json.dump(value, f)
	os.replace(path + ".tmp", path)


def _need(res):
	if not res.ok:
		raise Problem(res.message)
	return res.data


def _read(name):
	"""(value, sha) of a JSON file in the repository, or (None, None) if there is none."""
	res = gh("GET", f"/repos/{REPO}/contents/{name}")
	if res.code == 404:
		return None, None
	data = _need(res)
	return json.loads(base64.b64decode(data["content"]).decode("utf-8")), data["sha"]


def _write(name, value, sha, message):
	content = base64.b64encode(json.dumps(value, indent=1).encode("utf-8")).decode("ascii")
	body = {"message": message, "content": content}
	if sha:
		body["sha"] = sha
	_need(gh("PUT", f"/repos/{REPO}/contents/{name}", body=body))


def _store():
	"""(contents, sha) of the one feedback file, with all three parts present."""
	value, sha = _read(STORE)
	store = {"public_key": None, "replies": {}, "feedback": []}
	if isinstance(value, dict):
		store.update(value)
	elif value is not None:  # the earlier layout: a plain list here, the rest in two other files
		store["feedback"] = value
	return store, sha


def _merge_old_files():
	"""Developer only: bring the two files of the earlier layout into the one file."""
	old = {name: _read(name) for name in (OLD_KEY, OLD_REPLIES)}
	if all(value is None for value, _sha in old.values()):
		return
	store, sha = _store()
	store["public_key"] = store["public_key"] or (old[OLD_KEY][0] or {}).get("n")
	store["replies"] = dict(old[OLD_REPLIES][0] or {}, **store["replies"])
	_write(STORE, store, sha, "Keep all feedback data in one file")
	for name, (value, file_sha) in old.items():
		if value is not None:
			_need(gh("DELETE", f"/repos/{REPO}/contents/{name}", body={"message": "Moved into " + STORE, "sha": file_sha}))


def _task(function, done, window=None, quiet=False):
	def work():
		try:
			return True, function()
		except Exception as e:
			return False, str(e)

	def finished(result):
		ok, value = result if isinstance(result, tuple) else (False, result.message)
		if ok:
			done(value)
		elif not quiet:  # a background look that fails (offline, say) stays silent
			say(value)

	if window:
		window.run(work, finished)
	else:
		run_async(work, finished)


# --- users ----------------------------------------------------------------
def send(parent):
	if not has_token():
		say(_("Set your token in the settings first, then you can send feedback."))
		return
	values = ask_form(
		parent, _("Send Feedback to Developer"), [(_("Your &feedback:"), "message", True, "")],
		ok_label=_("&Send"),
		intro=_("Only the developer can read your text. GitHub does show that your account sent something."),
	)
	if not values or not values["message"].strip():
		return
	message = values["message"].strip()[:20000]

	def work():
		public = _store()[0]["public_key"]
		if not public:
			raise Problem(_("The developer has not set up feedback yet. Please try again later."))
		mine = _local("feedback_user.json")
		if "key" not in mine:
			mine["key"] = new_key()  # for reading the reply
			_local("feedback_user.json", mine)
		body = seal(public, {"message": message, "key": mine["key"]["n"]})
		issue = _need(gh("POST", f"/repos/{REPO}/issues", body={"title": TITLE, "body": body}))
		mine.setdefault("sent", []).append(str(issue["number"]))
		_local("feedback_user.json", mine)

	say(_("Sending."))
	_task(work, lambda _result: say(_("Feedback sent. Thank you.")))


def check_replies(parent, background=False):
	"""Show replies to your feedback that you have not seen."""
	if globalVars.appArgs.secure:
		return

	def work():
		mine = _local("feedback_user.json")
		if not mine.get("sent"):
			return None
		replies = _store()[0]["replies"]
		found = []
		for number in mine["sent"]:
			try:
				reply = unseal(mine["key"], replies[number])
			except (KeyError, ValueError):
				continue
			if mine.setdefault("seen", {}).get(number) != reply["id"]:
				found.append((number, reply))
		return (mine, found) if found else None

	def done(result):
		global _showing
		if not result or _showing:
			return
		mine, found = result
		if background and open_window_count():
			return  # shown by a later look, when your window is closed
		from .announce import NotificationDialog, clean_buttons
		_showing = True
		try:
			for number, reply in found:
				mine["seen"][number] = reply["id"]
				_local("feedback_user.json", mine)  # remembered only once it is really shown
				alert_sound()
				text = _("{reply}\n\nYou wrote:\n{message}").format(reply=reply["reply"], message=reply["message"])
				show_modal(NotificationDialog(
					parent or gui_frame(), reply.get("title") or _("Reply from the developer"), text,
					clean_buttons(reply.get("buttons")), reply.get("style")))
		finally:
			_showing = False

	_task(work, done, quiet=background)


def gui_frame():
	import gui
	return gui.mainFrame


# --- developer --------------------------------------------------------------
def _issues():
	found = _need(gh("GET", f"/repos/{REPO}/issues", params={"state": "open", "per_page": 100}))
	return [i for i in found if i.get("title") == TITLE and "pull_request" not in i]


class Watcher:
	"""For the developer: announces new feedback within about a minute, while NVDA runs."""

	def __init__(self):
		self.stopping = threading.Event()
		self.thread = None

	def start(self):
		if self.thread and self.thread.is_alive() and not self.stopping.is_set():
			return
		self.stopping = threading.Event()
		self.thread = threading.Thread(
			target=self._loop, args=(self.stopping,), name="githubForNVDAfeedback", daemon=True)
		self.thread.start()

	def stop(self):
		self.stopping.set()

	def _loop(self, stopping):
		while not stopping.is_set():
			try:
				self.look()
			except Exception:
				log.debugWarning("GitHub for NVDA: could not look for feedback", exc_info=True)
			stopping.wait(60)

	def look(self):
		from . import announce
		if not announce.is_developer:
			return
		waiting = [str(i["number"]) for i in _issues()]
		told = _local("feedback_announced.json").get("numbers", [])
		new = [n for n in waiting if n not in told]
		if new:
			_local("feedback_announced.json", {"numbers": waiting})
			alert_sound()
			say(_("New feedback from users: {count}. Open Users Feedback in the main menu.").format(count=len(new)))


watcher = Watcher()


def _developer_key(replace):
	_merge_old_files()
	key = _local("feedback_developer_key.json")
	store, sha = _store()
	public = store["public_key"]
	if key and key["n"] == public:
		return key
	if public and not replace:
		return None  # published from another computer: ask before replacing it
	if not key:
		key = new_key()
		_local("feedback_developer_key.json", key)
	store["public_key"] = key["n"]
	_write(STORE, store, sha, "Set the feedback public key")
	return key


def _collect(key):
	"""Move new feedback issues into the store. Returns the readable entries."""
	store, sha = _store()
	known = {e["id"] for e in store["feedback"]}
	issues, added = _issues(), []
	for issue in issues:
		number = str(issue["number"])
		try:
			data = unseal(key, issue.get("body") or "")
			record = {
				"user": issue["user"]["login"], "date": issue["created_at"],
				"message": str(data["message"]), "key": str(data["key"]),
			}
		except (ValueError, KeyError, TypeError):
			continue  # not sealed for this key: leave the issue alone
		if number not in known:
			store["feedback"].append({"id": number, "data": seal(key["n"], record)})
		added.append(issue)
	if added:
		_write(STORE, store, sha, "Save user feedback")
	for issue in added:  # only after it is safely saved
		res = gh("POST", "/graphql", body={
			"query": "mutation($id:ID!){deleteIssue(input:{issueId:$id}){clientMutationId}}",
			"variables": {"id": issue["node_id"]},
		})
		if not res.ok or (res.data or {}).get("errors"):
			gh("PATCH", f"/repos/{REPO}/issues/{issue['number']}", body={"state": "closed"})
	entries = []
	for item in store["feedback"]:
		try:
			entries.append(dict(unseal(key, item["data"]), id=item["id"]))
		except (ValueError, KeyError):
			pass
	return entries[::-1]


def open_inbox(parent, replace=False):
	say(_("Loading feedback."))

	def work():
		key = _developer_key(replace)
		return None if key is None else (key, _collect(key))

	def done(result):
		if result is None:
			text = _("The feedback key was made on another computer. Copy feedback_developer_key.json from there "
				"to read it. Make a new key here instead? Feedback saved with the old key will not be readable here.")
			if confirm(parent, text, _("Users Feedback"), default_no=True):
				open_inbox(parent, True)
			return
		show_modal(InboxDialog(parent, *result))

	_task(work, done)


class InboxDialog(AccessibleDialog):
	def __init__(self, parent, key, entries):
		super().__init__(parent, _("Users Feedback"), (700, 500))
		self.key, self.entries = key, entries
		sizer = wx.BoxSizer(wx.VERTICAL)
		sizer.Add(wx.StaticText(self, label=_("&Feedback:")), 0, wx.ALL, 6)
		self.listbox = wx.ListBox(self)
		self.listbox.enter_action = self.read
		self.listbox.delete_action = self.delete
		sizer.Add(self.listbox, 1, wx.EXPAND | wx.ALL, 6)
		row = wx.BoxSizer(wx.HORIZONTAL)
		self.add_button(row, _("&Read"), lambda e: self.read())
		self.add_button(row, _("Re&ply"), lambda e: self.reply())
		self.add_button(row, _("&Delete"), lambda e: self.delete())
		row.Add(self.close_button(), 0, wx.ALL, 3)
		sizer.Add(row, 0, wx.ALL, 6)
		self.fill()
		self.layout(sizer, focus=self.listbox)

	def fill(self):
		self.listbox.Set([
			f"{e['user']}, {e['date'][:10]}: {' '.join(e['message'].split())[:100]}" for e in self.entries
		] or [_("No feedback.")])
		self.listbox.SetSelection(0)

	def selected(self):
		index = self.listbox.GetSelection()
		return self.entries[index] if 0 <= index < len(self.entries) else None

	def read(self):
		entry = self.selected()
		if entry:
			show_modal(TextViewDialog(self, entry["user"], entry["message"]))

	def reply(self):
		entry = self.selected()
		if not entry:
			return
		from .announce import ComposeDialog

		class ReplyDialog(ComposeDialog):
			def send(dialog):
				values = dialog.written()
				if not values:
					return
				answer = dict(
					title=values["title"], reply=values["message"], buttons=values["buttons"],
					style=values["style"], message=entry["message"], id=str(time.time()),
				)

				def work():
					store, sha = _store()
					store["replies"][entry["id"]] = seal(entry["key"], answer)
					_write(STORE, store, sha, "Reply to feedback")

				def done(_result):
					say(_("Reply sent."))
					dialog.EndModal(wx.ID_OK)

				say(_("Sending."))
				_task(work, done, dialog)

		show_modal(ReplyDialog(self, _("Reply to {user}").format(user=entry["user"])))

	def delete(self):
		entry = self.selected()
		if not entry or not confirm(
			self, _("Delete this feedback from {user}?").format(user=entry["user"]), _("Delete Feedback"), default_no=True,
		):
			return

		def work():
			store, sha = _store()
			store["feedback"] = [e for e in store["feedback"] if e["id"] != entry["id"]]
			store["replies"].pop(entry["id"], None)
			_write(STORE, store, sha, "Delete feedback")

		def done(_result):
			self.entries.remove(entry)
			self.fill()
			say(_("Deleted."))

		_task(work, done, self)
